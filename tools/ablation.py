"""用人工标注过的 pairs.jsonl 比较当前规则、候选阈值和逐项消融。仅用于试点。"""
import argparse
import json
from pathlib import Path

import numpy as np

from xwsem.evaluation.scoring import DEFAULT_RULES, MODES, load_rules, score, version
from xwsem.records import DIMS, encode


def metrics(values, labels, threshold):
    usable = np.isfinite(values)
    y = labels[usable]
    predicted = values[usable] >= threshold
    tp = int(np.sum(predicted & y))
    fp = int(np.sum(predicted & ~y))
    fn = int(np.sum(~predicted & y))
    return dict(threshold=threshold, evaluated=len(y), positives=int(y.sum()), tp=tp, fp=fp, fn=fn,
                precision=tp / (tp + fp) if tp + fp else None,
                recall=tp / (tp + fn) if tp + fn else None)


def analyze(path, rules, thresholds):
    data = []
    with path.open(encoding="utf-8") as src:
        for line in src:
            item = json.loads(line)
            label = item.get("duplicate")
            if label is None:
                continue
            if type(label) is not int or label not in (0, 1):
                raise ValueError("duplicate 需要人工标注为整数 0 或 1")
            data.append((item["cosine"], label))
    if not data:
        raise ValueError("没有可用的人工标注")
    raw = {k: np.array([x[k] for x, _ in data], dtype=float) for k in DIMS}
    truth = np.array([y for _, y in data], dtype=bool)
    baseline, _, _ = score(raw, rules)
    results = {}
    for mode in MODES:
        threshold = rules["thresholds"][mode]
        results[mode] = dict(baseline=metrics(baseline[mode], truth, threshold),
                             sweep=[metrics(baseline[mode], truth, t) for t in thresholds],
                             ablation={})
    for key in DIMS:
        if key in ("script", "video"):
            continue  # 去掉关键通路会改变评分模式
        ablated, _, _ = score({**raw, key: np.full(len(data), np.nan)}, rules)
        for mode in MODES:
            # 只比较原来有该项、前后均可评分的同一批配对，另报覆盖损失。
            present = np.isfinite(raw[key]) & np.isfinite(baseline[mode])
            both = present & np.isfinite(ablated[mode])
            t = rules["thresholds"][mode]
            results[mode]["ablation"][key] = dict(
                lost=int(np.sum(present & ~both)),
                before=metrics(baseline[mode][both], truth[both], t),
                after=metrics(ablated[mode][both], truth[both], t))
    return dict(labeled_pairs=len(data), evaluation_version=version(rules), modes=results)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("pairs", type=Path)
    cli.add_argument("--rules", type=Path, default=DEFAULT_RULES)
    cli.add_argument("--thresholds", nargs="+", type=float, default=[75, 80, 85, 90, 95])
    args = cli.parse_args()
    if not all(0 <= t <= 100 for t in args.thresholds):
        cli.error("阈值范围为 0 到 100")
    print(encode(analyze(args.pairs, load_rules(args.rules), args.thresholds)))
