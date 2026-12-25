"""单写者，先写数据再提交 manifest。未通过对账的快照禁止发布。"""
import json
import tempfile
from collections import Counter
from pathlib import Path
from shutil import copyfileobj

import numpy as np

from .features.identity import business_key, clean, valid_sha
from .features.spec import check, dimensions, validate_output
from .features.version import base_schema, ids, specialty_id, versions
from .media import object_key
from .records import DIMS, digest, encode, saved_input, script_text, sha, transcript_input
from .storage import cos_client, settings, upload_checked
from .understanding.validator import SCHEMAS

JSON_FILES = ["metadata.jsonl", "facts.jsonl", "failures.jsonl"]


def files(dims):
    return JSON_FILES + [f"{k}.npy" for k in dims]


FILES = files(DIMS)


def save(path, obj):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as temp:
        temp.write(encode(obj) + "\n")
    Path(temp.name).replace(path)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_part(folder, version, results, dims=DIMS):
    folder.mkdir(exist_ok=True)
    (folder / "manifest.json").unlink(missing_ok=True)
    metadata, facts, failures, vectors, positions = [], [], [], [], {}
    for row, result in results:
        meta = clean(row)
        if "error" in result:
            failures.append(dict(meta, **result))
            continue
        key = result["feature_id"]
        if key not in positions:
            positions[key] = len(vectors)
            facts.append(dict(result["facts"], feature_id=key, pos=len(vectors)))
            vectors.append(result["vectors"])
        missing = [f for f in dims if f not in result["vectors"]]
        metadata.append(dict(meta, feature_id=key, pos=positions[key], missing=missing,
                             content_id=result["facts"]["content_id"]))
    for name, records in zip(JSON_FILES, (metadata, facts, failures), strict=True):
        with (folder / name).open("w", encoding="utf-8") as dst:
            for r in records:
                dst.write(encode(r) + "\n")
    for field, dim in dims.items():
        matrix = np.zeros((len(vectors), dim), dtype=np.float16)
        for i, values in enumerate(vectors):
            if field in values:
                matrix[i] = values[field]
        np.save(folder / (field + ".npy"), matrix, allow_pickle=False)
    manifest = dict(version=version, part_id=folder.name,
                    rows=len(metadata), failed=len(failures), vectors=len(vectors),
                    partial=sum(bool(r["missing"]) for r in metadata),
                    checksums={name: sha(folder / name) for name in files(dims)})
    save(folder / "manifest.json", manifest)
    return manifest


def check_features(batch, seen, meta, facts):
    task = batch["feature_spec"].get("task", {"engine": "base", "schema_version": base_schema(batch)})
    for item in facts:
        if task["engine"] != "embedding":
            validate_output(task, item["fields"])
        if task["engine"] == "base" and task["schema_version"] == 2:
            if "asr_segments" not in item:
                raise ValueError("缺少口播分句字段")
            segments = item["asr_segments"]
            if segments is not None:
                parsed = transcript_input(dict(kind="finished", asr_status=1, asr_result=segments), item["duration_s"])
                if (item["asr_origin"] != "xwmis" or not isinstance(parsed, list)
                        or parsed != segments or script_text(parsed) != item["script"]):
                    raise ValueError("口播分句与正文或时长不符")
    for row in meta:
        key = business_key(row)
        cid = row["content_id"]
        if key in seen or row.get("revoked") or row.get("deleted") or not valid_sha(cid):
            raise ValueError("快照包含重复、不可用或未验证的业务版本")
        seen.add(key)
        item = facts[row["pos"]]
        if batch["feature_group"] == "base":
            inputs = saved_input(item, timed=task["schema_version"] >= 2)
            uid, fid = ids(batch, row, cid, inputs)
            if uid != item["understanding_id"]:
                raise ValueError("理解输入摘要不匹配")
        else:
            if not valid_sha(item["dependency_id"]):
                raise ValueError("上游输入摘要无效")
            fid = specialty_id(batch, row, cid, item["dependency_id"])
        if row["feature_id"] != fid:
            raise ValueError("特征与业务域或输入不匹配")


def check_part(folder, version, part_id=None, dims=DIMS, *, batch=None, seen=None, published=False):
    m = read(folder / "manifest.json")
    expected_files = set(files(dims))
    if published:
        expected_files.remove("failures.jsonl")
    if (m["version"] != version or m.get("part_id") != (part_id or folder.name)
            or set(m["checksums"]) != expected_files
            or any(sha(folder / k) != m["checksums"][k] for k in expected_files)):
        raise ValueError(f"{folder.name} 文件校验失败")
    def read_rows(name):
        with (folder / name).open(encoding="utf-8") as src:
            return [json.loads(line) for line in src]

    meta = read_rows("metadata.jsonl")
    facts = read_rows("facts.jsonl")
    failed = [] if published else read_rows("failures.jsonl")
    if (len(meta), len(facts), len(failed)) != (m["rows"], m["vectors"], m["failed"]):
        raise ValueError("行数不符")
    masks = {}
    for row in meta:
        i = row["pos"]
        if (not 0 <= i < len(facts) or facts[i]["pos"] != i
                or facts[i]["feature_id"] != row["feature_id"]
                or facts[i]["content_id"] != row["content_id"]
                or not set(row["missing"]).issubset(dims)
                or "video" in row["missing"] or masks.setdefault(i, row["missing"]) != row["missing"]):
            raise ValueError("向量行号或缺项不符")
    if len(masks) != len(facts) or m["partial"] != sum(bool(r["missing"]) for r in meta):
        raise ValueError("别名映射不完整")
    if batch and batch.get("format_version") == 2:
        check_features(batch, seen, meta, facts)
    for field, dim in dims.items():
        x = np.load(folder / (field + ".npy"), allow_pickle=False)
        norms = np.linalg.norm(x.astype(np.float32), axis=1)
        expected = [int(field not in masks[i]) for i in range(len(facts))]
        if (x.shape != (len(facts), dim) or x.dtype != np.float16
                or not np.allclose(norms, expected, atol=0.001)):
            raise ValueError(f"{folder.name}/{field} 维度或范数错误")
    return m


def check_layout(batch):
    group = batch.get("feature_group", "base")
    spec = batch["feature_spec"]
    if batch.get("format_version", 1) == 1:
        if group != "base" or "feature_version" in batch:
            raise ValueError("旧快照仅支持基础组")
    elif batch["format_version"] == 2:
        schema = batch["schema_version"]
        if batch["feature_version"] != digest([group, schema, spec]):
            raise ValueError("特征版本不匹配")
        if group != "base":
            task = spec["task"]
            check(task)
            if (task["feature_group"] != group or task["schema_version"] != schema
                    or batch["dims"] != dimensions(task)):
                raise ValueError("专项结构与声明不符")
        else:
            understanding = spec.get("understanding")
            if schema not in SCHEMAS or (isinstance(understanding, dict)
                    and understanding.get("schema_version", 1) != schema):
                raise ValueError("基础结构版本不兼容")
    else:
        raise ValueError("未知快照格式")
    if group == "base" and (batch.get("dims") != DIMS or
                            any(batch.get(k) != v for k, v in versions(spec).items())):
        raise ValueError("快照特征格式不兼容，请按新版配置重新生成")


def verify(root, batch=None):
    batch = read(root / "manifest.json") if batch is None else batch
    check_layout(batch)
    if digest({k: v for k, v in batch.items() if k not in {"parts", "version"}}) != batch["version"]:
        raise ValueError("快照版本不匹配")
    total = Counter()
    seen = set()
    for i, item in enumerate(batch["parts"]):
        part = root / f"part-{i:06d}"
        if sha(part / "manifest.json") != item:
            raise ValueError("分片清单被修改")
        m = check_part(part, batch["version"], dims=batch["dims"], batch=batch, seen=seen)
        expected = min(batch["part_rows"], batch["input_rows"] - i * batch["part_rows"])
        if expected <= 0 or m["rows"] + m["failed"] != expected:
            raise ValueError("分片业务行数与计划不符")
        total.update({k: m[k] for k in ("rows", "vectors", "partial", "failed")})
    if not total or total["rows"] + total["failed"] != batch["input_rows"] or total["failed"]:
        raise ValueError("任务未完成，请检查各分片 failures.jsonl 并重跑")
    return dict(total)


class Archive:
    """私有暂存区与发布区使用不同前缀，分片只在完整成功后备份。"""
    def __init__(self, prefix, version, dims=DIMS):
        self.dims = dims
        self.files = files(dims)
        self.cfg = settings()
        self.client = cos_client(output=True, cfg=self.cfg)
        self.bucket = self.cfg["output"]["bucket"]
        self.readback = self.cfg["output"]["readback"]
        self.verified = 0
        self.prefix = object_key(prefix) + "/" + version

    def upload(self, path, key):
        upload_checked(self.client, self.cfg, path, self.prefix + "/" + key)
        self.verified += 1

    def backup(self, folder):
        for name in self.files + ["manifest.json"]:
            self.upload(folder / name, folder.name + "/" + name)

    def restore(self, folder, version):
        from qcloud_cos.cos_exception import CosServiceError
        def download(path):
            key = self.prefix + "/" + folder.name + "/" + path.name
            body = self.client.get_object(Bucket=self.bucket, Key=key)["Body"]
            with body.get_raw_stream() as src, path.open("wb") as dst:
                copyfileobj(src, dst, 1 << 20)

        with tempfile.TemporaryDirectory(dir=folder.parent) as temp:
            staging = Path(temp)
            try:
                download(staging / "manifest.json")
            except CosServiceError as exc:
                if exc.get_error_code() == "NoSuchKey":
                    return None
                raise
            for name in self.files:
                download(staging / name)
            m = check_part(staging, version, folder.name, self.dims)
            if m["failed"]:
                raise ValueError("暂存分片不完整")
            folder.mkdir(exist_ok=True)
            for name in self.files + ["manifest.json"]:
                (staging / name).replace(folder / name)
            return m


def publish(root, prefix):
    verify(root)
    m = read(root / "manifest.json")
    remote = Archive(prefix, sha(root / "manifest.json"), m["dims"])
    for i in range(len(m["parts"])):
        remote.backup(root / f"part-{i:06d}")
    remote.upload(root / "manifest.json", "manifest.json")
    return dict(bucket=remote.bucket, prefix=remote.prefix, verified=remote.verified, readback=remote.readback)
