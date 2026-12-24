"""一期每日同步。只有在特征、报告、可选备份均成功后才切换索引和水位。"""
from collections import Counter
from itertools import batched
from pathlib import Path
import shutil
import tempfile

from .. import pipeline, snapshot
from ..records import digest, encode, sha, validate_row
from .identity import clean, valid_sha
from .index import Library, STATE, active_key, base_spec, entries, metadata, write_index
from .planner import unchanged_feature
from .reader import Store, lines
from .spec import configure


def summary(path, input_path=None):
    report = snapshot.read(path)
    if report.get("mode") in ("incremental", "reconcile"):
        if report.get("summary_sha256") != digest({k: v for k, v in report.items() if k != "summary_sha256"}):
            raise ValueError("增量导出摘要校验失败")
    if (not valid_sha(report["sha256"]) or type(report["cutoff_s"]) is not int or report["cutoff_s"] <= 0
            or report["rows_written"] != report["totals"]["rows_expected"]
            or report["kind"] not in ("finished", "segment", "all")):
        raise ValueError("无效的导出摘要")
    if input_path is not None and sha(input_path) != report["sha256"]:
        raise ValueError("清单与导出摘要不匹配")
    albums = report.get("albums")
    if albums is None and report["mode"] == "export":
        albums = sorted({p["album_id"] for p in report["partitions"]})
        report.update(albums=albums, selection=albums)
    scope = report["selection"]
    if (not isinstance(albums, list) or len(albums) != len(set(albums))
            or not all(isinstance(v, str) and v.isdecimal() for v in albums)
            or (scope != "all" and (not isinstance(scope, list) or not set(albums) <= set(scope)))):
        raise ValueError("专辑范围无效")
    kinds = ("finished", "segment") if report["kind"] == "all" else (report["kind"],)
    expected = {(a, k) for a in albums for k in kinds}
    parts = report["partitions"]
    if (len(parts) != len(expected) or {(p["album_id"], p["kind"]) for p in parts} != expected
            or any(p["rows_written"] != p["rows_expected"] for p in parts)
            or sum(p["rows_written"] for p in parts) != report["rows_written"]):
        raise ValueError("导出摘要的分区或行数不完整")
    return report


def check_window(old, report):
    state = old.state
    if report["mode"] not in ("incremental", "reconcile"):
        raise ValueError("每日同步需要增量或对账清单")
    if (report["kind"] != state["kind"] or report["selection"] != state["selection"]
            or report.get("previous_batch") not in (None, state["batch_id"])):
        raise ValueError("同步的素材范围或前序批次不匹配")
    start = state["last_success_s"]
    if (report["start_s"] != start or not 0 <= report["since_s"] <= start
            or report["cutoff_s"] <= start):
        raise ValueError("同步窗口与上次成功时间不衔接")
    added = set(report["albums"]) - set(state["albums"])
    for part in report["partitions"]:
        full = report["mode"] == "reconcile" or part["album_id"] in added
        if bool(part["params"]["full_scan"]) != full:
            raise ValueError("专辑范围新增时需要按状态导出或执行对账")


def check_scope(row, report, albums):
    if (row["kind"] not in ("finished", "segment") or row["album_id"] not in albums
            or report["kind"] not in ("all", row["kind"])):
        raise ValueError("清单包含范围外素材")


def backup(root, state, library, prefix, previous):
    """只增传同一目标尚未归档的快照。最后上传对应代的提交文件。"""
    remote = snapshot.Archive(prefix, "library")
    target = [remote.bucket, remote.prefix]
    prior = (previous.manifest["sources"] if previous and previous.state.get("archive") == target
             and previous.state.get("archive_readback") == remote.readback else {})
    for relative, checksum in library.manifest["sources"].items():
        if prior.get(relative) == checksum:
            continue
        source = root / relative
        snapshot.verify(source)
        for i in range(len(snapshot.read(source / "manifest.json")["parts"])):
            folder = source / f"part-{i:06d}"
            for name in snapshot.FILES + ["manifest.json"]:
                remote.upload(folder / name, f"{relative}/{folder.name}/{name}")
        remote.upload(source / "manifest.json", f"{relative}/manifest.json")
    folder = library.path.parent
    for name in ("current.jsonl", "manifest.json"):
        remote.upload(folder / name, f"index/{state['index_id']}/{name}")
    state["archive"] = target
    # 同一代的远端提交文件内容固定。回读方式只在校验通过后写到本地状态。
    state.pop("archive_readback", None)
    snapshot.save(folder / "sync.json", state)
    remote.upload(folder / "sync.json", f"index/{state['index_id']}/sync.json")
    state["archive_readback"] = remote.readback
    print(encode(dict(verified=remote.verified, readback=remote.readback, bucket=remote.bucket,
                      key=f"{remote.prefix}/index/{state['index_id']}/sync.json")), flush=True)


def _publish_existing(library, prefix, *, replay=False):
    library.verify()
    state = dict(library.state)
    backup(library.root, state, library, prefix, library if replay else None)
    library.check_unchanged()
    snapshot.save(library.root / STATE, state)
    return state


def publish_current(root, prefix):
    """把已存在的本地库补发到 DMP，复查所有可达对象，不改动同步水位。"""
    root = Path(root)
    with pipeline.locked(root):
        return _publish_existing(Library(root), prefix)


def commit(root, desc, active, sources, report, batch, stats, *, old=None, changed=None,
           compare_daily=False, publish_prefix=None):
    state = dict(batch_id=batch, last_success_s=report["cutoff_s"], kind=report["kind"],
                 albums=report["albums"], selection=report["selection"])
    index = root / "index"
    index.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=index) as tmp:
        folder = Path(tmp)
        index_id = write_index(folder, desc, active, sources, state, stats)
        dst = index / index_id
        if not dst.exists():
            folder.rename(dst)
    state["index_id"] = index_id
    current = Library(root, state=state)
    if changed:
        from ..evaluation.report import evaluate
        query = current.view(changed)
        reports = root / "reports" / index_id
        for name, history in (("history", current.view(changed, exclude=True)), ("within", query)):
            if name == "within" and not compare_daily:
                continue
            output = reports / name
            if output.exists():
                saved = snapshot.read(output / "manifest.json")
                if (saved["history_snapshot"] != history.checksum or saved["query_snapshot"] != query.checksum
                        or any(sha(output / k) != v for k, v in saved["checksums"].items())):
                    raise ValueError("已有报告损坏或与本批不符")
            else:
                evaluate(history, query, output, selected={k[-1] for k in changed} if name == "within" else ())
        state["reports"] = reports.relative_to(root).as_posix()
    if old:
        old.check_unchanged()
    if publish_prefix:
        backup(root, state, current, publish_prefix, old)
    current.check_unchanged()
    (root / STATE).parent.mkdir(exist_ok=True)
    snapshot.save(root / STATE, state)
    return dict(state, rows=len(active), stats=dict(stats))


def initialize(root, work, summary_path, *, publish_prefix=None):
    """一次性接入已提交的全量快照，不依赖 GPU、模型或原片。"""
    root, work = Path(root), Path(work)
    report = summary(summary_path)
    with pipeline.locked(root):
        if (root / STATE).exists():
            raise ValueError("素材库已初始化")
        source = work / "snapshot" if (work / "snapshot").is_dir() else work
        manifest = snapshot.read(source / "manifest.json")
        if (report["mode"] != "export" or manifest["input_sha"] != report["sha256"]
                or manifest["input_rows"] != report["rows_written"] or manifest.get("source_snapshot_id")):
            raise ValueError("全量快照与原始导出摘要不一致")
        desc = base_spec(manifest)
        checksum = sha(source / "manifest.json")
        dest = root / "full" / checksum / "snapshot"
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
                for i in range(len(manifest["parts"])):
                    part = f"part-{i:06d}"
                    (Path(tmp) / part).mkdir()
                    for name in snapshot.FILES + ["manifest.json"]:
                        shutil.copyfile(source / part / name, Path(tmp) / part / name)
                shutil.copyfile(source / "manifest.json", Path(tmp) / "manifest.json")
                if sha(Path(tmp) / "manifest.json") != checksum:
                    raise ValueError("基线复制时原清单发生变化")
                snapshot.verify(Path(tmp))
                Path(tmp).rename(dest)
        store = Store(dest)
        if store.snapshot_id != checksum:
            raise ValueError("基线复制校验失败")
        active = {}
        albums = set(report["albums"])
        for row in entries(root, store):
            check_scope(row, report, albums)
            key = active_key(row)
            if key in active:
                raise ValueError("全量基线包含同一素材的多个有效版本")
            active[key] = row
        sources = {dest.relative_to(root).as_posix(): checksum}
        return commit(root, desc, active, sources, report, digest(report), {"initial": len(active)},
                      publish_prefix=publish_prefix)


def changes(old, report, path, output, recheck):
    """依据当前授权范围与同一数据库行号处理移除、跨专辑移动和有效字段变化。"""
    albums = set(report["albums"])
    previous_albums = set(old.state["albums"])
    active = {k[:-1]: r for k, (_, r) in old.index.items() if k[2] in albums}
    before = len(old.index)
    physical = {(k[0], k[1], str(r["row_id"])): k for k, r in active.items() if r.get("row_id")}
    seen, stats, counts = set(), Counter(), Counter()
    count = 0
    for count, raw in enumerate(lines(path), 1):
        check_scope(raw, report, albums)
        counts[raw["album_id"], raw["kind"]] += 1
        op = raw.pop("op")
        ts = raw.pop("change_s")
        if (type(ts) is not int or (report["mode"] == "incremental" and raw["album_id"] in previous_albums
                                    and not report["since_s"] <= ts < report["cutoff_s"])):
            raise ValueError("清单行不在同步窗口内")
        key = active_key(raw)
        if key in seen or not raw["asset_id"] or type(raw["asset_id"]) not in (str, int):
            raise ValueError("增量业务标识重复或无效")
        seen.add(key)
        previous_key = physical.get((key[0], key[1], str(raw["row_id"])))
        if previous_key and previous_key != key:
            active.pop(previous_key, None)
        if op == "remove" or raw.get("revoked") or raw.get("deleted"):
            active.pop(key, None)
            continue
        if op != "upsert":
            raise ValueError("未知增量操作")
        row = validate_row(raw, count)
        prior = active.get(key)
        if prior and not recheck and unchanged_feature(old.manifest, prior, row):
            updated = dict(clean(row), **{k: prior[k] for k in (
                "content_id", "pos", "feature_id", "missing", "_part", "_seconds", "_audio")})
            stats["unchanged" if updated == prior else "metadata"] += 1
            active[key] = updated
        else:
            output.write(encode(row) + "\n")
            stats["checked_media"] += 1
    if (count != report["rows_written"] or sha(path) != report["sha256"]
            or any(counts[p["album_id"], p["kind"]] != p["rows_written"] for p in report["partitions"])):
        raise ValueError("增量条数或摘要不符")
    if report["mode"] == "reconcile":
        active = {k: v for k, v in active.items() if k in seen}
    stats["removed"] = before - len(active)
    return active, stats


def sync(root, path, cfg, *, summary_path=None, cache=None, source=None, worker_class=None,
         recheck=False, compare_daily=False, stage_prefix=None, publish_prefix=None):
    root, path = Path(root), Path(path)
    report = summary(summary_path or path.with_suffix(".summary.json"), path)
    batch = digest(report)
    with pipeline.locked(root):
        old = Library(root)
        if old.state["batch_id"] == batch:
            state = _publish_existing(old, publish_prefix, replay=True) if publish_prefix else old.state
            return dict(state, rows=len(old.index), replay=True)
        check_window(old, report)
        desc = base_spec(old.manifest)
        work = root / "daily" / digest([old.snapshot_id, batch, recheck])
        work.mkdir(parents=True, exist_ok=True)
        sources = dict(old.manifest["sources"])
        changed = set()
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=work) as temp:
            active, stats = changes(old, report, path, temp, recheck)
            temp.flush()
            if stats["checked_media"]:
                target = pipeline.describe(configure(cfg))
                if target != desc:
                    raise ValueError("基础特征版本不一致，请按新版本重新建立全量库")
                pipeline.run(Path(temp.name), work, cfg, source, cache or root / "cache",
                             worker_class=worker_class or pipeline.Workers, spec=target["feature_spec"],
                             stage_prefix=stage_prefix, reuse=old)
                store = Store(work)
                sources[store.root.relative_to(root).as_posix()] = store.snapshot_id
                for row in entries(root, store):
                    key = active_key(row)
                    prior = active.get(key)
                    if not prior or row["feature_id"] != prior["feature_id"]:
                        stats["updated" if prior else "added"] += 1
                        if row["kind"] == "finished":
                            changed.add(key)
                    else:
                        stats["verified_same"] += 1
                        row.update({k: prior[k] for k in ("_part", "pos", "missing")})
                    active[key] = row
        stats["queries"] = len(changed)
        return commit(root, desc, active, sources, report, batch, stats, old=old, changed=changed,
                      compare_daily=compare_daily, publish_prefix=publish_prefix)


def compact(root, *, part_rows=1024, publish_prefix=None):
    """只读有效行，用 CPU 整理为独立的标准 base 快照，不删除旧代。"""
    root = Path(root)
    if part_rows < 1:
        raise ValueError("分片大小必须为正")
    with pipeline.locked(root):
        old = Library(root)
        if not old.index:
            return dict(old.state, rows=0)
        desc = base_spec(old.manifest)
        base = dict(desc, format_version=2, input_sha=old.snapshot_id, input_rows=len(old.index),
                    source_snapshot_id=old.snapshot_id, part_rows=part_rows)
        version = digest(base)
        dest = root / "full" / version / "snapshot"
        dest.mkdir(parents=True, exist_ok=True)
        if not (dest / "manifest.json").exists():
            parts = []
            for i, keys in enumerate(batched(old.index, part_rows)):
                folder = dest / f"part-{i:06d}"
                snapshot.write_part(folder, version, ((metadata(old.row(k)), old.result(k)) for k in keys))
                parts.append(sha(folder / "manifest.json"))
            m = dict(base, parts=parts, version=version)
            snapshot.verify(dest, m)
            snapshot.save(dest / "manifest.json", m)
        store = Store(dest)
        active = {active_key(row): row for row in entries(root, store)}
        sources = {dest.relative_to(root).as_posix(): store.snapshot_id}
        report = dict(old.state, cutoff_s=old.state["last_success_s"])
        return commit(root, desc, active, sources, report, old.state["batch_id"],
                      {"compacted": len(active)}, old=old, publish_prefix=publish_prefix)
