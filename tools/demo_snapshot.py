"""仅构建模拟向量快照，供不具备 GPU 和 COS 的环境验证正式评测命令。"""
import argparse
from itertools import batched
from pathlib import Path

import numpy as np

from xwsem import pipeline, snapshot
from xwsem.records import DIMS, digest, sha
from xwsem.understanding.validator import validate

EXAMPLE = Path(__file__).resolve().parents[1] / "docs/examples/understanding_v1.json"


def record(aid, *, cid=None, missing=(), sim=1.0, values=None, offer=None, **meta):
    row = dict(kind="finished", asset_id=aid, album_id="7", version="1")
    row.update(meta)
    fields = snapshot.read(EXAMPLE)
    if offer:
        fields["conversion"]["offer"] = offer
    vectors = {}
    for key, dim in DIMS.items():
        if key not in missing:
            x = (values or {}).get(key, sim)
            v = np.zeros(dim, np.float16)
            v[:2] = [x, np.sqrt(1 - x * x)]
            vectors[key] = v
    facts = dict(content_id=cid or aid, fields=validate(fields, version=1),
                 script=None if "script" in missing else "模拟口播")
    return row, dict(feature_id=digest([facts, sim, values, list(missing)]), facts=facts, vectors=vectors)


def write(root, data, size=3, revision="demo"):
    root.mkdir(parents=True, exist_ok=False)
    spec = dict(understanding=revision, embedding="synthetic-v1")
    base = dict(input_sha=digest([r for r, _ in data]), feature_spec=spec, **pipeline.versions(spec),
                input_rows=len(data), part_rows=size, dims=DIMS, simulation=True)
    version = digest(base)
    parts = []
    for i, chunk in enumerate(batched(data, size)):
        folder = root / f"part-{i:06d}"
        snapshot.write_part(folder, version, chunk)
        parts.append(sha(folder / "manifest.json"))
    snapshot.save(root / "manifest.json", dict(base, version=version, parts=parts))


def demo(root):
    root.mkdir(parents=True, exist_ok=False)
    write(root / "queries", [record("Q", available_from=100)])
    write(root / "history", [
        record("A", cid="original", sim=.95, available_from=10, offer="免费领取"),
        record("B", sim=.95, values={"video": .19, "presentation": .2}, available_from=30),
        record("C", sim=.96, missing=("script",), available_from=40),
        record("A2", album_id="8", cid="original", sim=.95, available_from=50, offer="免费领取"),
        record("D", sim=.42, available_from=60),
        record("future", available_from=110),
        record("other", scope_id="other", album_id="8", available_from=10),
        record("Q", available_from=5),
    ])


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("directory", type=Path)
    demo(cli.parse_args().directory)
