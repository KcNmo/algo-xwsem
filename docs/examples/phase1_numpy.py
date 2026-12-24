"""旧九路格式的独立样例。当前入口见 README 和 tools/demo_snapshot.py。
只依赖 NumPy 及标准库。样例只含一条查询和完整向量，报告断言限定为测试数据。
"""
import argparse
import hashlib
import json
from pathlib import Path

import numpy as np

from semantic_common import DIMS, example_inputs, fixture_report

FILES = ["metadata.jsonl", "query.json", *[f + ".npy" for f in DIMS]]


def checksum(path):
    h = hashlib.sha256()
    with path.open("rb") as src:
        for block in iter(lambda: src.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def build(root):
    root.mkdir(parents=True, exist_ok=False)
    rows, query = example_inputs()
    columns = {"scope": "scope_id", "album": "album_id",
               "visible_from": "available_from", "visible_to": "available_to"}
    with (root / "metadata.jsonl").open("w", encoding="utf-8") as out:
        for pos, row in enumerate(rows):
            meta = {columns.get(k, k): v for k, v in row.items() if not k.startswith("v_")}
            out.write(json.dumps(dict(pos=pos, **meta)) + "\n")
    for f in DIMS:
        np.save(root / (f + ".npy"), np.asarray(
            [json.loads(row["v_"+f]) for row in rows], dtype=np.float16))
    (root / "query.json").write_text(json.dumps(query), encoding="utf-8")
    # 先写完整数据，最后提交 manifest。本例的九路输入齐全。
    manifest = {"snapshot_id": "demo", "version": "semantic-v2", "dims": DIMS, "rows": len(rows),
                "checksums": {f: checksum(root / f) for f in FILES}}
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def normalize(x):
    x = np.asarray(x, dtype=np.float32)
    n = np.linalg.norm(x, axis=-1, keepdims=True)
    if not np.isfinite(n).all() or np.any(n < 1e-8):
        raise ValueError("输入向量无效")
    return np.ascontiguousarray(x / n)


def load_snapshot(root):
    meta = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    if meta["version"] != "semantic-v2" or meta["dims"] != DIMS:
        raise ValueError("特征版本或维度不匹配")
    for f in FILES:
        if checksum(root / f) != meta["checksums"][f]:
            raise ValueError("快照校验失败 " + f)
    q = json.loads((root / "query.json").read_text(encoding="utf-8"))
    with (root / "metadata.jsonl").open(encoding="utf-8") as src:
        rows = [json.loads(line) for line in src]
    if len(rows) != meta["rows"] or any(r["pos"] != i for i, r in enumerate(rows)):
        raise ValueError("快照行号不匹配")
    matrices = {f: np.load(root / (f+".npy"), mmap_mode="r", allow_pickle=False) for f in DIMS}
    for f, x in matrices.items():
        if x.shape != (meta["rows"], DIMS[f]):
            raise ValueError("分片形状错误 " + f)
    probes = {f: normalize(json.loads(q["q_"+f])) for f in DIMS}
    return q, rows, matrices, probes


def visible(row, q):
    return (row["scope_id"] == q["scope"] and row["album_id"] == q["album"]
            and not row["revoked"] and row["video_id"] != q["self"]
            and row["available_from"] < q["cutoff_s"]
            and (row["available_to"] is None or row["available_to"] > q["cutoff_s"]))


def scan(rows, matrices, probes, block_rows):
    """完整计算每对的九项余弦。仅示例收集全部行，大库在此处流式计数。"""
    if block_rows <= 0:
        raise ValueError("分块大小必须为正")
    for start in range(0, len(rows), block_rows):
        block = rows[start:start + block_rows]
        pos = [r["pos"] for r in block]
        values = {f: normalize(x[pos]) @ probes[f] for f, x in matrices.items()}
        for i, r in enumerate(block):
            yield dict(video_id=r["video_id"], content_id=r["content_id"],
                       **{"s_" + f: float(v[i]) for f, v in values.items()})


def query_snapshot(root, block_rows=2):
    q, rows, matrices, probes = load_snapshot(root)
    eligible = [r for r in rows if visible(r, q)]
    assert {r["video_id"] for r in eligible} == {"A", "B", "B2", "C"}
    return fixture_report(list(scan(eligible, matrices, probes, block_rows)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("build", "query"))
    parser.add_argument("path", type=Path)
    parser.add_argument("--block-rows", type=int, default=2)
    args = parser.parse_args()
    if args.action == "build":
        build(args.path)
    else:
        print(json.dumps(query_snapshot(args.path, args.block_rows), ensure_ascii=False, indent=2))
