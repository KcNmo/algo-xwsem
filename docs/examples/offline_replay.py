"""离线查重的可复算算例。模拟输入，不联网，不读取视频，不加载外部索引。
Python 3.12。先运行 build <新目录> [--qdrant]，再运行 query <同目录> [--qdrant]。
"""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3

import faiss
import numpy as np

D = 1024
FIELDS = "script hook_text story pain benefit proof persona setting video hook_video".split()
# 前十列是预设的余弦。后两项为模拟核验员确认的口播字符区间、两端画面毫秒区间。
# 每片长 120 秒。口播区间只记录查询侧，查询口播有 500 个有效字符。
SAMPLES = {
    11: ([100, 100, 100, 95, 95, 95, 20, 20, 20, 20], [[0, 500]], []),
    22: ([95, 60, 100, 95, 95, 95, 80, 80, 95, 20], [[50, 500]],
         [[12000, 120000, 12000, 120000]]),
    33: ([20, 20, 20, 40, 40, 40, 50, 50, 50, 50], [[0, 100]],
         [[4000, 20000, 32000, 48000]]),
}
# 查询基向量和同一坐标系中的模拟库向量。使用两个维度构造指定夹角。
def make_vector(percent):
    v = np.zeros(D, dtype=np.float32)
    x = percent / 100
    v[:2] = [x, (1 - x*x)**0.5]
    return v


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build(root, use_qdrant):
    root.mkdir(parents=True, exist_ok=False)
    with sqlite3.connect(root / "catalog.db") as db:
        db.execute("CREATE TABLE asset(id TEXT PRIMARY KEY, cid INTEGER, album TEXT, t INTEGER, deleted INTEGER)")
        db.executemany("INSERT INTO asset VALUES(?,?,?,?,?)", [
            ("A", 11, "edu", 10, 0), ("B", 22, "edu", 20, 0),
            ("B2", 22, "edu", 21, 0), ("C", 33, "edu", 30, 0),
            ("future", 44, "edu", 101, 0), ("foreign", 55, "other", 8, 0),
            ("Q", 66, "edu", 1, 0), ("removed", 77, "edu", 1, 1),
            ("same_second", 88, "edu", 100, 0)])
        # 固定范围和截止点的物理子集。真实库用分区或允许列表，不能先截断再过滤。
        rows = db.execute("""SELECT cid,id FROM asset WHERE album=? AND t<? AND id<>?
                         AND deleted=0 ORDER BY cid,id""", ("edu", 100, "Q")).fetchall()
    db.close()
    aliases = {}
    for cid, aid in rows:
        aliases.setdefault(cid, []).append(aid)
    assert aliases == {11: ["A"], 22: ["B", "B2"], 33: ["C"]}
    ids = np.array(list(aliases), dtype="int64")
    np.save(root / "ids.npy", ids)
    vectors = np.array([[make_vector(s) for s in SAMPLES[int(i)][0]] for i in ids],
                       dtype=np.float16)
    np.save(root / "vectors.npy", vectors)
    evidence = {str(i): dict(ids=aliases[int(i)], chars=SAMPLES[int(i)][1],
                             pairs_ms=SAMPLES[int(i)][2]) for i in ids}
    (root / "evidence.json").write_text(json.dumps(evidence), encoding="utf8")
    dense = vectors.astype("float32")
    dense /= np.linalg.norm(dense, axis=2, keepdims=True)
    for j, field in enumerate(FIELDS):
        index = faiss.IndexIDMap2(faiss.IndexFlatIP(D))
        index.add_with_ids(np.ascontiguousarray(dense[:, j]), ids)
        faiss.write_index(index, str(root / (field + ".faiss")))
    if use_qdrant:
        from qdrant_client import QdrantClient, models
        with closing(QdrantClient(path=str(root / "local_qdrant"))) as client:
            client.create_collection("demo", vectors_config={
                f: models.VectorParams(size=D, distance=models.Distance.COSINE) for f in FIELDS})
            client.upsert("demo", points=[
                models.PointStruct(id=int(i), vector={f: v.tolist() for f, v in zip(FIELDS, row)})
                for i, row in zip(ids, dense)], wait=True)
    files = {p.name: sha(p) for p in sorted(root.iterdir()) if p.is_file()}
    (root / "manifest.json").write_text(json.dumps(files, indent=2), encoding="utf8")


def covered(intervals):
    end = result = 0
    for a, b in sorted(intervals):
        if a < 0 or b <= a:
            raise ValueError("非法区间")
        result += max(0, b - max(a, end))
        end = max(end, b)
    return result


def score(s, literal):
    # 演示标定函数固定为恒等映射，生产使用各路标注集分别拟合的函数。
    parts = {
        "script": .5*literal + .2*s["script"] + .15*s["hook_text"] + .15*s["story"],
        "creative": .3*s["pain"] + .25*s["benefit"] + .45*s["proof"],
        "expression": (s["persona"] + s["setting"])/2,
        "visual_semantic": .8*s["video"] + .2*s["hook_video"]}
    total = .30*parts["script"] + .30*parts["creative"] + .15*parts["expression"] + .25*parts["visual_semantic"]
    return parts, total


def query(root, use_qdrant):
    manifest = json.loads((root / "manifest.json").read_text())
    for name, digest in manifest.items():
        if sha(root / name) != digest:
            raise ValueError("快照校验失败 " + name)
    ids = np.load(root / "ids.npy", allow_pickle=False)
    raw = np.load(root / "vectors.npy", mmap_mode="r", allow_pickle=False)
    evidence = json.loads((root / "evidence.json").read_text())
    probe = make_vector(100)
    hits = {}
    for field in FIELDS:
        ix = faiss.read_index(str(root / (field + ".faiss")))
        assert ix.ntotal == len(ids) and ix.d == D
        dist, labels = ix.search(probe[None, :], 30)
        hits[field] = {int(i): float(d) for i, d in zip(labels[0], dist[0]) if i >= 0}
    if use_qdrant:
        from qdrant_client import QdrantClient
        with closing(QdrantClient(path=str(root / "local_qdrant"))) as client:
            for f in FIELDS:
                points = client.query_points(collection_name="demo", query=probe.tolist(),
                                             using=f, limit=30).points
                qd = {p.id: p.score for p in points}
                assert qd.keys() == hits[f].keys()
                assert all(abs(qd[i] - hits[f][i]) < 1e-5 for i in qd)

    candidates = set().union(*(x.keys() for x in hits.values()))
    matches, spans, chars = [], [], []
    for j, i in enumerate(ids):
        if i not in candidates:
            continue
        e = evidence[str(i)]
        v = raw[j].astype("float32")
        v /= np.linalg.norm(v, axis=1, keepdims=True)
        sim = dict(zip(FIELDS, (v @ probe).tolist()))
        assert all(abs(sim[f] - hits[f][i]) < 1e-5 for f in FIELDS)
        qspan = [x[:2] for x in e["pairs_ms"]]
        hspan = [x[2:] for x in e["pairs_ms"]]
        spans.extend(qspan)
        chars.extend(e["chars"])
        query_cov, hist_cov = covered(qspan)/120000, covered(hspan)/120000
        literal = covered(e["chars"])/500
        parts, rank = score(sim, literal)
        # 模拟数据已完成时序、非模板、双边验证。本规则只演示分组口径。
        relation = ("NEAR_FULL" if min(query_cov, hist_cov) >= .85 else
                    "PARTIAL" if qspan else "NO_MATCH")
        matches.append({
            "content_id": int(i), "history_ids": e["ids"], "relation": relation,
            "script_high": literal >= .85, "rank_score": round(rank*100, 1),
            "scores": {k: round(v*100, 1) for k, v in parts.items()},
            "char_coverage": literal, "query_chars": e["chars"],
            "query_coverage": round(query_cov, 4), "reference_coverage": round(hist_cov, 4),
            "aligned_ms": e["pairs_ms"]})
    matches.sort(key=lambda item: (-item["rank_score"], item["content_id"]))
    def count(predicate):
        selected = [m for m in matches if predicate(m)]
        return {"video_ids": sum(len(m["history_ids"]) for m in selected),
                "distinct_files": len(selected)}
    result = {
        "simulation": True, "feature_version": "toy10-v1", "rule_version": "demo-v1",
        "query": "Q", "duration_ms": 120000,
        "scope": {"album": "edu", "before_exclusive": 100, "exhaustive_in_fixture": True},
        "evaluated": count(lambda m: True),
        "near_full": count(lambda m: m["relation"] == "NEAR_FULL"),
        "high_script": count(lambda m: m["script_high"]),
        "any_verified_footage": count(lambda m: bool(m["aligned_ms"])),
        "top_rank_score": matches[0]["rank_score"],
        "verified_ms": covered(spans), "visual_reuse": round(covered(spans)/120000, 4),
        "hook_reuse": covered([(a, min(b, 3000)) for a,b in spans if a < 3000])/3000,
        "script_char_reuse": covered(chars)/500, "matches": matches}
    assert [m["rank_score"] for m in matches] == [86.9, 66.5, 38.0]
    assert result["verified_ms"] == 116000 and result["near_full"] == {"video_ids": 2, "distinct_files": 1}
    assert result["high_script"]["video_ids"] == 3 and result["script_char_reuse"] == 1
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["build", "query"])
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--qdrant", action="store_true", help="同时验证 Qdrant 本地模式")
    args = parser.parse_args()
    (build if args.command == "build" else query)(args.snapshot, args.qdrant)
