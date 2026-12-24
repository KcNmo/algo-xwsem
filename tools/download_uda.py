"""用 COS SDK 下载一个已完成的 UDA 成片全量分区，合并为本地 JSONL。"""
import argparse
from datetime import datetime
import gzip
import json
import os
from pathlib import Path
import re
import tempfile

from xwsem import storage
from xwsem.layout import data_root
from xwsem.media import object_key
from xwsem.records import validate_row


def source_config():
    """优先复用项目配置。只有下载任务的新机器可仅注入 COS 凭证。"""
    try:
        return storage.settings()
    except FileNotFoundError:
        if os.getenv("XWSEM_STORAGE_CONFIG"):
            raise
        return {"cos": {
            "bucket": os.getenv("XWSEM_COS_BUCKET") or "zyb-toufang-1253445850",
            "region": os.getenv("XWSEM_COS_REGION") or "ap-beijing",
            "timeout_s": 30,
        }}


def inventory(client, bucket, prefix, *, csv_files=False):
    """分页记录分片和成功标记，供下载前后核对同日重跑。"""
    files = {}
    marker = ""
    while True:
        page = client.list_objects(Bucket=bucket, Prefix=prefix, Marker=marker, MaxKeys=1000)
        entries = page.get("Contents") or []
        for entry in entries:
            key = entry["Key"]
            name = key.removeprefix(prefix)
            if not key.startswith(prefix) or "/" in name:
                continue
            valid = name.lower().endswith(".csv") if csv_files else name.endswith(".json.gz")
            if name.startswith("part-") or (csv_files and valid):
                if not valid or int(entry["Size"]) <= 0:
                    raise storage.VerificationError("分片格式或大小异常")
            elif name != "_SUCCESS":
                continue
            files[key] = (int(entry["Size"]), entry["ETag"], entry["LastModified"])
        if str(page["IsTruncated"]).lower() == "false":
            break
        next_marker = page.get("NextMarker") or (entries[-1]["Key"] if entries else "")
        if next_marker <= marker:
            raise storage.VerificationError("COS 分页未推进")
        marker = next_marker
    if prefix + "_SUCCESS" not in files or len(files) < 2:
        raise storage.VerificationError("分区缺少 _SUCCESS 或数据分片")
    return files


def download(client, bucket, dt, output=None):
    if not re.fullmatch(r"[0-9]{8}", dt):
        raise ValueError("业务日期格式应为 yyyyMMdd")
    datetime.strptime(dt, "%Y%m%d")
    prefix = f"xwsem/exports/dt={dt}/"
    target = output or data_root() / "exports" / f"dt={dt}" / "finished.jsonl"
    if target.exists():
        raise FileExistsError(f"{target} 已存在，请使用 --output 指定新文件")
    files = inventory(client, bucket, prefix)
    target.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".incomplete") as tmp:
        for key, (size, etag, _) in sorted(files.items()):
            if key == prefix + "_SUCCESS":
                continue
            body = client.get_object(Bucket=bucket, Key=key, IfMatch=etag)["Body"]
            with body.get_raw_stream() as stream, gzip.GzipFile(fileobj=stream, mode="rb") as src:
                for line in src:
                    row = json.loads(line.decode("utf-8"))
                    count += 1
                    if (not isinstance(row, dict) or row.get("kind") != "finished"
                            or row.get("file_type") != "video" or not isinstance(row.get("file_pid"), str)):
                        raise storage.VerificationError(f"第 {count} 行并非有效成片")
                    validate_row(row, count)
                    object_key(row["file_pid"])
                    tmp.write(line if line.endswith(b"\n") else line + b"\n")
                if stream.tell() != size:
                    raise storage.VerificationError("下载字节数与 COS 清单不一致")
        if not count or inventory(client, bucket, prefix) != files:
            raise storage.VerificationError("分区为空或下载期间发生变化，请核实 UDA 任务后重试")
        tmp.flush()
        os.link(tmp.name, target)  # 同目录原子创建，避免覆盖并发任务的结果。
    return target, count


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dt", required=True, help="北京时间业务日期 yyyyMMdd")
    parser.add_argument("--output", type=Path, help="新的本地 JSONL 路径")
    args = parser.parse_args()
    try:
        cfg = source_config()
        if not storage.credentials(cfg):
            raise storage.VerificationError("请配置原片桶的 COS SDK 读取凭证")
        client = storage.cos_client(cfg=cfg)
        path, count = download(client, cfg["cos"]["bucket"], args.dt, args.output)
    except (storage.VerificationError, FileExistsError, FileNotFoundError, ImportError) as exc:
        raise SystemExit(f"下载失败，{exc}") from None
    except Exception as exc:
        # SDK 异常正文可能包含签名信息，解析异常可能包含 ASR 原文。
        raise SystemExit(f"下载失败，请检查日期、存储配置和分片完整性（{type(exc).__name__}）") from None
    print(f"成片 {count} 条，已保存到 {path}")


if __name__ == "__main__":
    main()
