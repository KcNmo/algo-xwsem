"""同一素材对先逐路标定，再计算六项分数。NaN 仅用于内存中的不可比分数。"""
import json
from pathlib import Path

import numpy as np

from ..embedding.builder import DIMS
from ..records import digest
from ..resources import ROOT

GROUPS = ("visual", "script", "creative", "marketing", "narrative", "presentation")
MODES = ("overall", "visual_context")
METRICS = (*MODES, *GROUPS)
DEFAULT_RULES = ROOT / "configs/similarity.json"


def load_rules(path=DEFAULT_RULES):
    rules = json.loads(Path(path).read_text(encoding="utf-8"))
    groups, weights = rules["groups"], rules["weights"]
    if (set(groups) != set(GROUPS) or set(weights) != set(GROUPS)
            or sorted(k for group in groups.values() for k in group) != sorted(DIMS)
            or groups["visual"] != {"video": 1} or groups["script"] != {"script": 1}):
        raise ValueError("分项与向量不匹配")
    for mapping in [weights, *groups.values()]:
        if not mapping or min(mapping.values()) <= 0 or not np.isclose(sum(mapping.values()), 1):
            raise ValueError("分项权重必须为正且和为 1")
    if set(rules["calibration"]) != set(DIMS):
        raise ValueError("向量标定配置不完整")
    for knots in rules["calibration"].values():
        pts = np.asarray(knots, dtype=float)
        if (pts.ndim != 2 or pts.shape[1] != 2 or len(pts) < 2 or not np.isfinite(pts).all()
                or np.any(np.diff(pts[:, 0]) <= 0) or np.any(np.abs(pts[:, 0]) > 1)
                or np.any(np.diff(pts[:, 1]) < 0) or not 0 <= pts[0, 1] <= pts[-1, 1] <= 1):
            raise ValueError("标定必须是余弦到 [0,1] 的单调映射")
    t = rules["thresholds"]
    if (not all(0 <= t[k] <= 100 for k in (*METRICS, "low", "review", "proof"))
            or t["review"] > min(t[k] for k in MODES)
            or not all(0 < rules["min_coverage"][k] <= 1 for k in MODES)):
        raise ValueError("阈值或覆盖率无效")
    return rules


def version(rules):
    return digest({"revision": "similarity-v2-history-scope", "rules": rules})


def average(values, weights):
    base = values[next(iter(weights))]
    numerator = np.zeros_like(base, dtype=np.float64)
    denominator = np.zeros_like(numerator)
    for name, weight in weights.items():
        present = np.isfinite(values[name])
        numerator += np.where(present, values[name], 0.0) * weight
        denominator += present * weight
    return np.divide(numerator, denominator, out=np.full_like(numerator, np.nan),
                     where=denominator > 0)


def score(raw, rules):
    calibrated = {}
    for name, points in rules["calibration"].items():
        x, y = zip(*points)
        calibrated[name] = np.interp(raw[name], x, y) * 100
    scores = {name: average(calibrated, weights) for name, weights in rules["groups"].items()}
    combined = average(scores, rules["weights"])
    coverage = sum(np.isfinite(v).astype(np.int16) for v in calibrated.values()) / len(DIMS)
    visual, speech = np.isfinite(scores["visual"]), np.isfinite(scores["script"])
    for mode, mask in (("overall", speech), ("visual_context", ~speech)):
        enough = coverage >= rules["min_coverage"][mode]
        scores[mode] = np.where(mask & visual & enough, combined, np.nan)
    return scores, coverage, calibrated["proof"]
