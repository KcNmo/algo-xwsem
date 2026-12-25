"""5090 使用同一份 UDA 全量元数据建库、每日同步和回补历史。"""
import argparse
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from xwsem import media, pipeline, snapshot, storage
from xwsem.features.index import Library
from xwsem.features.identity import valid_sha
from xwsem.features.sync import apply_batch, replay, summary
from xwsem.finished_range import (BEIJING, DAY, FinishedRange, coverage, csv_progress, history_target,
                                  mysql_checkpoint, uncovered)
from xwsem.layout import data_root, state_path
from xwsem.records import encode
from xwsem.resources import ROOT
from . import batches, csv_import, download_uda, export_snapshot
from .uda_manifest import FullSnapshot, check_day, selection


def yesterday():
    return (datetime.now(BEIJING).date() - DAY).strftime("%Y%m%d")


@contextmanager
def partition_data(root, dt, cfg):
    check_day(dt)
    path = root / "exports" / f"dt={dt}" / "finished.jsonl"
    if not path.exists():
        source = download_uda.source_config()
        try:
            download_uda.download(storage.cos_client(cfg=source), source["cos"]["bucket"], dt, path)
        except storage.VerificationError:
            raise
        except Exception as exc:
            raise ValueError(f"无法下载完整 UDA 分区 {dt}，检查 SDK 凭证和 _SUCCESS（{type(exc).__name__}）") from None
    tmp = root / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=tmp) as folder, closing(sqlite3.connect(Path(folder) / "rows.db")) as db:
        yield FullSnapshot(db, path, dt, cfg), Path(folder)


def bootstrap(root, cfg, dt=None):
    """首次只冻结所选清单，交由原有 smoke、full、init 阶段执行。"""
    with pipeline.locked(root / "exports"):
        if (root / "state/uda-pending.json").exists() and not state_path(root / "library").exists():
            raise ValueError("有待续跑的首次 CSV 批次，请用原命令完成导入")
        existing = batches.locate(root)
        if existing:
            info = snapshot.read(existing.with_suffix(".summary.json"))
            if dt and info.get("uda", {}).get("source", {}).get("dt") != dt:
                raise ValueError("已冻结不同首次批次，请按原业务日续跑")
            return existing
        with partition_data(root, dt or yesterday(), cfg) as (data, folder):
            path, info, _ = data.freeze(root, folder)
            print(f"UDA {data.dt} 全量 {data.source['rows']} 条，授权 {data.rows} 条，首次处理 {info['rows_written']} 条")
            return path


def status(root):
    state = snapshot.read(state_path(root / "library"))
    meta = root / "library/catalog" / state["index_id"]
    if not meta.exists():
        return
    ud = state.get("uda", {})
    print("正式特征库", root / "library")
    print("有效素材", snapshot.read(meta / "manifest.json")["input_rows"], "条")
    with (meta / "current.jsonl").open(encoding="utf-8") as src:
        print("不同文件", len({json.loads(line)["content_id"] for line in src}))
    print("初始范围", state.get("finished_time_range", "全部历史"))
    for dates in coverage(state):
        print("已覆盖", dates)
    print("每日同步截止", datetime.fromtimestamp(state["last_success_s"], BEIJING).isoformat()
          if state["last_success_s"] else "尚未开始")
    print("已提交回补批次", ud.get("backfill_batches", 0), "最近回补", ud.get("last_backfill", "无"))
    imports = csv_progress(state)
    print("已提交 CSV 批次", imports.get("import_batches", 0), "最近导入", imports.get("last_import", "无"))
    pending = root / "state/uda-pending.json"
    if pending.exists():
        print("待续跑", encode(snapshot.read(pending)["request"]))


def import_csv(root, cfg, inference, old, request, pending, *, dry_run, source, worker_class, publish_prefix,
               evaluate_changes):
    state = old.state if old else {}
    if old:
        if state["kind"] not in ("finished", "all") or selection(cfg) != state["selection"]:
            raise ValueError("CSV 导入需要支持成片且授权范围相同的正式库")
        FinishedRange.from_config(cfg).require_same(state)
    pending_file = root / "state/uda-pending.json"
    folder = root / "imports"
    if pending:
        if pending["request"] != request or not valid_sha(pending["batch"]):
            raise ValueError("有待续跑的批次，请用 status 查看并重试原命令")
        path = folder / (pending["batch"] + ".jsonl")
        report = summary(path.with_suffix(".summary.json"), path, expected_dates=FinishedRange.from_config(cfg))
        if (report["batch_id"] != pending["batch"] or report["operation"] != "import"
                or report["previous_batch"] != state.get("batch_id") or report["selection"] != selection(cfg)):
            raise ValueError("CSV 冻结批次与当前库不一致")
        if dry_run:
            return csv_progress(report)["last_import"]
        print("续跑已冻结的 CSV 批次", path.stem, flush=True)
    else:
        tmp = root / "tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=tmp) as work, closing(sqlite3.connect(Path(work) / "input.db")) as db:
            payload, report = csv_import.prepare(db, request, Path(work), old, cfg)
            estimate = report["csv"]["last_import"]
            if dry_run:
                return estimate
            print("CSV 清单", encode(estimate), flush=True)
            if not report["rows_written"]:
                if not old:
                    raise ValueError("CSV 没有已授权的成片，未创建空库")
                return dict(replay(old, publish_prefix), estimate=estimate)
            path = batches.seal(folder, payload, payload.with_suffix(".summary.json"), report)
        pending_file.parent.mkdir(parents=True, exist_ok=True)
        snapshot.save(pending_file, dict(request=request, batch=path.stem))
    result = apply_batch(root / "library", old, path, inference, report, path.stem,
                         source=source, worker_class=worker_class, publish_prefix=publish_prefix,
                         evaluate_changes=evaluate_changes)
    pending_file.unlink()
    return result


def process(root, cfg, inference, *, dt=None, backfill=False, days=None, start_date=None, end_date=None,
            all_history=False, dry_run=False, reconcile=False, allow_shrink=False, source=None,
            worker_class=None, publish_prefix=None, evaluate_changes=None, csv_request=None):
    library = root / "library"
    if evaluate_changes is None:
        evaluate_changes = not (backfill or csv_request)
    if not csv_request and not state_path(library).exists():
        raise ValueError("请先用 update 创建正式库或恢复同步状态")
    if allow_shrink and not dt:
        raise ValueError("确认异常缩量必须显式指定 --dt")
    if backfill and reconcile:
        raise ValueError("历史回补不支持 --reconcile")
    if csv_request and (backfill or dt or reconcile or allow_shrink):
        raise ValueError("CSV 导入与 UDA 全量分区参数互斥")
    if not backfill and (days is not None or start_date or end_date or all_history or (dry_run and not csv_request)):
        raise ValueError("日期范围和 --dry-run 仅用于 backfill")
    pending_file = root / "state/uda-pending.json"
    with (pipeline.locked(root / "exports"),
          nullcontext() if dry_run and not library.exists() else pipeline.locked(library)):
        old = Library(library) if state_path(library).exists() else None
        if not old:
            if (library / "latest.json").exists():
                raise ValueError("已有正式库，请先使用 restore-state 恢复同步状态")
            if not csv_request or batches.locate(root) or (root / "tmp/bootstrap/run.json").exists():
                raise ValueError("请先完成已有的首次建库任务或恢复同步状态")
        elif old.legacy:
            raise ValueError("请先迁移旧版工作目录")
        elif batches.locate(root, previous=mysql_checkpoint(old.state)["batch_id"]):
            raise ValueError("请先提交待处理的 MySQL 批次")
        pending = snapshot.read(pending_file) if pending_file.exists() else None
        if pending and old and pending["batch"] == old.state["batch_id"]:
            if not dry_run:
                pending_file.unlink()
                if backfill and days and pending["request"].get("days") == days:
                    return replay(old, publish_prefix)
            pending = None
        if csv_request:
            return import_csv(root, cfg, inference, old, csv_request, pending, dry_run=dry_run,
                              source=source, worker_class=worker_class, publish_prefix=publish_prefix,
                              evaluate_changes=evaluate_changes)
        if pending and pending["request"].get("command") == "import":
            raise ValueError("有待续跑的 CSV 导入，请用 status 查看并重试原命令")
        dt = dt or (pending["request"]["dt"] if pending else yesterday())
        request = dict(dt=dt, backfill=backfill, days=days, start_date=start_date, end_date=end_date,
                       all_history=all_history, reconcile=reconcile, allow_shrink=allow_shrink)
        if pending and pending["request"] != request and not dry_run:
            raise ValueError("有待续跑的 UDA 批次，请用 status 查看并重试原命令")
        target = history_target(old.state, days, all_history, start_date, end_date) if backfill else None
        if backfill and target and target.end > check_day(dt).date():
            raise ValueError("回补结束日期不能晚于 UDA 业务日")
        with partition_data(root, dt, cfg) as (data, folder):
            data.check(old.state, allow_shrink)
            if backfill:
                requested = [target] if target else []
                missing = list(uncovered(target, coverage(old.state))) if target else []
                if dry_run:
                    estimate = data.estimate(requested, old)
                    imported = csv_progress(old.state).get("import_batches")
                    todo = (estimate if not imported and requested == missing
                            else data.estimate(missing, old, skip_imported=bool(imported)))
                    return dict(dt=dt, requested=[r.record() for r in requested],
                                uncovered=[r.record() for r in missing], **estimate, pending=todo)
                if not missing:
                    return replay(old, publish_prefix)
                chunks = data.months(target) if all_history else [target]
            else:
                if old.state.get("uda", {}).get("daily_dt") == dt and not reconcile:
                    return replay(old, publish_prefix)
                chunks = [None]

            result = None
            for chunk in chunks:
                if result:
                    old = Library(library)
                additions = None
                if chunk:
                    additions = list(uncovered(chunk, coverage(old.state)))
                    if not additions:
                        continue
                path, report, progress = data.freeze(root, folder, old, additions=additions,
                                                     reconcile=reconcile, allow_shrink=allow_shrink)
                stamp = dict(request=request, batch=path.stem, source=data.source)
                if pending and pending != stamp:
                    raise ValueError("待续跑批次的来源、范围或前序状态发生变化")
                snapshot.save(pending_file, stamp)
                print(f"UDA {dt} {report['operation']}，本批 {report['rows_written']} 条，"
                      f"范围 {encode([r.record() for r in additions] if chunk else progress['finished_coverage'])}",
                      flush=True)
                result = apply_batch(library, old, path, inference, report, path.stem,
                                     source=source, worker_class=worker_class, publish_prefix=publish_prefix,
                                     evaluate_changes=evaluate_changes, progress=progress)
                pending_file.unlink()
                pending = None
                print("已提交", path.stem, encode(result["stats"]), flush=True)
            return result


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["bootstrap", "update", "backfill", "import", "status"])
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--input", type=Path)
    inputs.add_argument("--cos-key")
    inputs.add_argument("--cos-prefix")
    parser.add_argument("--dt")
    parser.add_argument("--start-date")
    parser.add_argument("--end-date")
    parser.add_argument("--days", type=int)
    parser.add_argument("--all-history", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--reconcile", action="store_true")
    parser.add_argument("--allow-shrink", action="store_true")
    parser.add_argument("--local-media", type=Path)
    parser.add_argument("--publish-prefix")
    reports = parser.add_mutually_exclusive_group()
    reports.add_argument("--no-report", dest="evaluate_changes", action="store_false")
    reports.add_argument("--with-report", dest="evaluate_changes", action="store_true")
    parser.set_defaults(evaluate_changes=None)
    args = parser.parse_args()
    request = None
    if args.command == "import":
        request = csv_import.request_for(args.input, args.cos_key, args.cos_prefix)
    elif args.input or args.cos_key or args.cos_prefix:
        parser.error("只有 import 接受 CSV 输入")
    root = data_root()
    if args.command == "status":
        return status(root)
    cfg = export_snapshot.load_config(export_snapshot.CONFIG)
    if args.command == "bootstrap":
        print(bootstrap(root, cfg, args.dt))
        return
    inference = snapshot.read(ROOT / "configs/inference.json")
    source = media.Media(args.local_media, inference["max_file_bytes"]) if args.local_media else None
    result = process(root, cfg, inference, dt=args.dt, backfill=args.command == "backfill", csv_request=request,
                     days=args.days, all_history=args.all_history, start_date=args.start_date, end_date=args.end_date,
                     dry_run=args.dry_run, reconcile=args.reconcile, allow_shrink=args.allow_shrink, source=source,
                     publish_prefix=args.publish_prefix, evaluate_changes=args.evaluate_changes)
    print(encode(result))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, RuntimeError, sqlite3.Error, KeyError) as exc:
        raise SystemExit(f"UDA 处理停止 · {exc}") from None
