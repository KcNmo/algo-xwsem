"""正式库按发布清单消费。分片、变更和清单一经写入就不可变，最后切换 latest。"""
from collections import Counter
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

from .. import snapshot, storage
from ..layout import library_partition, state_path
from ..records import digest, encode, sha
from ..resources import ROOT
from .identity import valid_sha
from .index import Library, catalog_row


POINTER = ("release_id", "release", "release_sha256", "index_id", "batch_id")


def schema_paths(version):
    if version not in (1, 2):
        raise ValueError("基础结构版本不兼容")
    # 发布协议、元数据和目录不变。按特征库版本选择事实及其字段定义。
    return ("schemas/metadata_v1.json", "schemas/catalog_v1.json", "schemas/changes_v1.json",
            "schemas/release_v1.json", f"schemas/facts_v{version}.json", f"schemas/understanding_v{version}.json")


def pointer(state):
    return {k: state[k] for k in POINTER}


def immutable(path, write):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        candidate = Path(tmp) / path.name
        write(candidate)
        try:
            os.link(candidate, path)
        except FileExistsError:
            if sha(candidate) != sha(path):
                raise ValueError(f"不可变文件内容冲突 {path.name}") from None
    return sha(path)


def write_changes(path, old, active, counts):
    """按有效业务键计算差异。对账移除、专辑撤权和跨专辑移动也要产生删除事件。"""
    before = {k[:-1]: row for k, (_, row) in old.index.items()} if old else {}
    with path.open("w", encoding="utf-8") as output:
        for key, row in active.items():
            prior = before.pop(key, None)
            if prior == row:
                continue
            if prior is None:
                change = "added"
            elif prior["feature_id"] != row["feature_id"]:
                change = "updated"
            elif (prior["_part"], prior["pos"]) != (row["_part"], row["pos"]):
                change = "relocated"
            else:
                change = "metadata"
            counts[change] += 1
            output.write(encode(dict(catalog_row(row), op="upsert", change=change)) + "\n")
        for (scope, kind, album, asset), row in before.items():
            counts["removed"] += 1
            output.write(encode(dict(op="remove", change="removed", scope_id=scope, kind=kind,
                                     album_id=album, asset_id=asset, version=row["version"])) + "\n")


def prepare(root, state, manifest, mode, active, old):
    previous = pointer(old.state) if old else None
    dt = library_partition(state)
    schemas = {}
    for relative in schema_paths(manifest["schema_version"]):
        schemas[relative] = immutable(root / relative, lambda p: shutil.copyfile(ROOT / relative, p))
    rid = digest([previous, state["index_id"], mode, schemas])
    changes = f"changes/{dt}/{rid}.jsonl"
    counts = Counter()
    checksum = immutable(root / changes, lambda p: write_changes(p, old, active, counts))
    release = dict(schema_version=1, release_id=rid, previous_release=previous,
                   previous_release_id=previous["release_id"] if previous else None,
                   batch_id=state["batch_id"], cutoff_s=state["last_success_s"], mode=mode,
                   progress=manifest["progress"], index_id=state["index_id"],
                   catalog=f"catalog/{state['index_id']}/current.jsonl", catalog_sha256=manifest["index_sha"],
                   rows=len(active), changes=changes, changes_sha256=checksum, counts=counts,
                   feature_group="base", feature_version=manifest["feature_version"],
                   dtype="float16", dims=manifest["dims"], schemas=schemas)
    path = f"releases/{dt}/{rid}.json"
    stamp = immutable(root / path, lambda p: snapshot.save(p, release))
    state.update(release_id=rid, release=path, release_sha256=stamp)


def read_release(root, state):
    name = state["release"]
    if (not re.fullmatch(r"releases/dt=[0-9]{8}/[0-9a-f]{64}\.json", name)
            or sha(root / name) != state["release_sha256"]):
        raise ValueError("发布清单路径或校验值错误")
    release = snapshot.read(root / name)
    if any(release[k] != state[k] for k in ("release_id", "index_id", "batch_id")):
        raise ValueError("发布清单与指针不匹配")
    return release


def verify_release(root, state):
    r = read_release(root, state)
    rid, index = r["release_id"], r["index_id"]
    previous = r["previous_release"]
    dt = library_partition(r["progress"])
    if (not valid_sha(index) or rid != digest([previous, index, r["mode"], r["schemas"]])
            or r["previous_release_id"] != (previous["release_id"] if previous else None)
            or state["release"] != f"releases/{dt}/{rid}.json"
            or r["changes"] != f"changes/{dt}/{rid}.jsonl"
            or r["catalog"] != f"catalog/{index}/current.jsonl"
            or sha(root / r["changes"]) != r["changes_sha256"]
            or sha(root / r["catalog"]) != r["catalog_sha256"]):
        raise ValueError("发布版本、变更清单或结构校验失败")
    manifest = root / "catalog" / index / "manifest.json"
    data = snapshot.read(manifest)
    if (sha(manifest) != index or set(r["schemas"]) != set(schema_paths(data["schema_version"]))
            or any(sha(root / name) != stamp for name, stamp in r["schemas"].items())
            or data["progress"] != r["progress"] or data["input_rows"] != r["rows"]
            or data["index_sha"] != r["catalog_sha256"] or data["feature_version"] != r["feature_version"]
            or data["dims"] != r["dims"] or r["cutoff_s"] != data["progress"]["last_success_s"]):
        raise ValueError("发布清单与有效目录不一致")
    return r


def remote_pointer(remote):
    key = f"{remote.prefix}/latest.json"
    try:
        response = remote.client.get_object(Bucket=remote.bucket, Key=key)
        with response["Body"].get_raw_stream() as stream:
            return pointer(json.load(stream)), response.get("ETag")
    except Exception as exc:
        if getattr(exc, "get_error_code", lambda: "")() == "NoSuchKey":
            return None, None
        raise OSError(f"无法核对 COS 发布指针 {key}，拒绝覆盖") from None


def backup(current, prefix, old=None):
    """单写者。允许跨多个本地批次补发，拒绝从过期库覆盖已前进的远端。"""
    root, state = current.root, current.state
    remote = snapshot.Archive(prefix, "library")
    target = [remote.bucket, remote.prefix]
    head, etag = remote_pointer(remote)
    latest = pointer(state)
    chain = []
    cursor = latest
    while cursor != head:
        if cursor is None:
            raise ValueError("远端不是本地发布链的前序版本，拒绝覆盖")
        r = verify_release(root, cursor)
        chain.append((cursor, r))
        cursor = r["previous_release"]
    # 同一版本补传或上次写指针后中断时，重新核验当前代。
    if not chain:
        chain.append((latest, verify_release(root, latest)))
    trusted = (old and old.state.get("archive") == target and old.state.get("archive_readback") == remote.readback
               and pointer(old.state) == head)
    prior = old.manifest["sources"] if trusted else {}
    sent = read_release(root, old.state)["schemas"] if trusted else {}
    for link, r in reversed(chain):
        lib = current if link == latest else Library(root, state=dict(r["progress"], **link))
        for name, stamp in lib.manifest["sources"].items():
            if prior.get(name) == stamp:
                continue
            folder = lib._check_part(name)
            for file in (*snapshot.read(folder / "manifest.json")["checksums"], "manifest.json"):
                remote.upload(folder / file, f"{name}/{file}")
        prior = lib.manifest["sources"]
        for name, stamp in r["schemas"].items():
            if sent.get(name) != stamp:
                remote.upload(root / name, name)
                sent[name] = stamp
        for name in (r["catalog"], f"catalog/{link['index_id']}/manifest.json", r["changes"], link["release"]):
            remote.upload(root / name, name)
    current.check_unchanged()
    if remote_pointer(remote) != (head, etag):
        raise ValueError("发布期间 COS 指针已变化，请核对写入方")
    key = f"{remote.prefix}/latest.json"
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        path = Path(tmp) / "latest.json"
        snapshot.save(path, latest)
        storage.upload_checked(remote.client, remote.cfg, path, key, advance=head is not None, etag=etag)
    state.update(archive=target, archive_readback=remote.readback)
    print(encode(dict(bucket=remote.bucket, key=key, verified=remote.verified + 1,
                      readback=remote.readback)), flush=True)


def finish(current, prefix, old=None):
    root, state = current.root, current.state
    if prefix:
        backup(current, prefix, old)
    current.check_unchanged()
    path = state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    snapshot.save(root / "latest.json", pointer(state))
    snapshot.save(path, state)
