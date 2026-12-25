"""单机流水线。对外只有文件，每片完成后才能跳过。"""
import fcntl
import json
import os
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from contextlib import ExitStack, contextmanager
from itertools import batched
from pathlib import Path

import numpy as np

from . import media, snapshot
from .features.planner import Job
from .features.spec import configure, embedding_input, validate_output
from .features.version import descriptor, feature_spec, ids, versions
from .finished_range import FinishedRange
from .models import Workers
from .records import DIMS, digest, encode, script_text, sha, transcript_input


@contextmanager
def locked(work):
    work.mkdir(parents=True, exist_ok=True)
    with (work / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def config_check(cfg):
    configure(cfg, cfg.get("task", "base"))


def describe(cfg, spec=None):
    return descriptor(cfg["task"], spec if spec is not None else feature_spec(cfg))


def cached(path, key, dims=DIMS):
    with np.load(path, allow_pickle=False) as data:
        if str(data["feature_id"]) != key:
            raise ValueError("wrong_cache")
        facts = json.loads(str(data["facts"]))
        vectors = {k: data[k] for k in dims if k in data}
    return dict(feature_id=key, facts=facts, vectors=vectors)


class Batch:
    def __init__(self, cfg, workers, source, work, cache, job):
        self.cfg, self.workers, self.source = cfg, workers, source
        self.work, self.cache = work, cache
        self.job = job
        self.task = cfg["task"]
        # 在主线程一次性建立同版本特征查找表，避免多线程同时构造全库字典。
        prev = job.existing
        self.reusable = prev.by_feature if prev and prev.version == job.desc["feature_version"] else {}
        self.locks = [threading.Lock() for _ in range(256)]
        self.metrics = Counter()
        self.guard = threading.Lock()

    def timed(self, name, fn, *args):
        start = time.monotonic()
        result = fn(*args)
        with self.guard:
            self.metrics[name + "_ms"] += int((time.monotonic() - start) * 1000)
            self.metrics[name + "_count"] += 1
        return result

    def transcript(self, text, info, video, wav):
        if text:
            return text, "xwmis"
        if not info["audio"]:
            return "", "no_track"
        media.audio(video, wav, self.cfg["max_duration_s"])
        text = self.timed("asr", self.workers.call, "asr", wav)
        return text, "qwen_asr" if text else "empty_asr"

    def process(self, item):
        row = item.row
        stage = "reuse"
        try:
            if item.reuse_key:
                return self.timed(stage, self.job.existing.result, item.reuse_key)
            stage = "download"
            with tempfile.TemporaryDirectory(dir=self.work) as tmp:
                folder = Path(tmp)
                video, frames, wav = folder / "source", folder / "frames.npy", folder / "audio.wav"
                cid, size = self.timed(stage, self.source.fetch, row, video)
                if row.get("content_id") and row["content_id"] != cid:
                    raise ValueError("content_mismatch")
                stage = "probe"
                info = media.probe(video, self.cfg["max_duration_s"])
                seconds = info["seconds"]
                inputs = item.inputs
                if inputs is None:
                    inputs = transcript_input(row, seconds) if info["audio"] and self.cfg["reuse_asr"] else ""
                uid, key = ids(self.job.desc, row, cid, inputs)
                if key in self.reusable:
                    stage = "reuse"
                    return self.timed(stage, self.job.existing.result, self.reusable[key])
                group = self.task["feature_group"]
                root = self.cache if group == "base" else self.cache / "features" / group
                path = root / "vectors" / key[:2] / (key + ".npz")
                facts_path = root / "facts" / uid[:2] / (uid + ".json")
                lock_id = uid if self.job.is_base else key
                with self.locks[int(lock_id[:2], 16)]:
                    stage = "cache"
                    if path.exists():
                        saved = self.timed("cache", cached, path, key, self.cfg["dims"])
                        if saved["facts"]["content_id"] != cid:
                            raise ValueError("wrong_cache")
                        return saved
                    facts = None
                    if self.job.is_base and facts_path.exists():
                        facts = self.timed("facts_cache", snapshot.read, facts_path)
                        if facts["understanding_id"] != uid or facts["content_id"] != cid:
                            raise ValueError("wrong_facts_cache")
                        validate_output(self.task, facts["fields"])
                    elif self.job.is_base:
                        stage = "asr"
                        inputs, origin = self.transcript(inputs, info, video, wav)
                    stage = "decode"
                    count = self.timed(stage, media.sample, video, info, self.cfg, frames)
                    if facts is None:
                        facts = dict(content_id=cid, bytes=size, duration_s=seconds, frames=count)
                        if self.job.is_base:
                            facts.update(understanding_id=uid, asr_origin=origin, script=script_text(inputs) or None,
                                         asr_segments=inputs if isinstance(inputs, list) else None)
                        else:
                            facts.update(dependency_id=uid)
                        if "vl" in self.cfg["gpus"]:
                            stage = "vl"
                            fields, lengths = self.timed(stage, self.workers.call, "vl", frames, seconds, inputs)
                            facts.update(fields=validate_output(self.task, fields), vl_output_tokens=lengths)
                        if self.job.is_base:
                            facts_path.parent.mkdir(parents=True, exist_ok=True)
                            snapshot.save(facts_path, facts)
                    vectors = {}
                    if "emb" in self.cfg["gpus"]:
                        stage = "emb"
                        payload = embedding_input(self.task, facts)
                        vectors = self.timed(stage, self.workers.call, "emb", frames, seconds, payload)
                        if set(vectors) != {"video", *payload}:
                            raise ValueError("missing_embedding")
                    stage = "checkpoint"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as dst:
                        np.savez(dst, feature_id=key, facts=encode(facts), **vectors)
                    os.replace(dst.name, path)
                    return dict(feature_id=key, facts=facts, vectors=vectors)
        except BrokenProcessPool:
            raise
        except Exception as exc:
            # 不向清单写密钥、签名地址、文本或依赖的原始异常。
            reason = type(exc).__name__
            if isinstance(exc, ValueError) and str(exc).isascii() and str(exc).replace("_", "").isalpha():
                reason = str(exc)[:60]
            return dict(stage=stage, error=reason)

    def results(self, threads, block, part):
        pending = {threads.submit(self.process, row): i for i, row in enumerate(block)}
        ordered = [None] * len(block)
        errors = Counter()
        for n, future in enumerate(as_completed(pending), 1):
            result = future.result()
            i = pending[future]
            ordered[i] = (block[i].row, result)
            if "error" in result:
                errors[result["stage"] + "." + result["error"]] += 1
            if n % 25 == 0:
                print(encode(dict(part=part, completed=n, total=len(block), errors=errors)), flush=True)
        return ordered


def run(path, work, cfg, source, cache=None, worker_class=Workers, spec=None, stage_prefix=None,
        *, feature="base", existing=None, plan=None, reuse=None, dates=FinishedRange()):
    cfg = configure(cfg, feature)
    desc = describe(cfg, spec)
    if existing and not plan:
        raise ValueError("请先生成指定基线的回填计划")
    job = Job.replay(path, desc, existing, plan, dates=dates) if plan else Job(path, desc, dates=dates)
    if reuse is not None:
        if existing or plan or reuse.version != desc["feature_version"]:
            raise ValueError("增量复用需要同版本的有效历史库")
        job.existing = reuse
        job.header["existing_snapshot_id"] = reuse.snapshot_id
    base = job.manifest(cfg["part_rows"])
    if dates.fields():
        print(f"{dates}，按日期跳过 {job.skipped} 条，本次快照预计 {base['input_rows']} 条",
              file=sys.stderr, flush=True)
    dims = base["dims"]
    version = digest(base)
    with locked(work), ExitStack() as stack, ThreadPoolExecutor(max_workers=cfg["workers"]) as threads:
        out = work / "snapshot"
        out.mkdir(exist_ok=True)
        run_file = work / "run.json"
        if run_file.exists() and snapshot.read(run_file) != base:
            raise ValueError("清单、分片或特征版本改变，请使用新工作目录")
        committed = (out / "manifest.json").exists()
        if committed:
            if snapshot.read(out / "manifest.json")["version"] != version:
                raise ValueError("工作目录已包含其他快照")
            stats = snapshot.verify(out)
            if not stage_prefix:
                return stats
        if not run_file.exists():
            snapshot.save(run_file, base)
        parts, failed = [], 0
        remote = snapshot.Archive(stage_prefix, version, dims) if stage_prefix else None
        task = Batch(cfg, None, source, work, cache or work / "cache", job)
        for i, block in enumerate(batched(job.execution_items(), cfg["part_rows"])):
            folder = out / f"part-{i:06d}"
            manifest = folder / "manifest.json"
            start = time.monotonic()
            m = snapshot.check_part(folder, version, dims=dims) if manifest.exists() else None
            restored = False
            if remote and m is None:
                m = remote.restore(folder, version)
                restored = m is not None
            if m is None or m["failed"]:
                if task.workers is None and any(item.action == "compute" for item in block):
                    if task.source is None:
                        task.source = media.Media(None, cfg["max_file_bytes"])
                    task.workers = stack.enter_context(worker_class(cfg))
                m = snapshot.write_part(folder, version, task.results(threads, block, i), dims)
                snapshot.check_part(folder, version, dims=dims)
            parts.append(sha(manifest))
            if remote and not m["failed"]:
                receipt = folder / "backup.json"
                stamp = digest([remote.bucket, remote.prefix, remote.readback, parts[-1]])
                if not restored and (not receipt.exists() or snapshot.read(receipt) != stamp):
                    remote.backup(folder)
                snapshot.save(receipt, stamp)
            failed += m["failed"]
            print(encode(dict(part=i, rows=m["rows"], partial=m["partial"], failed=m["failed"],
                              restored=restored, elapsed_s=round(time.monotonic() - start, 2),
                              cumulative=dict(task.metrics))), flush=True)
            if not m["rows"]:
                raise RuntimeError("整个分片均失败，请先检查 failures.jsonl")
        job.check_unchanged()
        if failed:
            raise RuntimeError(f"{failed} 条处理失败，未发布总清单。修复后使用原命令重试")
        manifest = dict(base, version=version, parts=parts)
        stats = snapshot.verify(out, manifest)
        if not committed:
            snapshot.save(out / "manifest.json", manifest)
        return stats
