"""先按业务 ID 与真实文件两个粒度计数，最后截取可展示的历史样例。"""
import csv
from contextlib import nullcontext
from itertools import batched
from pathlib import Path
import tempfile
import time

import numpy as np

from ..features.version import feature_version
from ..records import encode, sha
from ..snapshot import save
from .business.report import cell, load_config, render
from .classification import advice, classify, compare_tags
from .education import VERSION as EDUCATION_VERSION, comparison_rows, enrich, model_summary, reference
from .scoring import GROUPS, METRICS, MODES, load_rules, score, version
from .similarity import Snapshot, blocks, queries, scope
from .statistics import Counts


def number(value):
    return float(value) if np.isfinite(value) else None


def identity(row):
    return {k: row[k] for k in ("scope_id", "kind", "album_id", "asset_id", "version",
                                 "content_id", "feature_id") if k in row}


class Results:
    def __init__(self, query, size, top_k, thresholds):
        self.q = query
        self.thresholds = thresholds
        self.top_k = top_k
        self.counts = Counts(size, thresholds)
        self.best = {name: [] for name in (*METRICS, "same_file")}

    def add(self, rows, facts, ids, files, mask, missing_time, raw, scores, coverage, proof, pairs):
        exact = np.asarray([r["content_id"] == self.q.meta["content_id"] for r in rows], dtype=bool)
        same_album = np.asarray([r["album_id"] == self.q.meta["album_id"] for r in rows], dtype=bool)
        self.counts.add(ids, files, mask, same_album, missing_time, exact, scores)
        if not mask.any():
            return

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
            limit = max(5, self.top_k) if name in MODES else (1 if name in GROUPS else self.top_k)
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

    def finish(self, rules):
        scopes = self.counts.finish()
        metrics = scopes["global"]["metrics"]
        for mode in MODES:
            top = [m[0] for m in self.best[mode][:5]]
            metrics[mode]["top5_mean"] = sum(top) / len(top) if top else None
        primary = "visual_context" if "script" in self.q.meta["missing"] else "overall"
        value = metrics[primary]["top_score"]
        if metrics["same_file"]["high_ids"]:
            risk = "同文件"
        elif value is None:
            risk = "证据不足"
        else:
            risk = ("高相似候选" if value >= self.thresholds[primary] else
                    "建议复核" if value >= self.thresholds["review"] else "已评范围内相似度较低")
        matches = {name: [x[-1] for x in items[:self.top_k]] for name, items in self.best.items()}
        item = dict(query=identity(self.q.meta), query_fields=self.q.fields,
                    cutoff_s=self.q.cutoff, primary_mode=primary,
                    scope_id=scope(self.q.meta), scopes=scopes, **scopes["global"],
                    risk=risk, matches=matches)
        enrich(item, rules)
        item["advice"] = advice(item["labels"]) if reference(item) else "检查可见历史与缺失特征，再判断相似程度。"
        return item


def summary(result):
    mode = result["primary_mode"]
    m = result["metrics"][mode]
    flat = dict(asset_id=cell(result["query"]["asset_id"]), album_id=cell(result["query"]["album_id"]),
                version=cell(result["query"]["version"]), mode=mode, risk=result["risk"],
                labels="、".join(result["labels"]), count_mode=m["count_mode"],
                top_score=round(m["top_score"], 2) if m["top_score"] is not None else None,
                missing_ids=m["missing_ids"], advice=result["advice"],
                eligible_ids=result["eligible_ids"], eligible_files=result["eligible_files"],
                unknown_time_rows=result["unknown_time_rows"])
    flat.update(scope_id=cell(result["scope_id"]), top5_mean=m["top5_mean"])
    for group, stats in result["scopes"].items():
        prefix = "" if group == "global" else group + "_"
        for key in ("eligible_ids", "eligible_files", "unknown_time_rows"):
            flat[prefix + key] = stats[key]
        for name, metric in stats["metrics"].items():
            for key in ("evaluated_ids", "evaluated_files", "high_ids", "high_files", "high_id_rate",
                        "high_file_rate", "coverage_rate", "top_score"):
                flat[f"{prefix}{name}_{key}"] = metric[key]
    ref = reference(result)
    history = ref["history"] if ref else {}
    for key in ("asset_id", "album_id", "version"):
        flat["reference_" + key] = cell(history[key]) if history else None
    fields = result["query_fields"]

    def text(value):
        return cell(value) if value is not None else None

    flat["education_labels"] = "、".join(result["education_labels"])
    flat["model_summary"] = text(model_summary(fields))
    flat["reference_model_summary"] = text(model_summary(ref["fields"])) if ref else None
    for row in comparison_rows(fields, ref):
        key = row["key"]
        flat[key] = text(row["current"])
        flat["reference_" + key] = text(row["old"])
        flat[key + "_status"] = row["status"]
    return flat


def write_row(item, details, csv_file, writer):
    details.write(encode(item) + "\n")
    flat = summary(item)
    if writer is None:
        writer = csv.DictWriter(csv_file, fieldnames=list(flat))
        writer.writeheader()
    writer.writerow(flat)
    return writer


def evaluate(history, query, output, *, rules_path=None, selected=(), cutoff=None, top_k=5,
             batch_size=16, block_size=1024, write_pairs=False, business_config=None, context=None):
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
    # 待评 ID 的全部版本从历史侧排除，同一批即使拆成多个计算块也不能互评。
    selected = set(selected)
    excluded = {(scope(r), r["asset_id"]) for _, rows in q.parts() for r in rows
                if not selected or r["asset_id"] in selected}
    meta = dict(evaluation_version=version(rules), education_version=EDUCATION_VERSION, history_snapshot=h.checksum,
                feature_version=feature_version(h.manifest),
                simulation=bool(h.manifest.get("simulation") or q.manifest.get("simulation")),
                query_snapshot=q.checksum, understanding_version=h.manifest["understanding_version"],
                embedding_version=h.manifest["embedding_version"], calibration_status=rules["calibration_status"])
    output.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        root = Path(temp)
        writer = None
        with ((root / "summary.csv").open("w", encoding="utf-8-sig", newline="") as csv_file,
              (root / "details.jsonl").open("w", encoding="utf-8") as details,
              ((root / "pairs.jsonl").open("w", encoding="utf-8") if write_pairs else nullcontext()) as pairs):
            for batch in batched(queries(q, selected, cutoff), batch_size):
                trackers = [Results(item, h.manifest["input_rows"], top_k, rules["thresholds"]) for item in batch]
                for rows, facts, ids, files, masks, raw in blocks(h, batch, block_size, excluded):
                    scores, coverage, proof = score(raw, rules)
                    for j, result in enumerate(trackers):
                        result.add(rows, facts, ids, files, *masks[j], {k: v[j] for k, v in raw.items()},
                                   {k: v[j] for k, v in scores.items()}, coverage[j], proof[j], pairs)
                for result in trackers:
                    writer = write_row({**meta, **result.finish(rules)}, details, csv_file, writer)
                    n += 1
        if not n:
            raise ValueError("没有可评的待评成片")
        h.check_unchanged()
        q.check_unchanged()
        meta.update(queries=n, top_k=top_k, rules=rules, schema_version=2,
                    comparison="same_scope_history", dtype="float16", dims=h.manifest["dims"],
                    created_ns=str(time.time_ns()), context=context or {"type": "batch"})
        meta["business"] = render(root / "details.jsonl", root, meta, business)
        meta["batch_stats"] = meta["business"]["batch_stats"]
        meta["checksums"] = {p.name: sha(p) for p in root.iterdir()}
        save(root / "manifest.json", meta)
        root.rename(output)
    return dict(queries=n, output=str(output), evaluation_version=meta["evaluation_version"])
