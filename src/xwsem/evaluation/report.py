"""先按业务 ID 与真实文件两个粒度计数，最后截取可展示的历史样例。"""
import csv
from contextlib import nullcontext
from itertools import batched
from pathlib import Path
import tempfile

import numpy as np

from ..features.version import feature_version
from ..records import encode, sha
from ..snapshot import save
from .business.report import load_config, render
from .classification import advice, classify, compare_tags
from .scoring import GROUPS, METRICS, MODES, load_rules, score, version
from .similarity import Snapshot, blocks, queries

BITS = {name: 1 << i for i, name in enumerate(("eligible", "same_file", *METRICS))}


def number(value):
    return float(value) if np.isfinite(value) else None


def identity(row):
    return {k: row[k] for k in ("scope_id", "kind", "album_id", "asset_id", "version",
                                 "content_id", "feature_id") if k in row}


def count(flags, name):
    return int(np.count_nonzero(flags & BITS[name]))


class Results:
    def __init__(self, query, size, top_k, thresholds):
        self.q = query
        self.thresholds = thresholds
        self.top_k = top_k
        self.valid_ids, self.valid_files, self.hit_ids, self.hit_files = np.zeros((4, size), dtype=np.uint16)
        self.unknown = 0
        self.best = {name: [] for name in (*METRICS, "same_file")}
        self.max_index = 0

    def add(self, rows, facts, ids, files, mask, missing_time, raw, scores, coverage, proof, pairs):
        self.unknown += missing_time
        if not mask.any():
            return
        self.max_index = max(self.max_index, int(max(ids.max(), files.max())) + 1)
        exact = np.asarray([r["content_id"] == self.q.meta["content_id"] for r in rows])
        valid = np.full(len(rows), BITS["eligible"] | BITS["same_file"], dtype=np.uint16)
        hit = exact.astype(np.uint16) * BITS["same_file"]
        for name, values in scores.items():
            valid[np.isfinite(values)] |= BITS[name]
            hit[values >= self.thresholds[name]] |= BITS[name]
        for keys, good, high in ((ids, self.valid_ids, self.hit_ids), (files, self.valid_files, self.hit_files)):
            np.bitwise_or.at(good, keys[mask], valid[mask])
            np.bitwise_or.at(high, keys[mask], hit[mask])

        def detail(i, include_fields=False):
            values = {k: v[i] for k, v in scores.items()}
            history_fields = facts[rows[i]["pos"]]
            tags = compare_tags(self.q.fields, history_fields)
            labels = classify(values, proof[i], exact[i], tags, self.thresholds)
            return dict(history=identity(rows[i]), same_file=bool(exact[i]), labels=labels,
                        coverage=float(coverage[i]), tags=tags,
                        scores={k: number(v) for k, v in values.items()},
                        **({"fields": history_fields} if include_fields else {}),
                        cosine={k: number(v[i]) for k, v in raw.items()})

        if pairs:
            for i in np.flatnonzero(mask):
                pairs.write(encode(dict(query=identity(self.q.meta), **detail(i))) + "\n")
        # 同一指标只保留每个历史 ID 的最佳版本。Top K 与达标计数相互独立。
        details = {}
        for name in self.best:
            values = scores[name] if name in scores else np.where(exact, 100.0, np.nan)
            limit = self.top_k if name not in GROUPS else 1
            prior = self.best[name]
            idx = np.flatnonzero(mask & np.isfinite(values))
            if len(prior) == limit:
                idx = idx[values[idx] >= prior[-1][0]]
            if not len(idx):
                continue
            candidates = list(prior)
            for i in idx:
                r = rows[i]
                candidates.append((float(values[i]), r["asset_id"], r["version"], int(i)))
            chosen = []
            seen = set()
            for value, aid, rev, obj in sorted(candidates, key=lambda x: (-x[0], x[1], x[2])):
                if aid in seen:
                    continue
                seen.add(aid)
                if isinstance(obj, int):
                    if obj not in details:
                        details[obj] = detail(obj, include_fields=True)
                    obj = details[obj]
                chosen.append((value, aid, rev, obj))
                if len(chosen) >= limit:
                    break
            self.best[name] = chosen

    def finish(self):
        valid_ids, valid_files, hit_ids, hit_files = (
            a[:self.max_index] for a in (self.valid_ids, self.valid_files, self.hit_ids, self.hit_files))
        eligible = count(valid_ids, "eligible")
        metrics = {}
        for key, matches in self.best.items():
            comparable = count(valid_ids, key)
            metrics[key] = dict(evaluated_ids=comparable, evaluated_files=count(valid_files, key),
                                missing_ids=eligible - comparable, high_ids=count(hit_ids, key),
                                high_files=count(hit_files, key),
                                threshold=self.thresholds.get(key),
                                top_score=matches[0][0] if matches else None,
                                count_mode="partial" if comparable < eligible or self.unknown else "exhaustive")
        primary = "visual_context" if "script" in self.q.meta["missing"] else "overall"
        value = metrics[primary]["top_score"]
        if metrics["same_file"]["high_ids"]:
            risk = "同文件"
            nearest = self.best["same_file"][0][-1]
        elif value is None:
            risk, nearest = "证据不足", None
        else:
            risk = ("高相似候选" if value >= self.thresholds[primary] else
                    "建议复核" if value >= self.thresholds["review"] else "已评范围内相似度较低")
            nearest = self.best[primary][0][-1]
        labels = nearest["labels"] if nearest else []
        return dict(query=identity(self.q.meta), query_fields=self.q.fields,
                    cutoff_s=self.q.cutoff, primary_mode=primary,
                    scope_id=self.q.meta.get("scope_id"), eligible_ids=eligible,
                    eligible_files=count(valid_files, "eligible"), unknown_time_rows=self.unknown,
                    risk=risk, labels=labels, metrics=metrics,
                    advice=advice(labels) if nearest else "检查可见历史与缺失特征，再判断相似程度。",
                    matches={name: [x[-1] for x in items] for name, items in self.best.items()})


def summary(result):
    mode = result["primary_mode"]
    m = result["metrics"][mode]
    flat = dict(asset_id=result["query"]["asset_id"], album_id=result["query"]["album_id"],
                version=result["query"]["version"], mode=mode, risk=result["risk"],
                labels="、".join(result["labels"]), count_mode=m["count_mode"],
                top_score=round(m["top_score"], 2) if m["top_score"] is not None else None,
                missing_ids=m["missing_ids"], advice=result["advice"],
                eligible_ids=result["eligible_ids"], eligible_files=result["eligible_files"],
                unknown_time_rows=result["unknown_time_rows"])
    for name, metric in result["metrics"].items():
        for key in ("evaluated_ids", "high_ids", "high_files"):
            flat[f"{name}_{key}"] = metric[key]
    return flat


def evaluate(history, query, output, *, rules_path=None, selected=(), cutoff=None, top_k=5,
             batch_size=16, block_size=1024, write_pairs=False, business_config=None):
    if min(top_k, batch_size, block_size) < 1 or (cutoff is not None and cutoff <= 0):
        raise ValueError("批大小、Top K 和指定的截止秒数必须为正")
    output = Path(output)
    if output.exists():
        raise FileExistsError("请为每次报告选择新目录")
    rules = load_rules(rules_path) if rules_path else load_rules()
    business = load_config(business_config)
    h, q = Snapshot.load(history), Snapshot.load(query)
    for key in ("understanding_version", "embedding_version"):
        if h.manifest[key] != q.manifest[key]:
            raise ValueError(f"查询与历史快照 {key} 不同")
    if feature_version(h.manifest) != feature_version(q.manifest):
        raise ValueError("base feature_version 不一致")
    if h.checksum == q.checksum and not selected:
        raise ValueError("同快照评测请指定 --query-id，避免误触全库两两互评")
    meta = dict(evaluation_version=version(rules), history_snapshot=h.checksum,
                feature_version=feature_version(h.manifest),
                simulation=bool(h.manifest.get("simulation") or q.manifest.get("simulation")),
                query_snapshot=q.checksum, understanding_version=h.manifest["understanding_version"],
                embedding_version=h.manifest["embedding_version"], calibration_status=rules["calibration_status"])
    output.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        root = Path(temp)
        with ((root / "summary.csv").open("w", encoding="utf-8-sig", newline="") as csv_file,
              (root / "details.jsonl").open("w", encoding="utf-8") as details,
              ((root / "pairs.jsonl").open("w", encoding="utf-8") if write_pairs else nullcontext()) as pairs):
            for batch in batched(queries(q, set(selected), cutoff), batch_size):
                trackers = [Results(item, h.manifest["input_rows"], top_k, rules["thresholds"]) for item in batch]
                for rows, facts, ids, files, masks, raw in blocks(h, batch, block_size):
                    scores, coverage, proof = score(raw, rules)
                    for j, result in enumerate(trackers):
                        result.add(rows, facts, ids, files, *masks[j], {k: v[j] for k, v in raw.items()},
                                   {k: v[j] for k, v in scores.items()}, coverage[j], proof[j], pairs)
                for result in trackers:
                    item = result.finish()
                    details.write(encode({**meta, **item}) + "\n")
                    flat = summary(item)
                    if not n:
                        writer = csv.DictWriter(csv_file, fieldnames=list(flat))
                        writer.writeheader()
                    writer.writerow(flat)
                    n += 1
        if not n:
            raise ValueError("没有可评的待评成片")
        h.check_unchanged()
        q.check_unchanged()
        meta.update(queries=n, top_k=top_k, rules=rules)
        meta["business"] = render(root / "details.jsonl", root, meta, business)
        meta["checksums"] = {p.name: sha(p) for p in root.iterdir()}
        save(root / "manifest.json", meta)
        root.rename(output)
    return dict(queries=n, output=str(output), evaluation_version=meta["evaluation_version"])
