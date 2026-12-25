import argparse
import os
import shutil
from pathlib import Path

from . import media, pipeline, snapshot
from .features.planner import Job, MODES
from .features.spec import configure
from .features.version import feature_version
from .finished_range import FinishedRange
from .records import encode, inspect, sha
from .resources import ROOT


def input_dates(path):
    # 正式库的当前索引已经包含全部已覆盖区间，专项任务也要读取回补结果。
    from .features.index import is_library
    if path.is_dir() and is_library(path):
        return FinishedRange()
    return FinishedRange.configured()


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="玄武素材向量化与离线重复度评测")
    commands = parser.add_subparsers(dest="cmd", required=True)
    commands.add_parser("inspect").add_argument("input", type=Path)
    from .clustering import add_command
    add_command(commands)
    p = commands.add_parser("business", help="使用已有技术报告重新生成业务报告")
    p.add_argument("--report", type=Path, required=True, help="包含 manifest.json 和 details.jsonl 的评测目录")
    p.add_argument("--output", type=Path, required=True, help="新的业务报告目录")
    p.add_argument("--business-config", type=Path, help="自定义业务文案和展示配置")
    p.add_argument("--publish", action="store_true", help="带上原技术明细，发布完整报告")
    p = commands.add_parser("evaluate", help="CPU 分块扫描，生成技术和业务重复度报告")
    p.add_argument("--history", type=Path, required=True, help="历史工作目录或快照目录")
    p.add_argument("--queries", type=Path, required=True, help="待评工作目录或快照目录")
    p.add_argument("--output", type=Path, required=True, help="新报告目录")
    p.add_argument("--rules", type=Path, help="自定义评分规则 JSON")
    p.add_argument("--business-config", type=Path, help="自定义业务文案和展示配置")
    p.add_argument("--query-id", action="append", default=[], help="只评指定业务 ID，可多次传入")
    p.add_argument("--cutoff-s", type=int, help="仅比较截止秒数前可见的版本，需要 available_from")
    p.add_argument("--top-k", type=int, default=5, help="每个评分模式保留的示例数，不影响统计")
    p.add_argument("--batch-size", type=int, default=16)
    p.add_argument("--block-size", type=int, default=1024)
    p.add_argument("--write-pairs", action="store_true", help="输出全部合格素材对，仅推荐小样标定")
    p.add_argument("--publish", action="store_true", help="校验后发布至 DMP，全部素材对仅留本机")
    p = commands.add_parser("publish-report", help="补发已生成的评测报告，不重算向量或评分")
    p.add_argument("--report", type=Path, required=True)
    p = commands.add_parser("report-get", help="读取 COS 报告索引，省略查询条件时返回最新日报")
    selectors = p.add_mutually_exclusive_group()
    selectors.add_argument("--asset-id")
    selectors.add_argument("--batch-id")
    p.add_argument("--scope-id", default="")
    p.add_argument("--detail", action="store_true", help="读取该素材各版本的完整评测明细")
    for cmd, help_text in (("init-library", "接入一次全量快照"), ("sync", "提交每日增量或全量元数据对账"),
                           ("migrate-library", "从已有库迁移有效特征"),
                           ("publish-library", "补发本地库至 COS"), ("restore-state", "校验当前发布并恢复本地进度"),
                           ("compact", "按当前有效索引整理基础快照"), ("verify-library", "校验素材库")):
        p = commands.add_parser(cmd, help=help_text)
        p.add_argument("--library", type=Path, required=True)
        if cmd not in ("verify-library", "restore-state"):
            p.add_argument("--publish-prefix", required=cmd == "publish-library", help="提交前备份素材库至 COS 输出桶")
        if cmd == "init-library":
            p.add_argument("--work", type=Path, required=True)
            p.add_argument("--summary", type=Path, required=True, help="对应全量导出摘要")
        if cmd == "migrate-library":
            p.add_argument("--source", type=Path, required=True)
        if cmd in ("compact", "migrate-library"):
            p.add_argument("--part-rows", type=int, default=1024)
        if cmd == "sync":
            p.add_argument("--input", type=Path, required=True)
            p.add_argument("--summary", type=Path, help="默认读取同名 .summary.json")
            p.add_argument("--config", type=Path, default=ROOT / "configs/inference.json")
            p.add_argument("--local-media", type=Path)
            p.add_argument("--cache", type=Path)
            p.add_argument("--stage-prefix")
            p.add_argument("--recheck-media", action="store_true", help="重新下载核验本次清单中的有效视频")
            p.add_argument("--no-report", action="store_true", help="只计算特征和发布，不生成日报")
    for cmd in ("doctor", "plan", "run", "verify", "publish"):
        p = commands.add_parser(cmd)
        if cmd in {"doctor", "plan", "run"}:
            p.add_argument("--feature", default="base", help="内置特征组名或任务声明 JSON 路径")
            p.add_argument("--config", type=Path, default=ROOT / "configs/inference.json")
        if cmd not in {"doctor", "plan"}:
            p.add_argument("--work", type=Path, required=True)
        if cmd in {"plan", "run"}:
            p.add_argument("--input", type=Path, required=True, help="原始 JSONL 或已校验的 base 快照")
            p.add_argument("--existing", type=Path, help="同组旧快照或失败工作目录，执行时与计划保持一致")
        if cmd == "plan":
            p.add_argument("--mode", choices=MODES, default="all")
            p.add_argument("--selected-only", action="store_true", help="仅产出本次选中的子集，不带回已有成功行")
            p.add_argument("--feature-version", help="要求当前特征版本与该摘要一致")
            p.add_argument("--album-id", action="append", default=[], help="限定目标专辑，可重复")
            p.add_argument("--asset-id", action="append", default=[], help="限定素材 ID，可重复")
            p.add_argument("--asset-list", type=Path, help="每行一个素材 ID，与 --asset-id 取并集")
            p.add_argument("--output", type=Path, required=True)
        if cmd == "run":
            p.add_argument("--plan", type=Path, help="重验并执行已冻结的回填计划")
            p.add_argument("--local-media", type=Path)
            p.add_argument("--cache", type=Path)
            p.add_argument("--stage-prefix", help="在输出桶增量备份和恢复已完成的分片")
        if cmd == "publish":
            p.add_argument("--prefix", required=True)
    args = parser.parse_args()
    if args.cmd == "inspect":
        result = inspect(args.input, dates=FinishedRange.configured())
    elif args.cmd == "cluster-publish":
        from .clustering.publish import publish
        result = publish(args.report)
    elif args.cmd == "cluster":
        from .clustering.report import cluster
        options = vars(args).copy()
        options.pop("cmd")
        result = cluster(**options)
    elif args.cmd == "init-library":
        from .features.sync import initialize
        result = initialize(args.library, args.work, args.summary, publish_prefix=args.publish_prefix,
                            expected_dates=FinishedRange.configured())
    elif args.cmd == "verify-library":
        from .features.index import Library
        result = Library(args.library).verify()
    elif args.cmd == "migrate-library":
        from .features.sync import migrate_library
        result = migrate_library(args.source, args.library, part_rows=args.part_rows, publish_prefix=args.publish_prefix)
    elif args.cmd == "restore-state":
        from .features.sync import restore_state
        result = restore_state(args.library)
    elif args.cmd == "publish-library":
        from .features.sync import publish_current
        result = publish_current(args.library, args.publish_prefix)
    elif args.cmd == "compact":
        from .features.sync import compact
        result = compact(args.library, part_rows=args.part_rows, publish_prefix=args.publish_prefix)
    elif args.cmd == "sync":
        from .features.sync import sync
        cfg = snapshot.read(args.config)
        source = media.Media(args.local_media, cfg["max_file_bytes"]) if args.local_media else None
        result = sync(args.library, args.input, cfg, summary_path=args.summary, cache=args.cache,
                      source=source, recheck=args.recheck_media,
                      evaluate_changes=not args.no_report,
                      stage_prefix=args.stage_prefix, publish_prefix=args.publish_prefix,
                      expected_dates=FinishedRange.configured())
    elif args.cmd == "business":
        from .evaluation.business.report import regenerate
        result = regenerate(args.report, args.output, args.business_config, complete=args.publish)
        if args.publish:
            from .evaluation.publish import publish_report
            result["published"] = publish_report(args.output)
    elif args.cmd == "evaluate":
        from .evaluation.report import evaluate
        result = evaluate(args.history, args.queries, args.output, rules_path=args.rules,
                          selected=args.query_id, cutoff=args.cutoff_s, top_k=args.top_k,
                          business_config=args.business_config,
                          batch_size=args.batch_size, block_size=args.block_size, write_pairs=args.write_pairs)
        if args.publish:
            from .evaluation.publish import publish_report
            result["published"] = publish_report(args.output)
    elif args.cmd == "publish-report":
        from .evaluation.publish import publish_report
        result = publish_report(args.report)
    elif args.cmd == "report-get":
        from .evaluation.publish import lookup
        if (args.scope_id or args.detail) and not args.asset_id:
            parser.error("--scope-id 和 --detail 需要配合 --asset-id")
        result = lookup(asset_id=args.asset_id, scope_id=args.scope_id, batch_id=args.batch_id, detail=args.detail)
    elif args.cmd in {"verify", "publish"}:
        with pipeline.locked(args.work):
            root = args.work / "snapshot"
            result = snapshot.publish(root, args.prefix) if args.cmd == "publish" else snapshot.verify(root)
            manifest = snapshot.read(root / "manifest.json")
            result.update(feature_group=manifest.get("feature_group", "base"),
                          feature_version=feature_version(manifest), snapshot_id=sha(root / "manifest.json"))
    else:
        cfg = snapshot.read(args.config)
        settings = configure(cfg, args.feature)
        for name in (() if args.cmd == "plan" else ("ffmpeg", "ffprobe")):
            if not shutil.which(name):
                parser.error(f"缺少 {name}")
        if args.cmd == "plan":
            desc = pipeline.describe(settings)
            if args.feature_version and args.feature_version != desc["feature_version"]:
                parser.error("特征版本与指定摘要不同")
            if args.asset_list:
                names = args.asset_list.read_text(encoding="utf-8-sig").splitlines()
                assets = [s.strip() for s in names if s.strip()]
                if not assets:
                    parser.error("素材 ID 文件为空")
                args.asset_id.extend(assets)
            job = Job(args.input, desc, existing=args.existing, mode=args.mode,
                      albums=args.album_id, assets=args.asset_id, selected_only=args.selected_only,
                      dates=input_dates(args.input))
            result = job.write(args.output)
        elif args.cmd == "doctor":
            import torch
            desc = pipeline.describe(settings)
            cards = []
            for gpu in sum(settings["gpus"].values(), []):
                with torch.cuda.device(gpu):
                    x = torch.ones((32, 32), device=f"cuda:{gpu}", dtype=torch.bfloat16)
                    if (x @ x)[0, 0].item() != 32:
                        raise RuntimeError("GPU 矩阵运算异常")
                    cards.append(dict(id=gpu, name=torch.cuda.get_device_name(),
                                      free_mb=torch.cuda.mem_get_info()[0] >> 20))
            result = dict(cards=cards, torch=torch.__version__,
                          **{k: v for k, v in desc.items() if k not in {"dims", "feature_spec"}})
        else:
            source = media.Media(args.local_media, cfg["max_file_bytes"]) if args.local_media else None
            result = pipeline.run(args.input, args.work, cfg, source, args.cache, stage_prefix=args.stage_prefix,
                                  feature=settings["task"], plan=args.plan, existing=args.existing,
                                  dates=input_dates(args.input))
    print(encode(result), flush=True)
