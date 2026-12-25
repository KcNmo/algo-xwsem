"""分片内做矩阵乘法。只评同一授权域的历史成片，先检查可见时间，再取可用历史行。"""
from dataclasses import dataclass
from itertools import batched
import json
from pathlib import Path

import numpy as np

from .. import snapshot
from ..embedding.builder import DIMS
from ..records import sha


@dataclass
class Snapshot:
    root: Path
    manifest: dict
    checksum: str

    @classmethod
    def load(cls, directory):
        from ..features.index import Library, is_library, View
        if isinstance(directory, View):
            return directory
        root = Path(directory)
        if is_library(root):
            return Library(root)
        if (root / "snapshot").is_dir():
            root = root / "snapshot"
        if not (root / "manifest.json").is_file():
            raise ValueError(f"{root} 缺少已提交的快照清单")
        checksum = sha(root / "manifest.json")
        snapshot.verify(root)
        current = cls(root, snapshot.read(root / "manifest.json"), checksum)
        if current.manifest.get("feature_group", "base") != "base":
            raise ValueError("重复度评测只支持 base 特征组")
        current.check_unchanged()
        return current

    def check_unchanged(self):
        if self.checksum != sha(self.root / "manifest.json"):
            raise ValueError("评测过程中快照改变")

    def parts(self):
        for i in range(len(self.manifest["parts"])):
            folder = self.root / f"part-{i:06d}"
            rows = [json.loads(s) for s in (folder / "metadata.jsonl").read_text(encoding="utf-8").splitlines()]
            yield folder, [r for r in rows if r["kind"] == "finished"
                           and not r.get("revoked") and not r.get("deleted")]


def fields(folder):
    with (folder / "facts.jsonl").open(encoding="utf-8") as src:
        return [json.loads(line)["fields"] for line in src]


def matrices(folder):
    return {k: np.load(folder / f"{k}.npy", mmap_mode="r", allow_pickle=False) for k in DIMS}


def normalize(x):
    data = np.asarray(x, dtype=np.float32)
    norm = np.linalg.norm(data, axis=-1, keepdims=True)
    return np.divide(data, norm, out=np.full_like(data, np.nan), where=norm > 0)


@dataclass
class Query:
    meta: dict
    fields: dict
    vectors: dict
    cutoff: int | None


def queries(source, selected, cutoff):
    seen = set()
    for folder, rows in source.parts():
        if selected:
            rows = [r for r in rows if r["asset_id"] in selected]
        if not rows:
            continue
        data, facts = matrices(folder), fields(folder)
        for r in rows:
            pos = r["pos"]
            seen.add(r["asset_id"])
            # 没有可验证的版本时间时，只能用独立、事先冻结的历史快照。
            start = r.get("available_from")
            time = int(start) if start is not None else cutoff
            if time is not None and cutoff is not None:
                time = min(time, cutoff)
            yield Query(r, facts[pos], {k: normalize(v[pos]) for k, v in data.items()}, time)
    if selected and selected - seen:
        raise ValueError("指定的待评 ID 不存在或不可用")


def scope(row):
    # 特征身份仍绑定专辑。仅评测候选按授权域跨专辑匹配。
    return str(row.get("scope_id", ""))


def visible(rows, query):
    """返回可比较行掩码和因缺少版本时间无法验证的行数。"""
    mask = np.zeros(len(rows), dtype=bool)
    unknown = [0, 0]
    for i, row in enumerate(rows):
        if scope(row) != scope(query.meta) or row["asset_id"] == query.meta["asset_id"]:
            continue
        start, end = row.get("available_from"), row.get("available_to")
        if query.cutoff is None:
            mask[i] = end is None
        elif start is None:
            unknown[int(row["album_id"] != query.meta["album_id"])] += 1
        else:
            mask[i] = int(start) < query.cutoff and (end is None or int(end) > query.cutoff)
    return mask, unknown


def blocks(history, batch, block_size, excluded):
    probes = {k: np.stack([q.vectors[k] for q in batch]) for k in DIMS}
    domains = {scope(q.meta) for q in batch}
    asset_index, file_index = {}, {}
    for folder, rows in history.parts():
        relevant = [r for r in rows if scope(r) in domains
                    and (scope(r), r["asset_id"]) not in excluded]
        if not relevant:
            continue
        data, facts = matrices(folder), fields(folder)
        for block in batched(relevant, block_size):
            masks = [visible(block, q) for q in batch]
            indices = np.flatnonzero(np.any([m for m, _ in masks], axis=0))
            subset = [block[i] for i in indices]
            pos = [r["pos"] for r in subset]
            # 每个历史 ID 和文件在整个扫描中有一个紧凑下标，跨块别名不会重复计数。
            ids = np.asarray([asset_index.setdefault(r["asset_id"], len(asset_index))
                              for r in subset], dtype=np.intp)
            files = np.asarray([file_index.setdefault(r["content_id"], len(file_index))
                                for r in subset], dtype=np.intp)
            cosines = {}
            for k, x in data.items():
                scores = probes[k] @ normalize(x[pos]).T
                cosines[k] = np.clip(scores, -1, 1)
            yield subset, facts, ids, files, [(m[indices], n) for m, n in masks], cosines
