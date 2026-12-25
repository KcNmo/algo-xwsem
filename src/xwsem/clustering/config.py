"""扩展视角组合已有通道，不改变向量身份和历史评测的评分规则。"""
import json
import math
from pathlib import Path
import re

from ..embedding.builder import DIMS
from ..evaluation.scoring import GROUPS
from ..resources import ROOT
from . import VIEWS, RESOLUTIONS

DEFAULT = ROOT / "configs/clustering.json"
OPTIONS = {"neighbors", "min_score", "min_size", "high_score", "resolutions"}


def positive(value, lower=1):
    return type(value) is int and value >= lower


def threshold(value):
    return type(value) in (int, float) and 0 <= value <= 100


def configure(path, rules, requested, **overrides):
    cfg = json.loads(DEFAULT.read_text(encoding="utf-8"))
    if path:
        supplied = json.loads(Path(path).read_text(encoding="utf-8"))
        if (not isinstance(supplied, dict) or supplied.get("schema_version") != 1
                or supplied.keys() - cfg.keys()):
            raise ValueError("不支持的聚类配置版本或字段")
        for key in supplied.keys() - {"schema_version"}:
            if not isinstance(supplied[key], dict):
                raise ValueError("聚类配置分区须为对象")
            for name, value in supplied[key].items():
                if key == "views":
                    if not isinstance(value, dict):
                        raise ValueError("聚类视角须为对象")
                    cfg[key].setdefault(name, {}).update(value)
                else:
                    cfg[key][name] = value
    quality, review = cfg["quality"], cfg["review"]
    if (set(quality) != {"ann_sample", "stability", "score_delta"} or type(quality["stability"]) is not bool
            or not threshold(quality["score_delta"])
            or not positive(quality["ann_sample"], 0) or set(review) != {"max_records", "require"}
            or not positive(review["max_records"]) or not isinstance(review["require"], list)
            or not all(isinstance(k, str) for k in review["require"])
            or not {"overall"} <= set(review["require"]) <= {"overall", *GROUPS}
            or cfg["defaults"].keys() - OPTIONS):
        raise ValueError("聚类质量或复核参数无效")
    configs = {}
    for name in dict.fromkeys([*VIEWS, *cfg["views"]]):
        entry = cfg["views"].get(name, {})
        if (not re.fullmatch("[a-z][a-z0-9_]{0,39}", name) or name in {"all", "extended", "visual_context"}
                or entry.keys() - (OPTIONS | {"label", "channels", "min_coverage"})):
            raise ValueError(f"无效的聚类视角配置 {name}")
        spec = {**cfg["defaults"], **entry, **{k: v for k, v in overrides.items() if v is not None}}
        spec.setdefault("label", VIEWS.get(name))
        spec.setdefault("high_score", rules["thresholds"].get(name, rules["thresholds"]["overall"]))
        levels = spec["resolutions"] = {**RESOLUTIONS, **spec.get("resolutions", {})} if isinstance(
            spec.get("resolutions", {}), dict) else {}
        if (not isinstance(spec["label"], str) or not spec["label"].strip()
                or not positive(spec["neighbors"], 2) or not positive(spec["min_size"], 2)
                or not threshold(spec["min_score"]) or not threshold(spec["high_score"])
                or set(levels) != set(RESOLUTIONS)
                or not all(type(v) in (int, float) and math.isfinite(v) and v > 0 for v in levels.values())):
            raise ValueError(f"无效的近邻、分数或分辨率配置 {name}")
        if name in VIEWS:
            if {"channels", "min_coverage"} & entry.keys():
                raise ValueError("基础视角通道沿用评分配置，请另建自定义视角")
        else:
            weights = spec.get("channels")
            coverage = spec.setdefault("min_coverage", 1.)
            if (not isinstance(weights, dict) or not weights or weights.keys() - DIMS.keys()
                    or not all(type(w) in (int, float) and w > 0 for w in weights.values())
                    or not math.isclose(sum(weights.values()), 1)
                    or type(coverage) not in (float, int) or not 0 < coverage <= 1):
                raise ValueError(f"视角 {name} 的通道、权重或覆盖率无效")
        configs[name] = spec
    # 保留旧版 all 的七视角；扩展视角需要显式选择。
    names = (list(VIEWS) if requested == "all" else list(configs) if requested == "extended"
             else list(dict.fromkeys(v.strip() for v in requested.split(","))))
    if set(names) - configs.keys():
        raise ValueError("无效的聚类视角")
    return {k: configs[k] for k in names}, quality, review
