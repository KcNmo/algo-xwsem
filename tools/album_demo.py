"""5090 专辑演示。预估阶段只用标准库，原始 CSV 和已下载的模型不变。"""
import argparse
from collections import Counter
import csv
from datetime import date, datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

BEIJING = timezone(timedelta(hours=8))
PYTHON = ".venv/bin/python"
CLI = ".venv/bin/xwsem"


def resolve_csv(base, args):
    if args.input:
        return args.input
    period = f"{args.start_date}_{args.end_date}"
    candidates = [p for root in (base, Path("data")) for p in
                  (root / "imports" / period).glob("dt=*/finished.csv")]
    if (base / "imports/finished.csv").is_file():
        candidates.append(base / "imports/finished.csv")
    if len(set(p.resolve() for p in candidates)) != 1:
        raise ValueError("找不到唯一清单，请加 --input /绝对路径/finished.csv")
    return candidates[0]


def select_csv(path, args, out):
    csv.field_size_limit(16 * 1024 * 1024)
    seen, counts, size = set(), Counter(), 0
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f, strict=True)
        if not {"asset_id", "album_id", "create_time", "file_pid"} <= set(reader.fieldnames or []):
            raise ValueError("缺少素材 ID、专辑 ID、创建时间或原片 Key")
        writer = csv.DictWriter(out, reader.fieldnames)
        writer.writeheader()
        for row in reader:
            if row["album_id"] != args.album_id:
                continue
            day = datetime.fromtimestamp(int(row["create_time"]), BEIJING).date()
            if not args.start_date <= day <= args.end_date:
                continue
            if row["asset_id"] in seen:
                raise ValueError("专辑内存在重复业务 ID，请先核实清单")
            seen.add(row["asset_id"])
            counts[day.isoformat()] += 1
            size += int(row.get("file_size") or 0)
            writer.writerow(row)
    if not counts:
        raise ValueError("在指定时间内未找到该专辑")
    return dict(album_id=args.album_id, total=len(seen), days=dict(sorted(counts.items())),
                baseline=counts[min(counts)], size_gib=round(size / 2**30, 3))


def file_digest(path):
    checksum = hashlib.sha256()
    with path.open("rb") as src:
        for block in iter(lambda: src.read(1024 * 1024), b""):
            checksum.update(block)
    return checksum.hexdigest()


def previews(report, limit):
    """复核页按文件摘要关联本地选中的原片。仅下载已通过入库校验的素材。"""
    from xwsem.features.index import Library
    from xwsem.media import Media
    from xwsem.resources import ROOT
    from xwsem.layout import data_root
    lib = Library(data_root() / "library")
    if lib.snapshot_id != json.loads((report / "manifest.json").read_text())["snapshot_id"]:
        raise ValueError("预览时素材库已变化")
    with (report / "review_pairs.csv").open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    def priority(pair):
        reasons = pair["reasons"].split(",")
        return (0 if "direct" in reasons else 1 if "alias" in reasons else 2 if pair["history"] else 3,
                -date.fromisoformat(pair["date"]).toordinal(), -float(pair["overall"] or pair["visual_context"] or 0))
    keys = {r[prefix + "content_id"] for r in sorted(rows, key=priority)[:limit] for prefix in ("", "reference_")}
    if not keys:
        return
    source = Media(None, json.loads((ROOT / "configs/inference.json").read_text())["max_file_bytes"])
    folder = report.parent / "previews"
    folder.mkdir(exist_ok=True)
    for _, row in lib.index.values():
        cid = row["content_id"]
        if cid in keys:
            if not re.fullmatch("[a-f0-9]{64}", cid):
                raise ValueError("无效文件摘要")
            with tempfile.TemporaryDirectory(dir=folder) as tmp:
                target = Path(tmp) / "original"
                digest, _ = source.fetch(row, target)
                if digest != cid:
                    raise ValueError("原片已变更，停止预览")
                target.rename(folder / (cid + Path(row["file_pid"]).suffix.lower()))
            keys.remove(cid)
    if keys:
        raise ValueError("未找到对应原片")
    print("复核页点击「关联本地原片」，选择此目录中的视频", folder)


def run(args):
    base = Path(os.environ.get("XWSEM_DATA_ROOT") or "/data/xwsem").resolve()
    if (not re.fullmatch("[1-9][0-9]*", args.album_id) or args.start_date > args.end_date
            or args.preview_pairs < 0):
        raise ValueError("无效专辑、日期或预览数量")
    config = Path(os.environ.get("XWSEM_EXPORT_CONFIG") or "configs/export.json")
    if not config.exists() and not os.environ.get("XWSEM_EXPORT_CONFIG"):
        config = Path("configs/defaults/export.json")
    allowed = json.loads(config.read_text(encoding="utf-8")).get("allowed_album_ids")
    if allowed is not None and args.album_id not in set(map(str, allowed)):
        raise ValueError("专辑不在导出授权列表中")
    path = resolve_csv(base, args)
    with tempfile.TemporaryDirectory() as temp:
        selected = Path(temp) / "selected.csv"
        with selected.open("w", encoding="utf-8", newline="") as dst:
            stats = select_csv(path, args, dst)
        stamp = file_digest(selected)
        suffix = f"demo/album{args.album_id}/{args.start_date}_{args.end_date}/{stamp[:16]}"
        root = base / suffix
        print("清单", path, json.dumps(stats, ensure_ascii=False))
        print("独立目录", root)
        if args.dry_run:
            return
        defaults = json.loads(Path("configs/clustering.json").read_text(encoding="utf-8"))
        override = json.loads(args.cluster_config.read_text(encoding="utf-8")) if args.cluster_config else {}
        limit = override.get("review", {}).get("max_records", defaults["review"]["max_records"])
        if type(limit) is not int or stats["total"] > limit:
            raise ValueError("超出精确复核上限，请缩短日期范围或仅对已建库数据执行 xwsem cluster")
        root.mkdir(parents=True, exist_ok=True)
        with (root / ".demo.lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            source = root / "selected.csv"
            if not source.exists():
                with tempfile.TemporaryDirectory(dir=root) as work:
                    stage = Path(work) / "selected.csv"
                    shutil.copyfile(selected, stage)
                    stage.rename(source)
            if file_digest(source) != stamp:
                raise ValueError("独立目录内清单已改变")
            os.environ.update(XWSEM_DATA_ROOT=str(root), XWSEM_COS_DOWNLOAD_MODE="sdk",
                              XWSEM_READBACK="cos", PYTHONPATH=str(Path("src").resolve()))
            if not args.local_only:
                from xwsem.storage_config import settings
                os.environ["XWSEM_OUTPUT_PREFIX"] = settings()["output"]["prefix"] + "/" + suffix
            if not args.report_only:
                weights = base / "weights"
                if not weights.is_dir():
                    raise ValueError(f"需要已下载的权重目录 {weights}")
                link = root / "weights"
                if not link.exists():
                    link.symlink_to(weights, target_is_directory=True)
                if link.resolve() != weights.resolve():
                    raise ValueError("演示目录权重路径不一致")
                subprocess.run(["bash", "tools/5090/csv.sh", "--input", str(source),
                                "--offline-models", "--local-only"], check=True)
            elif not (root / "state/sync.json").exists():
                raise ValueError("当前清单还未建库，请去掉 --report-only")
            if subprocess.run([PYTHON, "-c", "import faiss, leidenalg, umap"], stderr=subprocess.DEVNULL).returncode:
                subprocess.run(["uv", "pip", "install", "--python", PYTHON, "-e", ".[cluster]"], check=True)
            batch = Path(tempfile.mkdtemp(dir=root, prefix="report-"))
            report = batch / "analysis"
            cmd = [CLI, "cluster", "--input", str(root / "library"), "--album-id", args.album_id,
                   "--start-date", str(args.start_date), "--end-date", str(args.end_date),
                   "--views", args.views, "--resolution", args.resolution, "--review", "--output", str(report)]
            if args.cluster_config:
                cmd.extend(["--cluster-config", str(args.cluster_config)])
            if args.rules:
                cmd.extend(["--rules", str(args.rules)])
            subprocess.run(cmd, check=True)
            meta = json.loads((report / "manifest.json").read_text())
            if meta["assets"] != stats["total"] or meta["review"]["baseline"] != stats["baseline"]:
                raise ValueError("报告数量与清单不符，未发布")
            print("打开本地报告", report / "cluster_report.html")
            if not args.local_only:
                print("发布到独立 DMP 前缀", os.environ["XWSEM_OUTPUT_PREFIX"])
                subprocess.run([CLI, "cluster-publish", "--report", str(report)], check=True)
            if args.preview_pairs:
                subprocess.run([PYTHON, "-m", "tools.album_demo", "--prepare-previews", str(report),
                                "--preview-pairs", str(args.preview_pairs)], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, help="本地 finished.csv")
    parser.add_argument("--album-id", default="384")
    parser.add_argument("--start-date", type=date.fromisoformat, default=date(2026, 12, 9))
    parser.add_argument("--end-date", type=date.fromisoformat, default=date(2026, 12, 23))
    parser.add_argument("--views", default="extended")
    parser.add_argument("--resolution", choices=("all", "coarse", "medium", "fine"), default="all")
    parser.add_argument("--cluster-config", type=Path)
    parser.add_argument("--rules", type=Path)
    parser.add_argument("--preview-pairs", type=int, default=0, help="额外下载前 N 对原片，仅留本地")
    parser.add_argument("--dry-run", action="store_true", help="只预估清单，不需要模型、GPU 或 COS")
    parser.add_argument("--report-only", action="store_true", help="复用同一清单的演示库，仅重算 CPU 报告")
    parser.add_argument("--local-only", action="store_true", help="仅本机生成，不上传 DMP")
    parser.add_argument("--offline-models", action="store_true", help="兼容参数，始终使用本地模型")
    parser.add_argument("--cos-only", action="store_true", help="兼容参数，始终使用 COS SDK 回读")
    parser.add_argument("--prepare-previews", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.prepare_previews:
        previews(args.prepare_previews, args.preview_pairs)
    else:
        run(args)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except (ValueError, OSError, csv.Error, subprocess.CalledProcessError) as error:
        raise SystemExit(f"专辑演示中止 · {error}") from None
