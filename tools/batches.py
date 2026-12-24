"""同机与分机共用的冻结清单。日期只负责定位，前序摘要决定哪些批次可接续。"""
import os
from pathlib import Path
import tempfile
import time

from xwsem import snapshot
from xwsem.features.identity import valid_sha
from xwsem.features.sync import check_pending_import, summary
from xwsem.finished_range import FinishedRange, mysql_checkpoint
from xwsem.layout import partition
from xwsem.records import digest

if __package__:
    from . import export_snapshot as exporter
else:
    import export_snapshot as exporter


def locate(root, *, batch=None, previous=None):
    if batch and not valid_sha(batch):
        raise ValueError("无效批次名")
    found = []
    for path in (root / "exports").glob(f"dt=*/{batch or '*'}.summary.json"):
        info = snapshot.read(path)
        if not batch and (info.get("previous_batch") != previous or
                          (previous is None and info["mode"] != "export")):
            continue
        if (not valid_sha(info.get("batch_id")) or path.parent.name != partition(info["cutoff_s"])
                or path.name != f"{info['batch_id']}.summary.json" or info["file"] != f"{info['batch_id']}.jsonl"):
            raise ValueError(f"导出分区或批次名错误 {path}")
        found.append(path.with_name(path.name.removesuffix(".summary.json") + ".jsonl"))
    if len(found) > 1:
        raise ValueError("存在多个可用导出，请核对批次")
    return found[0] if found else None


def freeze(root, flags, cutoff=None):
    cutoff = int(time.time()) if cutoff is None else cutoff
    folder = root / "exports" / partition(cutoff)
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        payload = Path(tmp) / "input.jsonl"
        args = exporter.arguments([*flags, "--cutoff-s", str(cutoff), "--output", str(payload)], False)
        exporter.run(args)
        info = summary(args.summary, payload)
        return seal(folder, payload, args.summary, info)


def seal(folder, payload, meta_path, info):
    """校验临时清单，以同一原子发布协议冻结各来源的批次。"""
    folder.mkdir(parents=True, exist_ok=True)
    info.pop("summary_sha256", None)
    del info["file"]
    batch = digest(info)
    info.update(batch_id=batch, file=f"{batch}.jsonl")
    info["summary_sha256"] = digest(info)
    snapshot.save(meta_path, info)
    target = folder / info["file"]
    if not target.exists():
        os.link(payload, target)
    summary(meta_path, target)
    meta = target.with_suffix(".summary.json")
    if not meta.exists():
        os.link(meta_path, meta)
    if summary(meta, target) != info:
        raise ValueError("已有批次与冻结摘要不一致")
    return target


def delta(root, state_file, *, config=None, cutoff=None, overlap=300, reconcile=False):
    state = snapshot.read(state_file)
    check_pending_import(root / "library", state)
    batch = mysql_checkpoint(state)["batch_id"]
    if not valid_sha(batch):
        raise ValueError("同步批次标识无效")
    path = locate(root, previous=batch)
    if path:
        dates = FinishedRange.from_config(state)
        dates.require_same(snapshot.read(path.with_suffix(".summary.json")))
        if state["kind"] != "segment":
            dates.require_same(exporter.load_config(config or exporter.CONFIG))
        print("重试已冻结的导出文件", path, flush=True)
        return path
    selection = state["selection"]
    scope = ["--all-albums"] if selection == "all" else ["--albums", *selection]
    return freeze(root, [*scope, "--kind", state["kind"], "--state", str(state_file),
                         "--reconcile" if reconcile else "--incremental",
                         "--config", str(config or exporter.CONFIG), "--overlap-s", str(overlap)], cutoff)
