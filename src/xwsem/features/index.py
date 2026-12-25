"""库的唯一提交点是 state/sync.json。索引按物理分片排序，旧分片从不就地修改。"""
from functools import cached_property
from itertools import groupby
from pathlib import Path
import re
import shutil
import tempfile

from .. import snapshot
from ..finished_range import FinishedRange, coverage, csv_progress, in_library_scope
from ..layout import state_path
from ..records import digest, encode, sha
from .identity import business_key, valid_sha
from .reader import Store, lines
from .version import base_schema, feature_version


def is_library(root):
    return (Path(root) / "latest.json").is_file() or (state_path(root).is_file() and (
        (Path(root) / "catalog").is_dir() or (Path(root) / "index").is_dir()))


SOURCE = re.compile(r"(?:full|daily)/[0-9a-f]{64}/snapshot")


def active_key(row):
    return business_key(row)[:-1]


def metadata(entry):
    return {k: v for k, v in entry.items() if k not in {"_part", "part_id", "_seconds", "_audio"}}


def base_spec(m):
    if (m.get("feature_group", "base") != "base" or m.get("simulation")
            or m.get("selected_only") or "understanding" not in m["feature_spec"]):
        raise ValueError("素材库只支持正式 base 快照")
    return dict(feature_group="base", schema_version=base_schema(m), feature_version=feature_version(m),
                **{k: m[k] for k in ("feature_spec", "dims", "understanding_version", "embedding_version")})


def feature_path(version, part_id):
    if not valid_sha(version) or not valid_sha(part_id):
        raise ValueError("无效特征版本或分片标识")
    return f"features/base/{version}/{part_id}"


def install_parts(root, store, sources):
    """只接入已通过快照校验的文件。目录名绑定版本和内容，独立于作业的局部分片号。"""
    locations = {}
    for folder, stamp in store.part_hashes.items():
        manifest = snapshot.read(folder / "manifest.json")
        if sha(folder / "manifest.json") != stamp or manifest["failed"]:
            raise ValueError("分片清单已改变或未完成")
        part_id = digest([store.version, stamp])
        name = feature_path(store.version, part_id)
        target = root / name
        manifest.update(part_id=part_id, feature_version=store.version, feature_group="base")
        del manifest["checksums"]["failures.jsonl"]
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
                stage = Path(tmp)
                for file in manifest["checksums"]:
                    shutil.copyfile(folder / file, stage / file)
                snapshot.save(stage / "manifest.json", manifest)
                snapshot.check_part(stage, manifest["version"], part_id, published=True)
                stage.rename(target)
        else:
            if snapshot.read(target / "manifest.json") != manifest:
                raise ValueError("已有特征分片清单冲突")
            snapshot.check_part(target, manifest["version"], published=True)
        locations[folder] = name
        sources[name] = sha(target / "manifest.json")
    return locations


def entries(root, store, sources):
    locations = install_parts(root, store, sources)
    for key, (folder, _) in store.index.items():
        row = store.row(key)
        facts = store.facts(key)
        if not valid_sha(row["content_id"]) or row.get("deleted") or row.get("revoked"):
            raise ValueError("基线包含不可用的业务行")
        yield dict(row, _part=locations[folder], _seconds=facts["duration_s"],
                   _audio=facts["asr_origin"] != "no_track")
    store.check_unchanged()


def catalog_row(row):
    item = dict(row)
    item["part_id"] = item.pop("_part").rsplit("/", 1)[1]
    item.setdefault("scope_id", "")
    return item


def write_index(folder, desc, active, sources, state, stats):
    folder.mkdir(parents=True, exist_ok=True)
    ordered = sorted(active.values(), key=lambda r: (r["_part"], r["pos"], business_key(r)))
    used = set()
    path = folder / "current.jsonl"
    with path.open("w", encoding="utf-8") as dst:
        for row in ordered:
            used.add(row["_part"])
            dst.write(encode(catalog_row(row)) + "\n")
    manifest = dict(desc, format_version=2, index_format=2, input_rows=len(active),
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
        committed = state is None
        if committed:
            path = state_path(self.root)
            if path.is_file():
                state = snapshot.read(path)
            else:
                from .release import read_release
                pointer = snapshot.read(self.root / "latest.json")
                state = dict(read_release(self.root, pointer)["progress"], **pointer)
        self.state = state
        self.snapshot_id = self.checksum = self.state["index_id"]
        if not valid_sha(self.snapshot_id):
            raise ValueError("素材库索引摘要无效")
        self.legacy = "release_id" not in state and not (self.root / "catalog" / self.snapshot_id).exists()
        self.path = self.root / ("index" if self.legacy else "catalog") / self.snapshot_id / "manifest.json"
        self.manifest = m = snapshot.read(self.path)
        self.version = feature_version(m)
        snapshot.check_layout(m)
        FinishedRange.from_config(m["progress"]).require_same(self.state)
        for field in ("uda", "csv", "mysql", "finished_coverage"):
            if self.state.get(field) != m["progress"].get(field):
                raise ValueError("素材库覆盖进度校验失败")
        ranges = coverage(self.state)
        imports = csv_progress(self.state)
        if (m["index_format"] != (1 if self.legacy else 2) or any(self.state.get(k) != v for k, v in m["progress"].items())
                or sha(self.path) != self.snapshot_id or sha(self.path.parent / "current.jsonl") != m["index_sha"]):
            raise ValueError("素材库索引校验失败")
        if committed and not self.legacy:
            from .release import pointer, read_release
            if snapshot.read(self.root / "latest.json") != pointer(state):
                raise ValueError("本地指针与同步状态不一致，请核验后使用 restore-state")
            release = read_release(self.root, state)
            if release["progress"] != m["progress"]:
                raise ValueError("发布进度与素材库不一致")
        self.part_hashes, self._checked = {}, set()
        for relative, expected in m["sources"].items():
            if not self.legacy:
                name = feature_path(self.version, relative.rsplit("/", 1)[-1])
                if name != relative:
                    raise ValueError("无效特征分片路径")
                folder = self.root / name
                part = snapshot.read(folder / "manifest.json")
                if (sha(folder / "manifest.json") != expected or part["feature_version"] != self.version
                        or part["part_id"] != folder.name or part["feature_group"] != "base"):
                    raise ValueError("特征分片清单校验失败")
                self.part_hashes[name] = (folder, expected, part["version"])
                continue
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
        paths = {folder.name: name for name, (folder, _, _) in self.part_hashes.items()}
        for row in lines(self.path.parent / "current.jsonl"):
            if not self.legacy:
                row["_part"] = paths.get(row.pop("part_id"))
                if row.get("scope_id") == "":
                    row.pop("scope_id")
            key = business_key(row)
            if (row["_part"] not in self.part_hashes or key[:-1] in seen
                    or not in_library_scope(row, ranges, imports)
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
            if sha(folder / "manifest.json") != checksum or snapshot.check_part(
                    folder, version, published=not self.legacy)["failed"]:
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
        if not self.legacy:
            from .release import verify_release
            verify_release(self.root, self.state)
        for name in self.part_hashes:
            self._check_part(name)
        for key in self.index:
            self.facts(key)
        self.check_unchanged()
        return dict(rows=len(self.index), sources=len({v[2] for v in self.part_hashes.values()}), parts=len(self.part_hashes),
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
