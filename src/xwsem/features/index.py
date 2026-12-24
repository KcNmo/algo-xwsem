"""库的唯一提交点是 state/sync.json。索引按物理分片排序，旧分片从不就地修改。"""
from functools import cached_property
from itertools import groupby
from pathlib import Path
import re

from .. import snapshot
from ..records import digest, encode, sha
from .identity import business_key, valid_sha
from .reader import Store, lines
from .version import feature_version

STATE = Path("state/sync.json")
SOURCE = re.compile(r"(?:full|daily)/[0-9a-f]{64}/snapshot")


def active_key(row):
    return business_key(row)[:-1]


def metadata(entry):
    return {k: v for k, v in entry.items() if k not in {"_part", "_seconds", "_audio"}}


def base_spec(m):
    if (m.get("feature_group", "base") != "base" or m.get("simulation")
            or m.get("selected_only") or "understanding" not in m["feature_spec"]):
        raise ValueError("素材库只支持正式 base 快照")
    return dict(feature_group="base", schema_version=1, feature_version=feature_version(m),
                **{k: m[k] for k in ("feature_spec", "dims", "understanding_version", "embedding_version")})


def entries(root, store):
    """将已验收分片转为活动索引行，保留判断 ASR 输入所需的时长与音轨信息。"""
    for key, (folder, _) in store.index.items():
        row = store.row(key)
        facts = store.facts(key)
        if not valid_sha(row["content_id"]) or row.get("deleted") or row.get("revoked"):
            raise ValueError("基线包含不可用的业务行")
        yield dict(row, _part=folder.relative_to(root).as_posix(), _seconds=facts["duration_s"],
                   _audio=facts["asr_origin"] != "no_track")


def write_index(folder, desc, active, sources, state, stats):
    folder.mkdir(parents=True, exist_ok=True)
    ordered = sorted(active.values(), key=lambda r: (r["_part"], r["pos"], business_key(r)))
    used = set()
    path = folder / "current.jsonl"
    with path.open("w", encoding="utf-8") as dst:
        for row in ordered:
            used.add(row["_part"].rsplit("/", 1)[0])
            dst.write(encode(row) + "\n")
    manifest = dict(desc, format_version=2, index_format=1, input_rows=len(active),
                    index_sha=sha(path), progress=state, stats=stats,
                    sources={k: sources[k] for k in sorted(used)})
    snapshot.save(folder / "manifest.json", manifest)
    return sha(folder / "manifest.json")


class Library(Store):
    """统一读取基础快照及增量。打开时校验索引与来源清单，访问分片时核验文件。"""
    group = "base"
    partial = False

    def __init__(self, root, *, state=None):
        self.root = Path(root)
        self.state = state if state is not None else snapshot.read(self.root / STATE)
        self.snapshot_id = self.checksum = self.state["index_id"]
        if not valid_sha(self.snapshot_id):
            raise ValueError("素材库索引摘要无效")
        self.path = self.root / "index" / self.snapshot_id / "manifest.json"
        self.manifest = m = snapshot.read(self.path)
        self.version = feature_version(m)
        snapshot.check_layout(m)
        if (m["index_format"] != 1 or any(self.state.get(k) != v for k, v in m["progress"].items())
                or sha(self.path) != self.snapshot_id or sha(self.path.parent / "current.jsonl") != m["index_sha"]):
            raise ValueError("素材库索引校验失败")
        self.part_hashes, self._checked = {}, set()
        for relative, expected in m["sources"].items():
            if not SOURCE.fullmatch(relative):
                raise ValueError("无效分片路径")
            source = self.root / relative
            if sha(source / "manifest.json") != expected:
                raise ValueError("库来源快照已改变")
            base = snapshot.read(source / "manifest.json")
            if base_spec(base) != base_spec(m):
                raise ValueError("库来源特征版本不同")
            for i, checksum in enumerate(base["parts"]):
                folder = source / f"part-{i:06d}"
                self.part_hashes[folder.relative_to(self.root).as_posix()] = (folder, checksum, base["version"])
        self.failed, self.index = set(), {}
        seen = set()
        albums = set(self.state["albums"])
        for row in lines(self.path.parent / "current.jsonl"):
            key = business_key(row)
            if (row["_part"] not in self.part_hashes or key[:-1] in seen
                    or row.get("revoked") or row.get("deleted") or row["album_id"] not in albums):
                raise ValueError("当前索引包含越界或重复记录")
            seen.add(key[:-1])
            self.index[key] = (self.part_hashes[row["_part"]][0], row)
        if len(self.index) != m["input_rows"]:
            raise ValueError("当前索引行数不符")
        self._init_cache(m["dims"])
        self._check_manifests()

    @cached_property
    def by_feature(self):
        return {r["feature_id"]: key for key, (_, r) in self.index.items()}

    def row(self, key):
        return self.index[key][1]

    def facts(self, key):
        row = self.row(key)
        self._check_part(row["_part"])
        facts = super().facts(key)
        if facts["feature_id"] != row["feature_id"] or facts["content_id"] != row["content_id"]:
            raise ValueError("索引和特征行不匹配")
        return facts

    def _check_part(self, name):
        folder, checksum, version = self.part_hashes[name]
        if name not in self._checked:
            if sha(folder / "manifest.json") != checksum or snapshot.check_part(folder, version)["failed"]:
                raise ValueError("历史分片校验失败")
            self._checked.add(name)
        return folder

    def check_unchanged(self):
        if sha(self.path) != self.snapshot_id or sha(self.path.parent / "current.jsonl") != self.manifest["index_sha"]:
            raise ValueError("索引清单发生变化")
        self._check_manifests()

    def _check_manifests(self):
        for folder, checksum, _ in self.part_hashes.values():
            if sha(folder / "manifest.json") != checksum:
                raise ValueError("历史分片清单发生变化")

    def verify(self):
        for name in self.part_hashes:
            self._check_part(name)
        for key in self.index:
            self.facts(key)
        self.check_unchanged()
        return dict(rows=len(self.index), sources=len(self.manifest["sources"]),
                    index_id=self.snapshot_id, last_success_s=self.state["last_success_s"])

    def parts(self):
        yield from self.view().parts()

    def view(self, keys=None, *, exclude=False):
        return View(self, keys, exclude)


class View:
    """同一冻结索引上分离当批待评成片和有效历史，避免同批互相污染。"""
    def __init__(self, library, keys, exclude):
        self.library, self.keys, self.exclude = library, keys, exclude
        self.manifest = library.manifest
        self.checksum = (library.snapshot_id if keys is None else
                         digest([library.snapshot_id, sorted(keys), exclude]))

    def check_unchanged(self):
        self.library.check_unchanged()

    def parts(self):
        records = (r for key, (_, r) in self.library.index.items() if r["kind"] == "finished"
                   and (self.keys is None or (key[:-1] in self.keys) != self.exclude))
        for name, rows in groupby(records, key=lambda r: r["_part"]):
            yield self.library._check_part(name), list(rows)
