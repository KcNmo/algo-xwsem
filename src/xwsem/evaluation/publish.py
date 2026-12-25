"""不可变批次归档与可重试的 COS 查询入口。报告发布不写特征库进度。"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from hashlib import sha256
from itertools import batched
import json
from pathlib import Path
import re
import tempfile

from .. import snapshot, storage
from ..embedding.builder import DIMS
from ..features.reader import lines
from ..layout import BEIJING
from ..records import digest, sha
from .education import reference
from .scoring import version

FILES = ("summary.csv", "details.jsonl", "business_summary.csv", "business_report.html")


def component(value):
    """常规数字 ID 原样使用，其他业务键编码为单个路径分量。"""
    value = str(value)
    return value if re.fullmatch("[A-Za-z0-9_-]{1,128}", value) else "~" + digest(value)


def asset_key(asset_id, scope_id=""):
    scope = f"scopes/{component(scope_id)}/" if scope_id != "" else ""
    return f"assets/{scope}{component(asset_id)}/latest.json"


def batch_key(batch_id):
    return f"by-batch/{component(batch_id)}/latest.json"


def checked_manifest(folder):
    meta = snapshot.read(folder / "manifest.json")
    if (meta.get("schema_version") != 2 or meta.get("comparison") != "same_scope_history"
            or meta["evaluation_version"] != version(meta["rules"]) or meta["dims"] != DIMS
            or meta["dtype"] != "float16" or set(meta["checksums"]) - {"pairs.jsonl"} != set(FILES)
            or any((folder / name).is_symlink() or sha(folder / name) != meta["checksums"][name] for name in FILES)):
        raise ValueError(f"报告校验失败，请检查 {folder}")
    return meta


def read_index(remote, name):
    key = f"{remote.prefix}/{name}"
    try:
        response = remote.client.get_object(Bucket=remote.bucket, Key=key)
        with response["Body"].get_raw_stream() as stream:
            return json.load(stream), response.get("ETag")
    except Exception as exc:
        if getattr(exc, "get_error_code", lambda: "")() == "NoSuchKey":
            return None, None
        raise OSError(f"无法读取 COS 报告索引 {key}") from None


def read_detail(remote, data, item):
    """对不可变明细按字节区间读取一行，避免下载整批文件。"""
    start, size = item["offset"], item["length"]
    if (type(start) is not int or type(size) is not int or start < 0 or size <= 0
            or not re.fullmatch(r"batches/dt=[0-9]{8}/[0-9a-f]{64}/manifest\.json", data["manifest"])):
        raise ValueError("素材明细索引无效")
    key = remote.prefix + "/" + data["manifest"].removesuffix("manifest.json") + "details.jsonl"
    try:
        response = remote.client.get_object(Bucket=remote.bucket, Key=key, Range=f"bytes={start}-{start+size-1}")
        with response["Body"].get_raw_stream() as stream:
            raw = stream.read(size + 1)
    except Exception:
        raise OSError(f"无法读取 COS 素材明细 {key}") from None
    if len(raw) != size or sha256(raw).hexdigest() != item["sha256"]:
        raise ValueError("素材明细长度或摘要校验失败")
    row = json.loads(raw)
    if (row["query"] != item["query"] or row["scope_id"] != str(item["query"].get("scope_id", ""))
            or row["evaluation_version"] != data["evaluation_version"]):
        raise ValueError("素材明细与索引不符")
    return row


def lookup(*, asset_id=None, scope_id="", batch_id=None, detail=False):
    if (asset_id is None and (scope_id or detail)) or (asset_id is not None and batch_id is not None):
        raise ValueError("授权域和完整明细仅支持按素材 ID 查询，不能与批次查询混用")
    remote = snapshot.Archive(storage.settings()["output"]["prefix"], "reports")
    name = (asset_key(asset_id, scope_id) if asset_id is not None else
            batch_key(batch_id) if batch_id is not None else "latest.json")
    data, _ = read_index(remote, name)
    if data is None:
        raise ValueError(f"未找到已发布的报告 {name}")
    if asset_id is not None:
        items = data.get("items")
        if not items or any(str(i["query"]["asset_id"]) != str(asset_id)
                            or str(i["query"].get("scope_id", "")) != str(scope_id) for i in items):
            raise ValueError("素材索引与指定素材 ID 或授权域不符")
        if detail:
            for item in items:
                item["detail"] = read_detail(remote, data, item)
    elif ((batch_id is not None and data["batch_id"] != batch_id)
          or (batch_id is None and data["report_type"] != "daily")):
        raise ValueError("报告索引与指定批次或日报类型不符")
    return data


def advance(remote, path, name, item):
    prior, etag = read_index(remote, name)
    if prior is not None:
        if prior == item:
            return 0
        if prior["report_id"] == item["report_id"]:
            raise ValueError(f"同一报告索引内容冲突 {name}")
        # 重试旧批次不得覆盖更新的日报或同一素材的手动复评。
        if int(prior["created_ns"]) >= int(item["created_ns"]):
            return 0
        if not etag:
            raise ValueError(f"报告索引缺少 ETag，拒绝覆盖 {name}")
    snapshot.save(path, item)
    storage.upload_checked(remote.client, remote.cfg, path, remote.prefix + "/" + name,
                           advance=prior is not None, etag=etag)
    return 1


def indexed_lines(details):
    offset = 0
    with details.open("rb") as stream:
        for number, raw in enumerate(stream, 1):
            yield json.loads(raw), dict(line=number, offset=offset, length=len(raw), sha256=sha256(raw).hexdigest())
            offset += len(raw)


def asset_items(details, counts):
    """同一 ID 在本批的多个版本一起发布。只暂存尚未凑齐的多版本条目。"""
    pending = {}
    for row, position in indexed_lines(details):
        q, mode = row["query"], row["primary_mode"]
        key = asset_key(q["asset_id"], row["scope_id"])
        summary = dict(**position, query=q, primary_mode=mode, risk=row["risk"], labels=row["labels"],
                       ranges={name: data["metrics"][mode] for name, data in row["scopes"].items()},
                       same_file=row["metrics"]["same_file"],
                       exact_matches=[m["history"] for m in row["matches"]["same_file"]],
                       top=[dict(history=m["history"], score=m["scores"][mode])
                            for m in row["matches"][mode]])
        # 旧归档补传保持原索引内容，避免同一 report_id 重试时产生冲突。
        if row.get("education_version"):
            fields, ref = row["query_fields"], reference(row)
            summary.update(general=fields.get("general"), education=fields.get("education"),
                           education_labels=row["education_labels"],
                           reference=dict(history=ref["history"], general=ref["fields"].get("general"),
                                          education=ref["fields"].get("education"),
                                          education_comparison=ref["education_comparison"]) if ref else None)
        pending.setdefault(key, []).append(summary)
        if len(pending[key]) == counts[key]:
            yield key, pending.pop(key)


def publish_report(folder, prefix=None):
    folder = Path(folder)
    meta = checked_manifest(folder)
    if meta.get("simulation"):
        raise ValueError("模拟报告不能发布到正式报告目录")
    details = folder / "details.jsonl"
    counts = Counter(asset_key(r["query"]["asset_id"], r["scope_id"]) for r in lines(details))
    if counts.total() != meta["queries"] or not counts:
        raise ValueError("评测明细行数与清单不符")
    # 标定用的全部素材对仅留本地，远端清单只声明实际归档的文件。
    meta["checksums"] = {name: meta["checksums"][name] for name in FILES}
    ctx = meta["context"]
    dt = ctx.get("dt") or datetime.fromtimestamp(int(meta["created_ns"]) / 1e9, BEIJING).strftime("%Y%m%d")
    if not re.fullmatch("[0-9]{8}", dt):
        raise ValueError("报告分区无效")
    report_id = digest(meta)
    batch = ctx.get("batch_id", report_id)
    base = f"batches/dt={dt}/{report_id}"
    release = f"releases/dt={dt}/{report_id}.json"
    remote = snapshot.Archive(prefix or storage.settings()["output"]["prefix"], "reports")
    link = dict(schema_version=1, report_id=report_id, batch_id=batch, dt=dt,
                created_ns=meta["created_ns"], report_type=ctx["type"], release=release,
                manifest=base + "/manifest.json", index_id=ctx.get("index_id"), release_id=ctx.get("release_id"),
                feature_version=meta["feature_version"], evaluation_version=meta["evaluation_version"])
    if meta.get("education_version"):
        link["education_version"] = meta["education_version"]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "index.json"
        for name in FILES:
            remote.upload(folder / name, base + "/" + name)
        snapshot.save(path, dict(meta, report_id=report_id, batch_id=batch))
        link["manifest_sha256"] = sha(path)
        remote.upload(path, link["manifest"])
        record = dict(link, batch_stats=meta["batch_stats"], checksums=meta["checksums"])
        if ctx["type"] == "daily":
            # 单写者。重试时沿用首次归档的前序引用，不能把自身设成前序。
            saved, _ = read_index(remote, release)
            if saved:
                record["previous_release"] = saved["previous_release"]
            else:
                head, _ = read_index(remote, "latest.json")
                record["previous_release"] = (head["release"] if head and
                    int(head["created_ns"]) < int(link["created_ns"]) else None)
        snapshot.save(path, record)
        remote.upload(path, release)
        def publish_asset(pair):
            key, entries = pair
            target = Path(tmp) / digest(key)
            try:
                return advance(remote, target, key, dict(link, items=entries))
            finally:
                target.unlink(missing_ok=True)

        # 限制同时驻留的查询结果和请求数，全部成功后再推进批次与日报指针。
        with ThreadPoolExecutor(max_workers=8) as pool:
            for chunk in batched(asset_items(details, counts), 64):
                remote.verified += sum(pool.map(publish_asset, chunk))
        remote.verified += advance(remote, path, batch_key(batch), record)
        if ctx["type"] == "daily":
            remote.verified += advance(remote, path, "latest.json", record)
    return dict(bucket=remote.bucket, prefix=remote.prefix, verified=remote.verified, **link)
