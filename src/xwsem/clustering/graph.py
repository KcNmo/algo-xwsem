"""视角内近邻、社区和二维投影。始终在高维相似图上分组。"""
import warnings

import numpy as np

from ..evaluation.scoring import average, score
from . import RESOLUTIONS


def channels(view, rules):
    groups = rules["groups"]
    if view != "overall":
        return groups[view] if view in groups else rules["cluster_views"][view]["channels"]
    return {key: rules["weights"][name] * w for name, weights in groups.items() for key, w in weights.items()}


def comparable(data, view, rules):
    present = {key: np.isfinite(x[:, 0]) for key, x in data.items()}
    if view != "overall":
        keys = channels(view, rules)
        required = rules.get("cluster_views", {}).get(view, {}).get("min_coverage", 0)
        count = sum(present[key] for key in keys)
        return (count > 0) & (count / len(keys) >= required)
    limits = rules["min_coverage"]
    return present["video"] & (sum(present.values()) / len(data) >= np.where(
        present["script"], limits["overall"], limits["visual_context"]))


def similarity(raw, view, rules):
    if view == "overall":
        scores, _, _ = score(raw, rules)
        return np.fmax(scores["overall"], scores["visual_context"])
    calibrated = {}
    weights = channels(view, rules)
    for key in weights:
        values = raw[key]
        x, y = zip(*rules["calibration"][key])
        calibrated[key] = np.interp(values, x, y) * 100
    result = average(calibrated, weights)
    coverage = rules.get("cluster_views", {}).get(view, {}).get("min_coverage", 0)
    if coverage:
        shared = sum(np.isfinite(v) for v in calibrated.values()) / len(weights)
        result[shared < coverage] = np.nan
    return result


def pair_scores(data, left, right, view, rules):
    """等长的一维下标，按对取分，限制临时矩阵大小。"""
    out = np.empty(len(left))
    for a in range(0, len(left), 4096):
        s = slice(a, a + 4096)
        raw = {k: np.einsum("ij,ij->i", data[k][left[s]], data[k][right[s]]).clip(-1, 1)
               for k in channels(view, rules)}
        out[s] = similarity(raw, view, rules)
    return out


def exact(data, ids, view, rules, queries=None):
    # 固定上限以内按行分块，存储一批对全部同模式候选的分数。
    query_ids = ids if queries is None else queries
    for a in range(0, len(query_ids), 96):
        q = query_ids[a:a + 96]
        raw = {k: (data[k][q] @ data[k][ids].T).clip(-1, 1) for k in channels(view, rules)}
        yield q, np.broadcast_to(ids, (len(q), len(ids))), similarity(raw, view, rules)


def approximate(data, ids, view, rules, k):
    """加权拼接只用于 HNSW 粗召回。按通道还原精确分数后取 K。"""
    import faiss

    weights = channels(view, rules)

    def features(q):
        x = np.concatenate([np.nan_to_num(data[key][q]) * np.float32(w ** .5)
                            for key, w in weights.items()], axis=1)
        faiss.normalize_L2(x)
        return x

    index = faiss.IndexHNSWFlat(sum(data[k].shape[1] for k in weights), 24, faiss.METRIC_INNER_PRODUCT)
    size = min(len(ids), k * 4 + 1)
    index.hnsw.efConstruction = 100
    index.hnsw.efSearch = max(100, size)
    # 单线程建图避免插入顺序竞争；查询恢复调用方线程设置。
    threads = faiss.omp_get_max_threads()
    try:
        faiss.omp_set_num_threads(1)
        for a in range(0, len(ids), 2048):
            index.add(features(ids[a:a + 2048]))
    finally:
        faiss.omp_set_num_threads(threads)
    for a in range(0, len(ids), 256):
        q = ids[a:a + 256]
        _, nearest = index.search(features(q), size)
        candidates = ids[nearest]
        values = pair_scores(data, np.repeat(q, size), candidates.ravel(), view, rules).reshape(nearest.shape)
        values[nearest < 0] = np.nan
        yield q, candidates, values


def neighbors(data, view, rules, k, limit):
    valid = comparable(data, view, rules)
    n = len(valid)
    width = min(k, n - 1)
    ids = np.full((n, width), -1, np.int32)
    scores = np.full((n, width), -np.inf, np.float32)
    # 综合模式下，有口播与无口播独立建图。
    speech = np.isfinite(data["script"][:, 0])
    masks = [valid & speech, valid & ~speech] if view == "overall" else [valid]
    methods = []
    for mask in masks:
        pool = np.flatnonzero(mask)
        if len(pool) < 2:
            continue
        use_ann = len(pool) > limit
        methods.append("hnsw" if use_ann else "exact")
        batches = approximate(data, pool, view, rules, k) if use_ann else exact(data, pool, view, rules)
        for q, candidates, values in batches:
            values[(candidates == q[:, None]) | ~np.isfinite(values)] = -np.inf
            count = min(width, len(pool) - 1)
            order = np.argsort(-values, axis=1, kind="stable")[:, :count]
            chosen = np.take_along_axis(values, order, axis=1)
            ids[q, :count] = np.where(np.isfinite(chosen), np.take_along_axis(candidates, order, axis=1), -1)
            scores[q, :count] = chosen
    return valid, ids, scores, sorted(set(methods))


def graph(ids, scores, threshold):
    import igraph
    from scipy.sparse import csr_matrix, triu

    i, j = np.nonzero((ids >= 0) & (scores >= threshold) & (scores > 0))
    n = len(ids)
    edges = csr_matrix((scores[i, j] / 100., (i, ids[i, j])), shape=(n, n))
    upper = triu(edges.maximum(edges.T), k=1, format="coo")
    return igraph.Graph(n=n, edges=np.column_stack((upper.row, upper.col)),
                        edge_attrs={"weight": upper.data})


def communities(g, valid, resolution, min_size, seed, levels=RESOLUTIONS):
    import leidenalg

    # -1 缺特征，0 离群，正整数为按文件数降序的簇编号。
    labels = np.where(valid, 0, -1)
    if g.ecount():
        result = leidenalg.find_partition(g, leidenalg.RBConfigurationVertexPartition,
                                          weights="weight", seed=seed, resolution_parameter=levels[resolution])
        groups = sorted((c for c in result if len(c) >= min_size), key=lambda c: (-len(c), min(c)))
        for i, members in enumerate(groups, 1):
            labels[members] = i
    return labels


def project(valid, ids, scores, seed):
    """保留门槛前的弱邻居用于可视化。无可比邻居的点单独在图外列示。"""
    coords = np.full((len(valid), 2), np.nan)
    keep = np.flatnonzero(valid & (ids >= 0).any(axis=1))
    n = len(keep)
    if n < 5:
        if n:
            theta = 2 * np.pi * np.arange(n) / n
            coords[keep] = np.column_stack((np.cos(theta), np.sin(theta)))
        return coords, "schematic"
    from umap import UMAP

    local = np.full(len(valid) + 1, -1, np.int32)
    local[keep] = np.arange(n)
    k = min(ids.shape[1] + 1, n - 1)
    indices = np.column_stack((np.arange(n, dtype=np.int32), local[ids[keep, :k-1]]))
    distance = np.zeros((n, k), dtype=np.float32)
    distance[:, 1:] = np.where(indices[:, 1:] < 0, 1., 1 - scores[keep, :k-1] / 100.)
    # 只拟合当前批次，不需要可查询的近邻索引或后续 transform。
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="precomputed_knn.*")
        model = UMAP(n_neighbors=k, random_state=seed, n_jobs=1, init="random", min_dist=.65, spread=1.25,
                     n_epochs=150, force_approximation_algorithm=True, precomputed_knn=(indices, distance, None))
        coords[keep] = model.fit_transform(np.zeros((n, 1), dtype=np.float32))
    if not np.isfinite(coords[keep]).all():
        raise ValueError("UMAP 产生无效坐标")
    return coords, "umap"
