"""同机调度入口。复用上次成功水位对应的待处理导出，失败后原命令重试。"""
import argparse
import os
from pathlib import Path
import tempfile
import time

from xwsem import media, pipeline, snapshot
from xwsem.features.index import STATE
from xwsem.features.sync import sync
from xwsem.records import encode, valid_sha
from xwsem.resources import ROOT

if __package__:
    from . import export_snapshot
else:
    import export_snapshot


def run(args):
    root = args.library
    with pipeline.locked(root / "inbox"):
        state = snapshot.read(root / STATE)
        if not valid_sha(state["batch_id"]):
            raise ValueError("同步批次标识无效")
        folder = root / "inbox" / state["batch_id"]
        path = folder / "delta.jsonl"
        if not folder.exists():
            end = args.cutoff_s if args.cutoff_s is not None else int(time.time())
            selection = state["selection"]
            scope = ["--all-albums"] if selection == "all" else ["--albums", *selection]
            with tempfile.TemporaryDirectory(dir=folder.parent) as staging:
                argv = [*scope, "--kind", state["kind"], "--state", str(root / STATE),
                        "--reconcile" if args.reconcile else "--incremental",
                        "--config", str(args.export_config), "--cutoff-s", str(end),
                        "--overlap-s", str(args.overlap_s), "--output", str(Path(staging) / path.name)]
                export_snapshot.run(export_snapshot.arguments(argv, False))
                Path(staging).rename(folder)
        else:
            print("重试已冻结的导出文件", path, flush=True)
        cfg = snapshot.read(args.config)
        source = media.Media(args.local_media, cfg["max_file_bytes"]) if args.local_media else None
        return sync(root, path, cfg, cache=args.cache, source=source, recheck=args.recheck_media,
                    compare_daily=args.compare_daily, stage_prefix=args.stage_prefix, publish_prefix=args.publish_prefix)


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
    parser.add_argument("--compare-daily", action="store_true")
    parser.add_argument("--reconcile", action="store_true")
    parser.add_argument("--recheck-media", action="store_true")
    parser.add_argument("--overlap-s", type=int, default=300)
    parser.add_argument("--cutoff-s", type=int)
    print(encode(run(parser.parse_args(argv))), flush=True)


if __name__ == "__main__":
    main()
