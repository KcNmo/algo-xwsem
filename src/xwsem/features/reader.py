"""只读已验证的分片。索引只保存业务键和行定位，按需装载事实和矩阵。"""
from functools import lru_cache
import json
from pathlib import Path

import numpy as np

from .. import snapshot
from ..records import digest, sha
from .identity import business_key, dependency
from .version import feature_version


def lines(path):
    with path.open(encoding="utf-8") as src:
        for line in src:
            yield json.loads(line)


class Store:
    def __init__(self, directory, *, allow_partial=False):
        path = Path(directory)
        self.root = path / "snapshot" if (path / "snapshot").is_dir() else path
        self.path = self.root / "manifest.json"
        self.partial = not self.path.is_file()
        if self.partial:
            if not allow_partial:
                raise ValueError("缺少已提交的快照清单")
            self.path = self.root.parent / "run.json"
        self.manifest = m = snapshot.read(self.path)
        self.stamp = sha(self.path)
        self.group = m.get("feature_group", "base")
        self.version = feature_version(m)
        self.index, self.by_feature, self.failed = {}, {}, set()
        self.part_hashes = {}
        if self.partial:
            snapshot.check_layout(m)
            seen = set()
            for part in sorted(self.root.glob("part-*/manifest.json")):
                folder = part.parent
                snapshot.check_part(folder, digest(m), dims=m["dims"], batch=m, seen=seen)
                self.part_hashes[folder] = sha(part)
            if not self.part_hashes:
                raise ValueError("未提交任何可恢复的分片")
            self.snapshot_id = digest([self.stamp, list(self.part_hashes.values())])
        else:
            snapshot.verify(self.root, m)
            self.snapshot_id = self.stamp
            self.part_hashes = {self.root / f"part-{i:06d}": h for i, h in enumerate(m["parts"])}
        for folder in self.part_hashes:
            for name in ("metadata", "failures"):
                for i, row in enumerate(lines(folder / (name + ".jsonl"))):
                    key = business_key(row)
                    if key in self.index or key in self.failed:
                        raise ValueError("快照业务版本重复")
                    if name == "failures":
                        self.failed.add(key)
                    else:
                        self.index[key] = (folder, i)
                        if not row.get("revoked") and not row.get("deleted"):
                            self.by_feature[row["feature_id"]] = key
        self._init_cache(m["dims"])
        self.check_unchanged()

    def _init_cache(self, dims):
        self._metadata = lru_cache(maxsize=3)(lambda f: list(lines(f / "metadata.jsonl")))
        self._facts = lru_cache(maxsize=3)(lambda f: list(lines(f / "facts.jsonl")))
        self._arrays = lru_cache(maxsize=3)(lambda f: {
            k: np.load(f / f"{k}.npy", mmap_mode="r", allow_pickle=False) for k in dims})

    def check_unchanged(self):
        if (sha(self.path) != self.stamp or
                any(sha(f / "manifest.json") != h for f, h in self.part_hashes.items())):
            raise ValueError("来源快照已改变")

    def row(self, key):
        folder, i = self.index[key]
        return self._metadata(folder)[i]

    def facts(self, key):
        folder, _ = self.index[key]
        return self._facts(folder)[self.row(key)["pos"]]

    def result(self, key):
        folder, _ = self.index[key]
        row = self.row(key)
        if row.get("revoked") or row.get("deleted"):
            raise ValueError("forbidden")
        facts = {k: v for k, v in self.facts(key).items() if k not in {"pos", "feature_id"}}
        vectors = {k: a[row["pos"]].copy() for k, a in self._arrays(folder).items() if k not in row["missing"]}
        return dict(feature_id=row["feature_id"], facts=facts, vectors=vectors)


def open_store(directory, *, allow_partial=False):
    from .index import Library, STATE
    if (Path(directory) / STATE).is_file():
        return Library(directory)
    return Store(directory, allow_partial=allow_partial)


class FeatureReader:
    """按授权域、类型、专辑、素材、版本精确关联。调用方负责提供当前授权范围。"""
    def __init__(self, paths, expected_versions=None):
        self.stores = {group: open_store(path, allow_partial=True) for group, path in paths.items()}
        if "base" not in self.stores or any(k != v.group for k, v in self.stores.items()):
            raise ValueError("请提供 base 和名称匹配的特征快照")
        self.expected = expected_versions or {}

    def get(self, album_id, asset_id, version, groups=None, *, scope_id="", kind="finished"):
        key = tuple(map(str, (scope_id, kind, album_id, asset_id, version)))
        base = self.stores["base"]
        result = {}
        for group in groups if groups is not None else self.stores:
            store = self.stores.get(group)
            status = "ready"
            if key in base.failed:
                status = "failed"
            elif key not in base.index:
                status = "missing"
            elif base.row(key).get("revoked") or base.row(key).get("deleted"):
                status = "forbidden"
            elif not store:
                status = "missing"
            elif key in store.failed:
                status = "failed"
            elif key not in store.index:
                status = "missing"
            elif store.row(key).get("revoked") or store.row(key).get("deleted"):
                status = "forbidden"
            elif store.row(key)["content_id"] != base.row(key)["content_id"]:
                status = "source_mismatch"
            elif self.expected.get(group, store.version) != store.version:
                status = "stale"
            elif group != "base":
                paths = store.manifest["feature_spec"]["task"]["inputs"]
                values = dependency(base.facts(key), paths)
                if store.facts(key)["dependency_id"] != digest(values):
                    status = "stale"
            result[group] = dict(status=status)
            if status == "ready":
                result[group].update(store.result(key), feature_version=store.version, snapshot_id=store.snapshot_id)
        return result
