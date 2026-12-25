"""只加载声明式任务，模型实现仍由本项目提供。"""
import json
from pathlib import Path
import re

from jsonschema import Draft202012Validator

from ..embedding.builder import DIMS, build
from ..resources import ROOT
from ..layout import data_root
from ..understanding.validator import VERSION, validate

NAME = re.compile(r"[a-z][a-z0-9_]{0,62}")
ENGINES = {"base": ("vl", "emb", "asr"), "vl": ("vl",),
           "embedding": ("emb",), "vl_embedding": ("vl", "emb")}


def load(feature="base"):
    path = Path(feature)
    if NAME.fullmatch(str(feature)):
        path = ROOT / "configs/features" / (str(feature) + ".json")
    task = json.loads(path.read_text(encoding="utf-8"))
    return task


def check(task):
    group = task["feature_group"]
    engine = task["engine"]
    if (not NAME.fullmatch(group) or engine not in ENGINES or type(task["schema_version"]) is not int
            or task["schema_version"] < 1 or (group == "base") != (engine == "base")):
        raise ValueError("特征组、引擎或结构版本无效")
    keys = {"feature_group", "engine", "schema_version"}
    if group == "base":
        keys.update(("understanding_revision", "embedding_revision"))
        if task["schema_version"] != VERSION:
            raise ValueError("基础结构版本不兼容")
    else:
        keys.update(("revision", "inputs"))
        paths = task["inputs"]
        if (not isinstance(paths, list) or any(not re.fullmatch(
                r"script|fields(?:\.[a-z][a-z0-9_]*){2}", p) for p in paths)
                or len(paths) != len(set(paths))):
            raise ValueError("上游字段声明无效")
        if engine == "embedding" and paths:
            raise ValueError("整片向量任务不消费上游字段")
        if "vl" in ENGINES[engine]:
            keys.update(("prompt", "schema", "retry_prompt"))
            schema = task["schema"]
            Draft202012Validator.check_schema(schema)
            if schema.get("type") != "object":
                raise ValueError("专项输出必须是 JSON 对象")
        if "emb" in ENGINES[engine]:
            keys.add("dimensions")
            dims = task["dimensions"]
            if (not isinstance(dims, dict) or "video" not in dims
                    or any(k in {"file", "facts", "feature_id", "allow_pickle"} or not NAME.fullmatch(k)
                           or type(d) is not int or not 1 <= d <= 2048
                           for k, d in dims.items())):
                raise ValueError("专项向量声明无效")
            texts = set(dims) - {"video"}
            if texts and ("vl" not in ENGINES[engine] or not texts <= set(task["schema"].get("properties", {}))):
                raise ValueError("文本向量需对应专项输出的同名字段")
    if set(task) != keys or any(not isinstance(task[k], str) or not task[k].strip()
                                for k in keys if k.endswith(("revision", "prompt"))):
        raise ValueError("特征任务配置字段不完整或有未知项")


def dimensions(task):
    return DIMS if task["engine"] == "base" else task.get("dimensions", {})


def configure(cfg, feature="base"):
    task = load(feature) if not isinstance(feature, dict) else feature
    check(task)
    roles = ENGINES[task["engine"]]
    devices = {role: cfg["gpus"].get(role, []) for role in roles}
    cards = sum(devices.values(), [])
    frames = {role: cfg["frame_limit"][role] for role in roles if role != "asr"}
    if (any(not devices[k] for k in frames) or len(cards) != len(set(cards))
            or any(type(i) is not int or i < 0 for i in cards)):
        raise ValueError("每张卡只能绑定一个角色，请检查任务所需 GPU")
    if (min(cfg["workers"], cfg["part_rows"], cfg["fps"], cfg["max_file_bytes"],
            cfg["max_duration_s"], cfg["input_limit"]) <= 0
            or ("vl" in roles and cfg["generation_limit"] <= 0)
            or min(frames.values()) < 2 or cfg["long_edge"] < 32):
        raise ValueError("无效的任务参数")
    models = {k: str(data_root() / v) if Path(v).parts[:1] == ("weights",) else v
              for k, v in cfg["models"].items()}
    return dict(cfg, task=task, gpus=devices, frame_limit=frames, dims=dimensions(task), models=models)


def validate_output(task, fields):
    if task["engine"] == "base":
        return validate(fields, task.get("schema_version", VERSION))
    if not Draft202012Validator(task["schema"]).is_valid(fields):
        raise ValueError("invalid_feature_output")
    return fields


def embedding_input(task, facts):
    if task["engine"] == "base":
        return build(facts["fields"], facts["script"])
    texts = {}
    for key in dimensions(task):
        if key == "video":
            continue
        value = facts["fields"].get(key)
        if value is not None and not isinstance(value, str):
            raise ValueError("invalid_text_embedding")
        if value and value.strip():
            texts[key] = value
    return texts
