"""一期每日同步。只有在特征、报告、可选备份均成功后才切换索引和水位。"""
from collections import Counter
from itertools import batched
from pathlib import Path
import sys
import tempfile

from .. import pipeline, snapshot
from ..finished_range import FinishedRange, coverage, csv_progress, in_library_scope, mysql_checkpoint
from ..layout import library_partition, runtime, state_path
from ..records import digest, encode, sha, validate_row
from .identity import clean, valid_sha
from .index import Library, active_key, base_spec, entries, metadata, write_index
from .release import finish, pointer, prepare, verify_release
from .planner import unchanged_feature
from .reader import Store, lines
from .spec import configure


def summary(path, input_path=None, *, expected_dates=None):
    report = snapshot.read(path)
    if report.get("mode") in ("incremental", "reconcile") or "batch_id" in report:
        if report.get("summary_sha256") != digest({k: v for k, v in report.items() if k != "summary_sha256"}):
            raise ValueError("导出摘要校验失败")
    if "batch_id" in report and report["batch_id"] != digest({
            k: v for k, v in report.items() if k not in ("batch_id", "file", "summary_sha256")}):
        raise ValueError("导出批次标识与摘要不符")
    if (not valid_sha(report["sha256"]) or type(report["cutoff_s"]) is not int or report["cutoff_s"] <= 0
            or report["rows_written"] != report["totals"]["rows_expected"]
            or report["kind"] not in ("finished", "segment", "all")):
        raise ValueError("无效的导出摘要")
    if input_path is not None and sha(input_path) != report["sha256"]:
        raise ValueError("清单与导出摘要不匹配")
    dates = FinishedRange.from_config(report)
    if report["kind"] == "segment" and dates.fields():
        raise ValueError("物料摘要不应限定成片创建日期")
    if expected_dates is not None and report["kind"] != "segment":
        expected_dates.require_same(report)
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
    if report.get("operation") == "import":
        raise ValueError("CSV 批次请用 csv.sh 导入")
    if "uda" in state or "uda" in report:
        raise ValueError("当前库由 UDA 全量清单维护，不能接入仅含初始日期的 MySQL 批次")
    if report["mode"] not in ("incremental", "reconcile"):
        raise ValueError("每日同步需要增量或对账清单")
    dates = FinishedRange.from_config(state)
    dates.require_same(report)
    checkpoint = mysql_checkpoint(state)
    if (report["kind"] != state["kind"] or report["selection"] != state["selection"]
            or report.get("previous_batch") not in (None, checkpoint["batch_id"])):
        raise ValueError("同步的素材范围或前序批次不匹配")
    start = state["last_success_s"]
    if (report["start_s"] != start or not 0 <= report["since_s"] <= start
            or report["cutoff_s"] <= start):
        raise ValueError("同步窗口与上次成功时间不衔接")
    added = set(report["albums"]) - set(checkpoint["albums"])
    bounds = dates.sql_params()
    for part in report["partitions"]:
        if part["kind"] == "finished" and any(part["params"].get(k) != v for k, v in bounds.items()):
            raise ValueError("增量分区的创建时间范围与库不匹配")
        full = report["mode"] == "reconcile" or part["album_id"] in added
        if bool(part["params"]["full_scan"]) != full:
            raise ValueError("专辑范围新增时需要按状态导出或执行对账")


def check_scope(row, report, albums):
    if (row["kind"] not in ("finished", "segment") or row["album_id"] not in albums
            or report["kind"] not in ("all", row["kind"])):
        raise ValueError("清单包含范围外素材")


def restore_state(root):
    """校验已下载的当前发布，恢复本地同步进度。禁止从任意旧版本回退。"""
    root = Path(root)
    with pipeline.locked(root):
        head = snapshot.read(root / "latest.json")
        release = verify_release(root, head)
        state = dict(release["progress"], **pointer(head))
        current = Library(root, state=state)
        current.verify()
        path = state_path(root)
        if path.exists():
            saved = snapshot.read(path)
            if pointer(saved) == head and all(saved.get(k) == v for k, v in state.items()):
                return saved
            if pointer(saved) != release["previous_release"]:
                raise ValueError("本地状态与待恢复发布不衔接")
        path.parent.mkdir(parents=True, exist_ok=True)
        snapshot.save(path, state)
        return state


def publish_attached(state, prefix):
    """先完成特征库提交。报告失败可直接补传，无需回退水位或重跑推理。"""
    if prefix and state.get("reports"):
        from ..evaluation.publish import publish_report
        folder = Path(state["reports"]) / "history"
        try:
            receipt = publish_report(folder, prefix)
        except (ValueError, OSError, KeyError, RuntimeError) as exc:
            raise RuntimeError(f"特征库已提交，报告发布失败。可单独补传 {folder} ({exc})") from exc
        print(encode(receipt), flush=True)


def _publish_existing(library, prefix):
    if library.legacy:
        raise ValueError("请先用 migrate-library 将旧库迁移到新目录")
    library.verify()
    finish(library, prefix)
    publish_attached(library.state, prefix)
    return library.state


def publish_current(root, prefix):
    """把已存在的本地库补发到 DMP，复查所有可达对象，不改动同步水位。"""
    root = Path(root)
    with pipeline.locked(root):
        return _publish_existing(Library(root), prefix)


def replay(library, publish_prefix=None):
    """在同一个写锁内处理重复提交，允许补发先前仅本地提交的版本。"""
    state = _publish_existing(library, publish_prefix) if publish_prefix else library.state
    return dict(state, rows=len(library.index), replay=True)


def commit(root, desc, active, sources, report, batch, stats, *, old=None, changed=None,
           publish_prefix=None, evaluate_changes=True, progress=None):
    state = dict(batch_id=batch, last_success_s=report["cutoff_s"], kind=report["kind"],
                 albums=report["albums"], selection=report["selection"], **FinishedRange.from_config(report).fields())
    state["initial_batch"] = old.state["initial_batch"] if old else report.get("initial_batch", batch)
    previous = old.state if old else {}
    if report.get("operation") == "import":
        # CSV 是部分清单。索引版本可以前进，每日截止、专辑扫描范围和上游批次不能前进。
        state.update(last_success_s=previous.get("last_success_s", 0), kind=previous.get("kind", "finished"),
                     csv=csv_progress(report), finished_coverage=report["finished_coverage"])
        if "uda" in previous:
            state["uda"] = dict(previous["uda"], operation="import", **state["csv"])  # 兼容旧版读者
        elif state["last_success_s"]:
            checkpoint = mysql_checkpoint(previous)
            state["mysql"] = {k: checkpoint[k] for k in ("batch_id", "albums")}
    elif progress is not None:
        state.update(progress)
        if report["operation"] == "backfill":
            state["last_success_s"] = previous["last_success_s"]
    elif report["mode"] in ("export", "compact", "migrate"):
        for name in ("uda", "mysql", "csv", "finished_coverage"):
            if name in report:
                state[name] = report[name]
    if "csv" in previous:
        state.setdefault("csv", previous["csv"])
    index = root / "catalog"
    index.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=index) as tmp:
        folder = Path(tmp)
        index_id = write_index(folder, desc, active, sources, state, stats)
        dst = index / index_id
        if not dst.exists():
            folder.rename(dst)
    state["index_id"] = index_id
    current = Library(root, state=state)
    prepare(root, state, current.manifest, report["mode"], active, old)
    if old and changed and evaluate_changes:
        from ..evaluation.business.report import business_version
        from ..evaluation.publish import checked_manifest
        from ..evaluation.report import evaluate
        from ..evaluation.scoring import load_rules, version
        query, history = current.view(changed), current.view(changed, exclude=True)
        day = library_partition(state)
        operation = report.get("operation")
        kind = operation if operation in ("import", "backfill") else "daily"
        context = dict(type=kind, dt=day[3:], batch_id=batch, index_id=index_id, release_id=state["release_id"])
        revision = digest([version(load_rules()), business_version()])
        reports = runtime(root) / "reports" / day / index_id / revision
        output = reports / "history"
        if output.exists():
            saved = checked_manifest(output)
            if (saved["history_snapshot"] != history.checksum or saved["query_snapshot"] != query.checksum
                    or saved["context"] != context or saved["evaluation_version"] != version(load_rules())):
                raise ValueError("已有报告与本批不符")
        else:
            evaluate(history, query, output, context=context)
        state["reports"] = reports.absolute().as_posix()
    if old:
        old.check_unchanged()
    finish(current, publish_prefix, old)
    publish_attached(state, publish_prefix)
    return dict(state, rows=len(active), stats=dict(stats))


def initialize(root, work, summary_path, *, publish_prefix=None, expected_dates=None):
    """一次性接入已提交的全量快照，不依赖 GPU、模型或原片。"""
    root, work = Path(root), Path(work)
    report = summary(summary_path, expected_dates=expected_dates)
    with pipeline.locked(root):
        if state_path(root).exists() or (root / "latest.json").exists():
            raise ValueError("素材库已初始化")
        source = work / "snapshot" if (work / "snapshot").is_dir() else work
        manifest = snapshot.read(source / "manifest.json")
        dates = FinishedRange.from_config(report)
        if report["kind"] != "segment":
            dates.require_same(manifest)
        if (report["mode"] != "export" or manifest["input_sha"] != report["sha256"]
                or manifest["input_rows"] != report["rows_written"] or manifest.get("source_snapshot_id")):
            raise ValueError("全量快照与原始导出摘要不一致")
        desc = base_spec(manifest)
        store = Store(source)
        active, sources = {}, {}
        albums = set(report["albums"])
        for row in entries(root, store, sources):
            check_scope(row, report, albums)
            if not dates.includes(row):
                raise ValueError("全量快照包含创建日期范围外的成片")
            key = active_key(row)
            if key in active:
                raise ValueError("全量基线包含同一素材的多个有效版本")
            active[key] = row
        batch = report.get("batch_id") or digest(report)
        return commit(root, desc, active, sources, report, batch, {"initial": len(active)},
                      publish_prefix=publish_prefix)


def changes(old, report, path, output, recheck, *, ranges=None):
    """依据当前授权范围与同一数据库行号处理移除、跨专辑移动和有效字段变化。"""
    albums = set(report["albums"])
    previous_albums = set(mysql_checkpoint(old.state)["albums"]) if old else set()
    dates = ranges if ranges is not None else [FinishedRange.from_config(report)]
    imports = csv_progress(report) if ranges is not None else {}
    active = {k[:-1]: r for k, (_, r) in old.index.items() if k[2] in albums} if old else {}
    before = len(old.index) if old else 0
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
        if not in_library_scope(raw, dates, imports):
            raise ValueError("增量清单包含创建日期范围外的成片")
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
        # MySQL 的对账 SQL 只查询首次日期范围，不能据此删除范围外的 CSV 成片。
        active = {k: v for k, v in active.items() if k in seen or (
            ranges is None and v.get("csv_import") and not dates[0].includes(v))}
    stats["removed"] = before - len(active)
    return active, stats


def check_pending_import(root, state):
    path = runtime(root) / "state/uda-pending.json"
    if path.exists():
        pending = snapshot.read(path)
        if pending["batch"] != state["batch_id"] and pending["request"].get("command") == "import":
            raise ValueError("有待续跑的 CSV 导入，请先重试原命令")


def sync(root, path, cfg, *, summary_path=None, cache=None, source=None, worker_class=None,
         recheck=False, stage_prefix=None, publish_prefix=None, evaluate_changes=True,
         expected_dates=None):
    root, path = Path(root), Path(path)
    report = summary(summary_path or path.with_suffix(".summary.json"), path, expected_dates=expected_dates)
    batch = report.get("batch_id") or digest(report)
    with pipeline.locked(root):
        old = Library(root)
        if old.legacy:
            raise ValueError("请先用 migrate-library 将旧库迁移到新目录")
        check_pending_import(root, old.state)
        if old.state["batch_id"] == batch or old.state.get("mysql", {}).get("batch_id") == batch:
            return replay(old, publish_prefix)
        check_window(old, report)
        return apply_batch(root, old, path, cfg, report, batch, cache=cache, source=source,
                           worker_class=worker_class, recheck=recheck,
                           stage_prefix=stage_prefix, publish_prefix=publish_prefix, evaluate_changes=evaluate_changes)


def apply_batch(root, old, path, cfg, report, batch, *, cache=None, source=None, worker_class=None,
                recheck=False, stage_prefix=None, publish_prefix=None,
                evaluate_changes=True, progress=None):
    """调用方持有库写锁。三种来源共用变更校验、推理、复用和唯一提交点。"""
    if report.get("operation") == "import":
        ranges = coverage(old.state) if old else []
    else:
        ranges = coverage(dict(old.state, **progress)) if progress is not None else None
    # CSV 初建时 ranges 为空，清单中每个授权行均可入库。不能在推理阶段再次裁剪。
    dates = FinishedRange() if ranges is not None else FinishedRange.from_config(report)
    desc = base_spec(old.manifest) if old else None
    work = runtime(root) / "tmp/jobs" / digest([old.snapshot_id if old else None, batch, recheck])
    work.mkdir(parents=True, exist_ok=True)
    sources = dict(old.manifest["sources"]) if old else {}
    changed = set()
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=work) as temp:
        active, stats = changes(old, report, path, temp, recheck, ranges=ranges)
        if report.get("operation") == "import" and stats["removed"]:
            raise ValueError("部分清单不得移除或转移已有成片")
        if report.get("operation") == "backfill" and (stats["removed"] or stats["checked_media"] != report["rows_written"]):
            raise ValueError("历史回补不能删除或覆盖已有成片")
        temp.flush()
        if dates.fields():
            print(f"{dates}，变更清单 {report['rows_written']} 条，需核验原片 {stats['checked_media']} 条",
                  file=sys.stderr, flush=True)
        if stats["checked_media"]:
            target = pipeline.describe(configure(cfg))
            if desc is not None and target != desc:
                raise ValueError("基础特征版本不一致，请按新版本重新建立全量库")
            desc = target
            pipeline.run(Path(temp.name), work, cfg, source, cache or runtime(root) / "cache",
                         worker_class=worker_class or pipeline.Workers, spec=target["feature_spec"],
                         stage_prefix=stage_prefix, reuse=old, dates=dates)
            store = Store(work)
            for row in entries(root, store, sources):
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
    if report.get("operation") == "backfill" and (stats["added"] != report["rows_written"]
                                                   or len(active) != len(old.index) + stats["added"]):
        raise ValueError("历史回补与已有成片发生冲突")
    return commit(root, desc, active, sources, report, batch, stats, old=old, changed=changed,
                  publish_prefix=publish_prefix, evaluate_changes=evaluate_changes,
                  progress=progress)


def compact(root, *, part_rows=1024, publish_prefix=None):
    """只整理有效行，不推进导出时间。"""
    root = Path(root)
    with pipeline.locked(root):
        old = Library(root)
        if old.legacy:
            raise ValueError("请先用 migrate-library 将旧库迁移到新目录")
        if not old.index:
            return dict(old.state, rows=0)
        return _repack(root, old, part_rows, publish_prefix, migrate=False)


def migrate_library(source, root, *, part_rows=1024, publish_prefix=None):
    """从只读旧库复制当前有效特征，不依赖原片、模型或原始清单。"""
    root = Path(root)
    with pipeline.locked(root):
        if state_path(root).exists() or (root / "latest.json").exists():
            raise ValueError("迁移目标已有素材库")
        old = Library(source)
        old.verify()
        return _repack(root, old, part_rows, publish_prefix, migrate=True)


def _repack(root, old, part_rows, prefix, migrate):
    if part_rows < 1:
        raise ValueError("分片大小必须为正")
    desc = base_spec(old.manifest)
    base = dict(desc, format_version=2, input_sha=old.snapshot_id, input_rows=len(old.index),
                source_snapshot_id=old.snapshot_id, part_rows=part_rows)
    version = digest(base)
    dest = runtime(root) / "tmp/jobs" / version / "snapshot"
    active, sources = {}, {}
    if old.index:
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
        active = {active_key(row): row for row in entries(root, store, sources)}
    old.check_unchanged()
    mode = "migrate" if migrate else "compact"
    report = dict(old.state, cutoff_s=old.state["last_success_s"], mode=mode)
    return commit(root, desc, active, sources, report, old.state["batch_id"],
                  {mode: len(active)}, old=None if migrate else old, publish_prefix=prefix)
