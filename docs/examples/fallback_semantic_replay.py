"""二期小样例。用一期的模拟快照构建本地 SQLite 目录及四路 FAISS CPU 索引。
索引仅供样例固定可见集合使用，存放在快照旁边的 .local 目录。
"""
import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np

from phase1_numpy import build, checksum, load_snapshot, normalize, scan
from semantic_common import DIMS, ROUTES, fixture_report


def catalog_rows(root, local, rows, q):
    local.mkdir(exist_ok=True)
    db_path = local / "catalog.sqlite"
    signature = checksum(root / "manifest.json")
    if not db_path.exists():
        with closing(sqlite3.connect(db_path)) as db:
            db.execute("CREATE TABLE source (signature TEXT NOT NULL)")
            db.execute("INSERT INTO source VALUES (?)", (signature,))
            db.execute("""CREATE TABLE assets (pos INTEGER PRIMARY KEY, video_id, content_id,
                       scope_id, album_id, revoked, available_from, available_to)""")
            db.executemany("""INSERT INTO assets VALUES
                (:pos,:video_id,:content_id,:scope_id,:album_id,:revoked,:available_from,:available_to)""", rows)
            db.commit()
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("SELECT signature FROM source").fetchone() != (signature,):
            raise ValueError("本地目录与快照版本不符")
        positions = db.execute("""SELECT pos FROM assets
            WHERE scope_id=:scope AND album_id=:album AND revoked=0
              AND available_from<:cutoff_s AND (available_to IS NULL OR available_to>:cutoff_s)
              AND video_id<>:self ORDER BY pos""", q)
        return [rows[pos] for pos, in positions]


def local_indexes(local, rows, matrices):
    import faiss

    pos = [r["pos"] for r in rows]
    info = local / "indexes.json"
    expected = {"catalog": checksum(local / "catalog.sqlite"), "positions": pos}
    if not info.exists():
        hashes = {}
        for f in ROUTES:
            ix = faiss.IndexFlatIP(DIMS[f])
            ix.add(normalize(matrices[f][pos]))
            path = local / (f + ".faiss")
            faiss.write_index(ix, str(path))
            hashes[f] = checksum(path)
        info.write_text(json.dumps(dict(**expected, hashes=hashes)), encoding="utf-8")
    saved = json.loads(info.read_text(encoding="utf-8"))
    if any(saved[k] != v for k, v in expected.items()):
        raise ValueError("索引与当前可见集合不符")
    indexes = {}
    for f in ROUTES:
        path = local / (f + ".faiss")
        if checksum(path) != saved["hashes"][f]:
            raise ValueError("索引校验失败 " + f)
        indexes[f] = faiss.read_index(str(path))
    return indexes


def query_snapshot(root, use_faiss, prepare_only=False):
    q, rows, matrices, probes = load_snapshot(root)
    local = root.with_name(root.name + ".local")
    eligible = catalog_rows(root, local, rows, q)
    assert {r["video_id"] for r in eligible} == {"A", "B", "B2", "C"}
    indexes = local_indexes(local, eligible, matrices) if use_faiss else {}
    if prepare_only:
        return
    candidates = {i for i, r in enumerate(eligible) if r["content_id"] == q["query_content"]}
    for f in ROUTES:
        k = min(30, len(eligible))
        if use_faiss:
            _, indices = indexes[f].search(probes[f][None], k)
            candidates.update(indices[0].tolist())
        else:
            pos = [r["pos"] for r in eligible]
            scores = normalize(matrices[f][pos]) @ probes[f]
            candidates.update(np.argsort(-scores)[:k].tolist())
    # 样例仅四行，所有合格 ID 均进入候选，才能使用穷举报告。
    assert candidates == set(range(len(eligible)))
    matches = [eligible[i] for i in sorted(candidates)]
    return fixture_report(list(scan(matches, matrices, probes, block_rows=2)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("build", "index", "query"))
    parser.add_argument("path", type=Path)
    parser.add_argument("--faiss", action="store_true")
    args = parser.parse_args()
    root = args.path.resolve()
    if args.action == "build":  # 兼容原来从零生成样例的命令
        build(root)
    if args.action in ("index", "build"):
        query_snapshot(root, args.action == "index" or args.faiss, prepare_only=True)
    else:
        print(json.dumps(query_snapshot(root, args.faiss), ensure_ascii=False, indent=2))
