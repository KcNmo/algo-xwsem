"""run_phase1.sh 的文件操作。沿用正式清单、素材库和报告的校验逻辑。"""
import os
from pathlib import Path
import sys
import tempfile

from tools import export_snapshot as exporter
from xwsem import snapshot
from xwsem.evaluation.business.report import TEMPLATE, load_config
from xwsem.evaluation.report import evaluate
from xwsem.evaluation.scoring import load_rules, version
from xwsem.features.identity import valid_sha
from xwsem.features.index import Library, STATE
from xwsem.features.reader import lines
from xwsem.features.sync import initialize, publish_current, summary
from xwsem.storage import settings, validate_output
from xwsem.records import digest, encode, inspect, sha

HISTORY = Path("data/history.jsonl")
SUMMARY = HISTORY.with_suffix(".summary.json")
FULL = Path("work/full")
BASE = Path("work/base")
SOURCE = FULL / "export_digest.json"


def export_pair(target, flags):
    """导出过程中断时，仅临时目录中可能留下半批文件。已存在的目标不覆盖。"""
    with tempfile.TemporaryDirectory(dir=target.parent) as staging:
        temp = Path(staging) / target.name
        args = exporter.arguments([*flags, "--output", str(temp)], False)
        exporter.run(args)
        summary(args.summary, temp)
        for src in (temp, args.summary):
            os.link(src, target.parent / src.name)


def export_history():
    flags = ["--kind", "finished"]
    exporter.run(exporter.arguments([*flags, "--check-db", "--incremental"], False))
    flags.append("--all-albums")
    estimate = exporter.run(exporter.arguments([*flags, "--dry-run"], False))
    print("预计导出", estimate["totals"]["rows_expected"], "条成片")
    export_pair(HISTORY, flags)


def export_daily():
    state_file = Path("data") / STATE
    state = snapshot.read(state_file)
    batch = state["batch_id"]
    if not valid_sha(batch) or state["kind"] != "finished":
        raise ValueError("需要成片库的有效同步状态")
    # 以同步前的提交为批次名，重复执行只交付原批次，不能跨过尚未提交的窗口。
    target = Path("data/daily") / f"{batch}.jsonl"
    meta = target.with_suffix(".summary.json")
    if not target.exists() and not meta.exists():
        scope = ["--all-albums"] if state["selection"] == "all" else ["--albums", *state["selection"]]
        export_pair(target, [*scope, "--kind", "finished", "--incremental", "--state", str(state_file)])
    info = summary(meta, target)
    if (info["mode"] != "incremental" or info["previous_batch"] != batch
            or info["start_s"] != state["last_success_s"] or info["selection"] != state["selection"]):
        raise ValueError("已有增量批次与回传状态不匹配")
    print(f"请传输 {target} 和 {meta}\nGPU 机执行 bash tools/run_phase1.sh sync --batch {batch}")


def check():
    if not HISTORY.is_file() or not SUMMARY.is_file():
        raise ValueError(f"需要同一次导出的 {HISTORY} 和 {SUMMARY}，请补齐原文件")
    info = summary(SUMMARY, HISTORY)
    if info["mode"] != "export" or info["kind"] != "finished":
        raise ValueError("首次建库需要 --kind finished 的全量清单")
    allowed = exporter.load_config(exporter.CONFIG)["allowed_album_ids"]
    if allowed is not None and not set(info["albums"]) <= set(map(str, allowed)):
        raise ValueError("清单超出配置的授权专辑范围")
    stats = inspect(HISTORY)
    print(encode(stats))
    if stats.get("finished") != info["rows_written"] or stats["total"] != stats["finished"] or stats["missing_key"]:
        raise ValueError("成片条数不匹配或缺少 COS Key，请核对原始导出")
    run = FULL / "run.json"
    if run.exists() and snapshot.read(run)["input_sha"] != info["sha256"]:
        raise ValueError("清单与已有全量作业不匹配，请恢复首次导出的两个文件")
    if SOURCE.exists() and snapshot.read(SOURCE) != digest(info):
        raise ValueError("全量导出摘要发生变化，请恢复首次导出的两个文件")


def bind():
    # 两次导出可能行内容完全相同但时间窗口不同，首次全量计算前冻结导出边界。
    stamp = digest(summary(SUMMARY))
    if SOURCE.exists():
        if snapshot.read(SOURCE) != stamp:
            raise ValueError("全量导出摘要发生变化")
    else:
        FULL.mkdir(parents=True, exist_ok=True)
        snapshot.save(SOURCE, stamp)


def output_prefix():
    cfg = settings()
    validate_output(cfg)
    return cfg["output"]["prefix"]


def init(publish_prefix=None):
    if SOURCE.exists() and snapshot.read(SOURCE) != digest(summary(SUMMARY)):
        raise ValueError("请使用首次全量计算的导出摘要")
    if not (BASE / STATE).exists():
        initialize(BASE, FULL, SUMMARY, publish_prefix=publish_prefix)
    else:
        # 一次导出只允许接入一次。每日更新后仍核对初始快照，绝不回退当前水位。
        source = FULL / "snapshot/manifest.json"
        checksum = sha(source)
        saved = BASE / "full" / checksum / "snapshot/manifest.json"
        info = summary(SUMMARY)
        state = snapshot.read(BASE / STATE)
        if (not saved.exists() or sha(saved) != checksum or snapshot.read(source)["input_sha"] != info["sha256"]
                or state["selection"] != info["selection"] or state["last_success_s"] < info["cutoff_s"]
                or (state["last_success_s"] == info["cutoff_s"] and state["batch_id"] != digest(info))):
            raise ValueError("已有素材库与首次导出不匹配，停止建库")
        print("保留已初始化的素材库和当前同步进度")
        if publish_prefix:
            publish_current(BASE, publish_prefix)
            return
    print(encode(Library(BASE).verify()))


def report(query_id):
    library = Library(BASE)
    if not query_id:
        query_id = next((key[-2] for key in library.index if key[1] == "finished"), None)
    if not query_id:
        raise ValueError("当前没有可评成片")
    index = library.snapshot_id
    rules = version(load_rules())
    key = digest([index, query_id, rules, load_config(), sha(TEMPLATE)])
    out = Path("work/reports") / f"check-{key}"
    if out.exists():
        saved = snapshot.read(out / "manifest.json")
        files = ("summary.csv", "details.jsonl", "business_report.html", "business_summary.csv")
        if (saved["history_snapshot"] != index or saved["query_snapshot"] != index
                or saved["evaluation_version"] != rules
                or any(sha(out / name) != saved["checksums"][name] for name in files)
                or {row["query"]["asset_id"] for row in lines(out / "details.jsonl")} != {query_id}):
            raise ValueError(f"报告校验失败，请检查 {out}")
        print("复用已校验的报告")
    else:
        view = library.view()
        evaluate(view, view, out, selected=[query_id])
    print(f"素材 {query_id} 的业务报告位于 {out / 'business_report.html'}")


if __name__ == "__main__":
    actions = {"export": export_history, "export-daily": export_daily, "check": check, "bind": bind,
               "init": init, "report": report, "prefix": lambda: print(output_prefix()),
               "publish": lambda: publish_current(BASE, output_prefix())}
    try:
        actions[sys.argv[1]](*sys.argv[2:])
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        raise SystemExit(f"阶段中止 · {exc}") from None
