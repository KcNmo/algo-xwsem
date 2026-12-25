"""版本只依赖实际使用的模型、声明和算法。调度、评测规则和其他组不参与。"""
from pathlib import Path

from ..embedding.builder import CONFIG
from ..models import PROMPT
from ..records import digest, sha
from ..understanding.validator import RETRY_PROMPT, SCHEMA
from .identity import domain
from .spec import configure, dimensions

# 首次抽离时沿用旧版文件摘要作算法修订号。以后只在算法语义变化时更新对应常量。
PREPROCESSING = "628424f672e26894e16792f6e42a2dc7a1de88f58ec9157b1611076aa78dd9c2"
TEXT_BUILDER = "e5dbe51b820aa4d9b3aa8558014c568cf591f2c6c70a296f3b9f15c91f88dc8d"


def feature_spec(cfg):
    if "task" not in cfg:
        cfg = configure(cfg)
    weights = {}
    for role, devices in cfg["gpus"].items():
        if not devices:
            continue
        folder = Path(cfg["models"][role]).resolve(strict=True)
        files = sorted(p for p in folder.iterdir() if p.suffix in {".safetensors", ".json", ".jinja", ".txt"})
        if not any(p.suffix == ".safetensors" for p in files):
            raise ValueError(f"{role} 缺少模型权重")
        weights[role] = digest({p.name: sha(p) for p in files})
    task = cfg["task"]
    shared = dict(fps=cfg["fps"], sample_limit=max(cfg["frame_limit"].values()),
                  long_edge=cfg["long_edge"], input_limit=cfg["input_limit"], preprocessing=PREPROCESSING)
    if task["engine"] != "base":
        spec = dict(task=task, models=weights, frame_limit=cfg["frame_limit"], **shared)
        if "vl" in weights:
            spec["generation_limit"] = cfg["generation_limit"]
        if "emb" in weights:
            spec.update(instruction=CONFIG["instruction"], pooling="pool-last-mrl-v1")
        return spec
    understanding = dict(
        revision=task["understanding_revision"], model=weights["vl"], asr=weights.get("asr"), prompt=PROMPT,
        schema=SCHEMA, schema_version=task["schema_version"], retry_prompt=RETRY_PROMPT,
        context_revision="duration-asr-segments-v1",
        frame_limit=cfg["frame_limit"]["vl"], reuse_asr=cfg["reuse_asr"],
        generation_limit=cfg["generation_limit"], **shared)
    embedding = dict(revision=task["embedding_revision"], model=weights["emb"], config=CONFIG,
                     builder=TEXT_BUILDER, frame_limit=cfg["frame_limit"]["emb"])
    return dict(understanding=understanding, embedding=embedding)


def versions(spec):
    return dict(understanding_version=digest(spec.get("understanding", spec)),
                embedding_version=digest(spec.get("embedding", spec)))


def descriptor(task, spec):
    group = task["feature_group"]
    schema = task["schema_version"]
    info = dict(feature_group=group, schema_version=schema, dims=dimensions(task), feature_spec=spec,
                feature_version=digest([group, schema, spec]))
    if group == "base":
        info.update(versions(spec))
    elif spec.get("task") != task:
        raise ValueError("特征任务声明与推理规格不一致")
    return info


def base_schema(manifest):
    # 旧快照没有外层结构版本。仅使用随快照保存的版本，不能套用本机当前配置。
    spec = manifest["feature_spec"].get("understanding")
    return manifest.get("schema_version", spec.get("schema_version", 1) if isinstance(spec, dict) else 1)


def feature_version(manifest):
    return manifest.get("feature_version") or digest(["base", base_schema(manifest), manifest["feature_spec"]])


def ids(desc, row, cid, inputs):
    """base 保留一期已有两层缓存键。专项只绑定实际传给模型的上游值。"""
    if desc["feature_group"] == "base":
        uid = digest([desc["understanding_version"], *domain(row), cid, inputs])
        return uid, digest([desc["embedding_version"], uid])
    dep = digest(inputs)
    return dep, specialty_id(desc, row, cid, dep)


def specialty_id(desc, row, cid, dependency_id):
    return digest([desc["feature_version"], *domain(row), cid, dependency_id])
