"""同机调度入口。复用上次成功水位对应的待处理导出，失败后原命令重试。"""
import argparse
import os
from pathlib import Path

from xwsem import media, pipeline, snapshot
from xwsem.layout import runtime, state_path
from xwsem.features.sync import sync
from xwsem.records import encode
from xwsem.resources import ROOT

if __package__:
    from . import batches, export_snapshot
else:
    import batches, export_snapshot


def run(args):
    root = args.library
    with pipeline.locked(runtime(root) / "exports"):
        path = batches.delta(runtime(root), state_path(root), config=args.export_config, cutoff=args.cutoff_s,
                             overlap=args.overlap_s, reconcile=args.reconcile)
        cfg = snapshot.read(args.config)
        source = media.Media(args.local_media, cfg["max_file_bytes"]) if args.local_media else None
        return sync(root, path, cfg, cache=args.cache, source=source, recheck=args.recheck_media,
                    compare_daily=args.compare_daily, evaluate_changes=not args.no_report,
                    stage_prefix=args.stage_prefix, publish_prefix=args.publish_prefix)


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", type=Path, required=True)
    parser.add_argument("--export-config", type=Path, default=export_snapshot.CONFIG)
    parser.add_argument("--config", type=Path, default=ROOT / "configs/inference.json")
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--local-media", type=Path)
    parser.add_argument("--stage-prefix")
    parser.add_argument("--publish-prefix")
    parser.add_argument("--no-report", action="store_true")
    parser.add_argument("--compare-daily", action="store_true")
    parser.add_argument("--reconcile", action="store_true")
    parser.add_argument("--recheck-media", action="store_true")
    parser.add_argument("--overlap-s", type=int, default=300)
    parser.add_argument("--cutoff-s", type=int)
    print(encode(run(parser.parse_args(argv))), flush=True)


if __name__ == "__main__":
    main()
