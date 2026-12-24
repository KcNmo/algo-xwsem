"""run_phase1.sh 的文件操作。沿用正式清单、素材库和报告的校验逻辑。"""
import sys

from tools import batches, export_snapshot as exporter
from xwsem import snapshot
from xwsem.evaluation.business.report import TEMPLATE, load_config
from xwsem.evaluation.report import evaluate
from xwsem.evaluation.scoring import load_rules, version
from xwsem.layout import data_root, library_partition
from xwsem.features.index import Library
from xwsem.features.reader import lines
from xwsem.features.sync import initialize, publish_current, summary
from xwsem.finished_range import FinishedRange, mysql_checkpoint
from xwsem.storage import settings, validate_output
from xwsem.records import digest, encode, inspect, sha


def locate(batch=None):
    print(batches.locate(data_root(), batch=batch) or "")


def pending(source_mode=""):
    state = snapshot.read(data_root() / "state/sync.json")
    if source_mode == "mysql" and "uda" in state:
        raise ValueError("当前库已使用 UDA，请用 tools/5090/uda.sh 更新")
    print(batches.locate(data_root(), previous=mysql_checkpoint(state)["batch_id"]) or "")


def initial():
    path = batches.locate(data_root())
    if not path or not path.is_file():
        raise ValueError("请补齐 exports 分区内的首次清单及同名摘要")
    return path


def export_history():
    flags = ["--kind", "finished"]
    exporter.run(exporter.arguments([*flags, "--check-db", "--incremental"], False))
    flags.append("--all-albums")
    estimate = exporter.run(exporter.arguments([*flags, "--dry-run"], False))
    print(FinishedRange.from_config(estimate), "预计导出", estimate["totals"]["rows_expected"], "条成片")
    path = batches.freeze(data_root(), flags)
    print(f"已导出 {path} 和 {path.with_suffix('.summary.json')}")
    return path


def export_daily(reconcile="0"):
    root = data_root()
    state_file = root / "state/sync.json"
    state = snapshot.read(state_file)
    target = batches.delta(root, state_file, reconcile=reconcile == "1")
    meta = target.with_suffix(".summary.json")
    info = summary(meta, target)
    if (info["previous_batch"] != mysql_checkpoint(state)["batch_id"] or info["start_s"] != state["last_success_s"]
            or info["kind"] != state["kind"] or info["selection"] != state["selection"]):
        raise ValueError("已有增量批次与回传状态不匹配")
    print(f"请传输 {target} 和 {meta}\nGPU 机执行 ./tools/5090/mysql.sh sync --batch {target.stem} --publish --no-report")
    return target


def check(dt="", source_mode=""):
    history = initial()
    info = summary(history.with_suffix(".summary.json"), history)
    actual_source = "uda" if "uda" in info else "mysql"
    if source_mode and source_mode != actual_source:
        raise ValueError(f"首次批次来源不匹配，请用 tools/5090/{actual_source}.sh 续跑")
    if dt and info.get("uda", {}).get("source", {}).get("dt") != dt:
        raise ValueError("首次批次业务日不匹配，请恢复原参数")
    if info["mode"] != "export" or info["kind"] != "finished":
        raise ValueError("首次建库需要 --kind finished 的全量清单")
    config = exporter.load_config(exporter.CONFIG)
    dates = FinishedRange.from_config(config)
    dates.require_same(info)
    allowed = config["allowed_album_ids"]
    if "uda" in info and info["selection"] != (sorted(map(str, allowed)) if allowed else "all"):
        raise ValueError("UDA 首次清单与当前专辑授权选择不同")
    if allowed is not None and not set(info["albums"]) <= set(map(str, allowed)):
        raise ValueError("清单超出配置的授权专辑范围")
    stats = inspect(history, dates=dates)
    if stats.get("skipped_by_date"):
        raise ValueError("冻结清单包含创建日期范围外的成片，请核对原始导出")
    print(f"{dates}，预计处理 {stats['total']} 条成片")
    print(encode(stats))
    if stats.get("finished") != info["rows_written"] or stats["total"] != stats["finished"] or stats["missing_key"]:
        raise ValueError("成片条数不匹配或缺少 COS Key，请核对原始导出")
    work = data_root() / "tmp/bootstrap"
    run = work / "run.json"
    source = work / "export_digest.json"
    if run.exists() and snapshot.read(run)["input_sha"] != info["sha256"]:
        raise ValueError("清单与已有全量作业不匹配，请恢复首次导出的两个文件")
    if source.exists() and snapshot.read(source) != digest(info):
        raise ValueError("全量导出摘要发生变化，请恢复首次导出的两个文件")


def bind():
    # 两次导出可能行内容完全相同但时间窗口不同，首次全量计算前冻结导出边界。
    stamp = digest(summary(initial().with_suffix(".summary.json")))
    source = data_root() / "tmp/bootstrap/export_digest.json"
    if source.exists() and snapshot.read(source) != stamp:
        raise ValueError("全量导出摘要发生变化")
    source.parent.mkdir(parents=True, exist_ok=True)
    snapshot.save(source, stamp)


def output_prefix():
    cfg = settings()
    validate_output(cfg)
    return cfg["output"]["prefix"]


def init(publish_prefix=None):
    root = data_root()
    base = root / "library"
    info = initial().with_suffix(".summary.json")
    source = root / "tmp/bootstrap/export_digest.json"
    if source.exists() and snapshot.read(source) != digest(summary(info)):
        raise ValueError("请使用首次全量计算的导出摘要")
    if not (root / "state/sync.json").exists() and not (base / "latest.json").exists():
        initialize(base, source.parent, info, publish_prefix=publish_prefix)
    else:
        library = Library(base)
        frozen = summary(info)
        if library.manifest["progress"].get("initial_batch") != frozen["batch_id"]:
            raise ValueError("已有素材库与首次导出不匹配，停止建库")
        print("保留已初始化的素材库和当前同步进度")
        if publish_prefix:
            publish_current(base, publish_prefix)
            return
    print(encode(Library(base).verify()))


def report(query_id, publish="0"):
    library = Library(data_root() / "library")
    if not query_id:
        query_id = next((key[-2] for key in library.index if key[1] == "finished"), None)
    if not query_id:
        raise ValueError("当前没有可评成片")
    index = library.snapshot_id
    rules = version(load_rules())
    key = digest([index, query_id, rules, load_config(), sha(TEMPLATE)])
    out = data_root() / "reports" / library_partition(library.state) / f"check-{key}"
    files = ("summary.csv", "details.jsonl", "business_report.html", "business_summary.csv")
    if out.exists():
        saved = snapshot.read(out / "manifest.json")
        if (saved["history_snapshot"] != index or saved["query_snapshot"] != index
                or saved["evaluation_version"] != rules
                or any(sha(out / name) != saved["checksums"][name] for name in files)
                or {row["query"]["asset_id"] for row in lines(out / "details.jsonl")} != {query_id}):
            raise ValueError(f"报告校验失败，请检查 {out}")
        print("复用已校验的报告")
    else:
        view = library.view()
        evaluate(view, view, out, selected=[query_id])
    if publish == "1":
        remote = snapshot.Archive(output_prefix(), out.relative_to(data_root()).as_posix())
        for name in (*files, "manifest.json"):
            remote.upload(out / name, name)
        print(encode(dict(bucket=remote.bucket, prefix=remote.prefix, verified=remote.verified)))
    print(f"素材 {query_id} 的业务报告位于 {out / 'business_report.html'}")


if __name__ == "__main__":
    actions = {"locate": locate, "pending": pending, "export": export_history, "export-daily": export_daily,
               "check": check, "bind": bind,
               "init": init, "report": report, "prefix": lambda: print(output_prefix()),
               "publish": lambda: publish_current(data_root() / "library", output_prefix())}
    try:
        actions[sys.argv[1]](*sys.argv[2:])
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        raise SystemExit(f"阶段中止 · {exc}") from None
