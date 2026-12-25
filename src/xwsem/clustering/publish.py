"""私有、按内容寻址的聚类报告。清单最后上传，绝不修改正式库及日报指针。"""
from pathlib import Path

from .. import snapshot, storage
from ..records import sha

CORE = {"cluster_report.html", "cluster_summary.csv", "cluster_members.csv", "coordinates.jsonl", "clusters.jsonl"}
REVIEW = {"history_daily.csv", "near_duplicates.csv", "review_pairs.csv"}


def publish(report):
    folder = Path(report)
    manifest = folder / "manifest.json"
    if manifest.is_symlink():
        raise ValueError("聚类清单不能是符号链接")
    report_id = sha(manifest)
    meta = snapshot.read(manifest)
    expected = CORE | (REVIEW if "review" in meta else set())
    if (meta.get("schema_version") != 1 or set(meta.get("checksums", {})) != expected
            or not meta.get("snapshot_id") or not meta.get("feature_version")):
        raise ValueError("聚类清单版本或文件列表无效")
    files = {**meta["checksums"], "manifest.json": report_id}
    for name, checksum in files.items():
        path = folder / name
        if path.is_symlink() or sha(path) != checksum:
            raise ValueError(f"聚类报告校验失败 {name}")
    cfg = storage.settings()
    remote = snapshot.Archive(cfg["output"]["prefix"], "clusters/" + report_id)
    for name, checksum in files.items():
        if sha(folder / name) != checksum:
            raise ValueError("发布期间报告发生变化")
        remote.upload(folder / name, name)
    return dict(report_id=report_id, bucket=remote.bucket, prefix=remote.prefix,
                verified=remote.verified, readback=remote.readback)
