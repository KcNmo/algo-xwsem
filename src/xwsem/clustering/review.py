"""可选的小范围精确复核。按原始业务记录计算，独立于主题图和 HTML 抽样。"""
from collections import Counter, defaultdict
import csv
from datetime import date, timedelta
from pathlib import Path
import re
import unicodedata

import numpy as np

from ..evaluation.business.report import cell
from ..evaluation.classification import classify, compare_tags
from ..evaluation.education import attributes, explain, model_summary
from ..evaluation.scoring import GROUPS, score
from .selection import load_vectors
from .statistics import number


def describe(record):
    _, _, _, row, facts, alias = record
    fields = facts["fields"]
    return dict(**alias, content_id=row["content_id"], feature_id=row["feature_id"],
                script=facts.get("script"), summary=model_summary(fields), idea=fields["creative"].get("creative_idea"),
                hook=fields["narrative"].get("hook_content"), pain=fields["marketing"].get("pain"),
                offer=fields["conversion"].get("offer"), **attributes(fields))


def best(values, mask):
    candidates = np.flatnonzero(mask & np.isfinite(values))
    if len(candidates):
        return int(candidates[np.argmax(values[candidates])])


def transcript(text):
    """对照组只用于检查文本相同或开头相同的案例，不参与打分。"""
    return re.sub(r'[\W_]+', '', unicodedata.normalize("NFKC", text or "").casefold())


def evidence(records, i, j, raw, values, coverage, proof, rules):
    a, b = records[i], records[j]
    exact = a[3]["content_id"] == b[3]["content_id"]
    left, right = a[4]["fields"], b[4]["fields"]
    tags = compare_tags(left, right)
    scores = {k: v[j] for k, v in values.items()}
    labels = classify(scores, proof[j], exact, tags, rules["thresholds"])
    match = dict(same_file=exact, labels=labels, fields=right,
                 scores={k: float(v) if np.isfinite(v) else None for k, v in scores.items()},
                 cosine={k: float(v[j]) if np.isfinite(v[j]) else None for k, v in raw.items()})
    explain(left, match, rules)
    return dict(query=i, reference=j, same_file=exact, labels=labels, coverage=float(coverage[j]),
                changes=[k for k, v in tags.items() if v["status"] == "different"],
                scores={k: number(v) for k, v in scores.items()})


def compare(records, vectors, rules, config):
    """逐行扫描此前的所有成片。只有达到全部门槛的文件才可直接加入已有代表组。"""
    thresholds = rules["thresholds"]
    assets = np.array([r[5]["id"] for r in records])
    content = np.array([r[3]["content_id"] for r in records])
    dates = np.array([r[5]["date"] for r in records])
    starts = np.array([r[3].get("available_from") or 0 for r in records])
    daily = defaultdict(Counter)
    texts = [transcript(r[4].get("script")) for r in records]
    full, openings = defaultdict(list), defaultdict(list)
    anchors = np.zeros(len(records), bool)
    first, heads, pairs = {}, [], []
    for i, (_, _, _, row, facts, alias) in enumerate(records):
        day = alias["date"]
        counts = daily[day]
        counts["total"] += 1
        cid = row["content_id"]
        # 按时间排序，平局按业务键。只计算下三角，不保留全量矩阵。
        raw = {k: (v[:i] @ v[i]).clip(-1, 1) for k, v in vectors.items()}
        values, coverage, proof = score(raw, rules)
        valid = assets[:i] != assets[i]
        if starts[i]:
            valid &= (starts[:i] > 0) & (starts[:i] < starts[i])
        same = content[:i] == cid
        mode = "visual_context" if "script" in row["missing"] else "overall"
        primary = values[mode]
        strong = valid & anchors[:i]
        for k in config["require"]:
            strong &= values[k] >= thresholds[k]
        chosen = {}

        def add(j, reason):
            if j is not None:
                chosen.setdefault(j, []).append(reason)

        if cid in first:
            origin = first[cid]
            head = heads[origin]
            add(origin, "alias")
        else:
            first[cid] = i
            head = best(primary, strong)
            if head is None:
                head = i
                anchors[i] = True
            else:
                add(head, "direct")
        heads.append(head)

        # 按日切分不使用当日其他片，也不借用全期聚类代表来算命中。
        history = valid & (dates[:i] < day)
        label = None
        exact = np.flatnonzero(history & same)
        ref = int(exact[0]) if len(exact) else best(primary, history)
        if day == dates[0]:
            counts["baseline"] += 1
        elif ref is None:
            counts["unknown"] += 1
        else:
            counts["evaluated"] += 1
            if same[ref]:
                counts["exact"] += 1
                label = "exact"
            elif primary[ref] >= thresholds[mode]:
                counts["high"] += 1
                label = "high"
            elif primary[ref] >= thresholds["review"]:
                label = "partial"
            else:
                label = "low"
            add(ref, "history")
        text = texts[i]
        if len(text) >= 30:
            for key, index, value in (("asr_same", full, text), ("asr_opening", openings, text[:18])):
                candidates = [j for j in index[value] if history[j]]
                if candidates:
                    j = max(candidates, key=lambda j: primary[j] if np.isfinite(primary[j]) else -1.)
                    counts[key] += 1
                    if same[j] or primary[j] >= thresholds[mode]:
                        counts[key + "_high"] += 1
                    add(j, key)
                    break
            full[text].append(i)
            openings[text[:18]].append(i)
        for k in ("script", "creative", "visual"):
            hit = best(values[k], valid & ~same & (values[k] >= thresholds[k]))
            add(hit, k)
        for j, reasons in chosen.items():
            item = evidence(records, i, j, raw, values, coverage, proof, rules)
            pairs.append(dict(item, reasons=reasons, mode=mode, history=label if "history" in reasons else None))
    return daily, heads, pairs


def totals(counts):
    result = {key: counts[key] for key in ("total", "baseline", "evaluated", "unknown", "exact", "high",
                                            "asr_same", "asr_same_high", "asr_opening", "asr_opening_high")}
    result["hits"] = counts["exact"] + counts["high"]
    result["rate"] = result["hits"] / counts["evaluated"] if counts["evaluated"] else None
    return result


def write_table(path, fields, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as dst:
        writer = csv.writer(dst)
        writer.writerow(fields)
        for row in rows:
            writer.writerow([cell(v) if isinstance(v, str) else v for v in row])


def review(root, records, rules, config):
    records.sort(key=lambda r: r[:2])
    locations = defaultdict(list)
    for i, r in enumerate(records):
        locations[r[2]].append((i, r[3]["pos"]))
    scratch = Path(root).parent / "review-vectors"
    scratch.mkdir()
    vectors = load_vectors(locations, len(records), scratch)
    daily, heads, pairs = compare(records, vectors, rules, config)
    assets = list(map(describe, records))
    counts = Counter(heads)
    groups = {h: i + 1 for i, h in enumerate(h for h in counts if counts[h] > 1)}
    for i, asset in enumerate(assets):
        asset.update(group=groups.get(heads[i]), head=heads[i])
    start, end = map(date.fromisoformat, (min(daily), max(daily)))
    calendar = []
    for offset in range((end - start).days + 1):
        day = (start + timedelta(days=offset)).isoformat()
        calendar.append(dict(date=day, **totals(daily[day])))
    summary = dict(**totals(sum(daily.values(), Counter())), groups=len(groups),
                   grouped=sum(counts[h] for h in groups), candidates=len(pairs))
    write_table(root / "history_daily.csv", ["date", *totals(Counter())],
                (row.values() for row in calendar))
    write_table(root / "near_duplicates.csv",
                ["group_id", "album_id", "asset_id", "version", "content_id", "representative_album_id",
                 "representative_id", "representative_version", "date"],
                ((a["group"], a["album"], a["id"], a["version"], a["content_id"],
                  assets[a["head"]]["album"], assets[a["head"]]["id"], assets[a["head"]]["version"], a["date"])
                 for a in assets if a["group"]))
    write_table(root / "review_pairs.csv",
                ["album_id", "asset_id", "version", "reference_album_id", "reference_id", "reference_version",
                 "date", "reference_date", "reasons", "history", "coverage", "overall", "visual_context",
                 *GROUPS, "labels", "content_id", "reference_content_id", "review"],
                ((a["album"], a["id"], a["version"], b["album"], b["id"], b["version"], a["date"], b["date"],
                  ",".join(p["reasons"]), p["history"], p["coverage"],
                  *(p["scores"][k] for k in ("overall", "visual_context", *GROUPS)), "、".join(p["labels"]),
                  a["content_id"], b["content_id"], "")
                 for p in pairs for a, b in [(assets[p["query"]], assets[p["reference"]])]))
    return dict(summary=summary, assets=assets, pairs=pairs, days=calendar)
