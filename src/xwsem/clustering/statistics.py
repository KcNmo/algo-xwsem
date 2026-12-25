"""以文件为统计单位，业务别名单独计数。均值只使用实际可比分数。"""
from collections import Counter, defaultdict
from datetime import date, timedelta

import numpy as np

from ..evaluation.scoring import GROUPS, score
from .graph import exact, pair_scores, similarity

SAMPLE = 128
HEATMAP = 20


def number(x):
    return round(float(x), 2) if np.isfinite(x) else None


def top(files, members, field):
    counts = Counter()
    for i in members:
        values = files[i][field]
        if isinstance(values, str):
            values = [values]
        counts.update(dict.fromkeys(values or [], 1))
    return [k for k, _ in counts.most_common(5)]


def breakdown(files, labels, size):
    """只为排行前列生成矩阵，按文件和列去重，不受浏览器点数上限影响。"""
    albums = [Counter() for _ in range(size)]
    days = [Counter() for _ in range(size)]
    for f, label in zip(files, labels.tolist(), strict=True):
        if 1 <= label <= size:
            albums[label - 1].update(sorted({a["album"] for a in f["aliases"]}))
            days[label - 1].update(sorted({a["date"] for a in f["aliases"] if a["date"]}))
    columns = [k for k, _ in sum(albums, Counter()).most_common(50)]
    timeline = []
    known = {day for counter in days for day in counter}
    if known:
        end = date.fromisoformat(max(known))
        span = min(90, (end - date.fromisoformat(min(known))).days + 1)
        timeline = [(end - timedelta(days=i)).isoformat() for i in reversed(range(span))]
    return dict(albums=columns, album_counts=[[row[k] for k in columns] for row in albums],
                dates=timeline, date_counts=[[row[k] for k in timeline] for row in days])


def describe(files, data, rules, view, label, members, rng, affinities):
    n = len(members)
    sample = np.array(members) if n <= SAMPLE else np.sort(rng.choice(members, SAMPLE, replace=False))
    left, right = np.triu_indices(len(sample), 1)
    raw = {}
    for k, vectors in data.items():
        x = vectors[sample]
        raw[k] = (x @ x.T)[left, right].clip(-1, 1)
    values, _, _ = score(raw, rules)
    sim = similarity(raw, view, rules)
    spec = rules.get("cluster_views", {}).get(view, {})
    threshold = spec.get("high_score", rules["thresholds"].get(view, rules["thresholds"]["overall"]))
    ok = np.isfinite(sim)
    ends = np.concatenate((left[ok], right[ok]))
    count = np.bincount(ends, minlength=len(sample))
    total = np.bincount(ends, np.tile(sim[ok], 2), minlength=len(sample))
    # 中心必须是真实样片。优先选择同样本内大多数文件有可比分数的候选。
    mean = total / np.maximum(count, 1)
    mean[count < max(1, count.max() / 2)] = -1
    center = int(sample[np.argmax(mean)])
    affinity = pair_scores(data, np.array(members), np.full(n, center), view, rules)
    affinities[members] = affinity
    order = np.argsort(-affinity, kind="stable")
    ranked = [members[j] for j in order if np.isfinite(affinity[j]) and members[j] != center]
    keywords = top(files, members, "keywords")
    subjects = top(files, members, "subjects")
    settings = top(files, members, "setting")
    points = top(files, members, "knowledge_points")
    if view in ("visual", "presentation") and settings:
        name = " · ".join((settings[:1] + keywords[:1]))
    else:
        name = " · ".join(keywords[:2] or points[:2]) or files[center]["idea"] or f"素材簇 {label}"
    albums = {a["album"] for i in members for a in files[i]["aliases"]}
    return dict(id=label, name=name, files=n, assets=sum(len(files[i]["aliases"]) for i in members),
                albums=len(albums), share=n / len(files), keywords=keywords, subjects=subjects,
                points=points, center=center, representatives=[center] + ranked[:4], edge=ranked[-1] if ranked else None,
                mode=("visual_context" if "script" in files[center]["missing"] else "overall")
                if view == "overall" else view,
                sampled=n > SAMPLE, pairs=int(ok.sum()), mean=number(sim[ok].mean()) if ok.any() else None,
                p10=number(np.percentile(sim[ok], 10)) if ok.any() else None,
                high_score=threshold, high_pairs=int((sim[ok] >= threshold).sum()),
                high_rate=float((sim[ok] >= threshold).mean()) if ok.any() else None,
                dimensions={g: number(np.nanmean(values[g])) if np.isfinite(values[g]).any() else None for g in GROUPS})


def summarize(files, data, rules, view, labels, seed):
    groups = defaultdict(list)
    for i, label in enumerate(labels.tolist()):
        if label > 0:
            groups[label].append(i)
    rng = np.random.default_rng(seed)
    affinity = np.full(len(files), np.nan)
    rows = [describe(files, data, rules, view, i, groups[i], rng, affinity) for i in sorted(groups)]
    n = len(files)
    counts = [r["files"] for r in rows]
    assigned = sum(counts)
    valid = int((labels >= 0).sum())
    stats = dict(files=n, clusters=len(rows), eligible=valid, coverage=valid / n, missing=n - valid,
                 outliers=valid - assigned, outlier_rate=(valid - assigned) / valid if valid else None,
                 top1=sum(counts[:1]) / n, top5=sum(counts[:5]) / n,
                 effective=assigned**2 / sum(x*x for x in counts) if assigned else None,
                 cross_album=sum(r["albums"] > 1 for r in rows) / len(rows) if rows else None)
    centers = np.array([r["center"] for r in rows[:HEATMAP]], dtype=int)
    size = len(centers)
    values = pair_scores(data, np.repeat(centers, size), np.tile(centers, size), view, rules).reshape(size, size)
    matrix = [[number(x) if rows[i]["mode"] == rows[j]["mode"] else None for j, x in enumerate(line)]
              for i, line in enumerate(values)]
    return rows, stats, matrix, affinity


def stability(labels, other):
    """同图更换随机种子后的分区一致性。离群点分别视为单例。"""
    from sklearn.metrics import adjusted_rand_score
    mask = (labels > 0) | (other > 0)
    if mask.sum() < 2:
        return None
    def partition(values):
        return np.where(values > 0, values, -1 - np.arange(len(values)))[mask]
    return float(adjusted_rand_score(partition(labels), partition(other)))


def recall(data, valid, view, rules, ids, limit, sample, seed):
    """只在 HNSW 子池内取样，与同池全量精确排序比较。"""
    speech = np.isfinite(data["script"][:, 0])
    pools = [valid & speech, valid & ~speech] if view == "overall" else [valid]
    rng = np.random.default_rng(seed)
    count = hits = total = 0
    for mask in pools:
        pool = np.flatnonzero(mask)
        if len(pool) <= max(limit, 1) or not sample:
            continue
        probes = rng.choice(pool, min(sample, len(pool)), replace=False)
        for i in probes:
            _, _, values = next(exact(data, pool, view, rules, [i]))
            values[0, pool == i] = np.nan
            order = np.argsort(-values[0], kind="stable")[:ids.shape[1]]
            gold = set(pool[order[np.isfinite(values[0, order])]])
            count += 1
            total += len(gold)
            hits += len(gold.intersection(ids[i]))
    return dict(queries=count, neighbors=total, recall_at_k=hits / total if total else None)
