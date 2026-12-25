"""计划只列身份与动作。执行前按冻结输入重建计划，禁止把手改的行当成复用凭据。"""
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import tempfile

from ..finished_range import FinishedRange
from ..records import encode, inspect, rows, saved_input, sha, transcript_input
from .identity import business_key, clean, dependency, valid_sha
from .reader import open_store
from .version import ids

MODES = {
    "all": {"missing", "stale", "content_changed", "reverify", "failed"},
    "missing": {"missing", "reverify"},
    "stale": {"stale", "content_changed", "reverify"},
    "failed": {"failed"},
}


@dataclass
class Item:
    row: dict
    inputs: dict | str | list | None
    state: str
    action: str
    reuse_key: tuple | None = None

    def record(self):
        scope, kind, album, asset, version = business_key(self.row)
        return dict(scope_id=scope, kind=kind, album_id=album, asset_id=asset, version=version,
                    state=self.state, action=self.action, selected=self.action == "compute")


class Job:
    def __init__(self, path, desc, *, existing=None, mode="all", albums=(), assets=(), selected_only=False,
                 dates=FinishedRange()):
        self.desc = desc
        self.dates = dates
        self.path = Path(path)
        self.source = open_store(path) if self.path.is_dir() else None
        self.existing = None
        if existing:
            self.existing = (self.source if self.source and Path(existing).resolve() == self.path.resolve()
                             else open_store(existing, allow_partial=True))
        self.selected_only = selected_only
        self.mode = mode
        self.albums, self.assets = set(map(str, albums)), set(map(str, assets))
        self.paths = desc["feature_spec"].get("task", {}).get("inputs", [])
        self.is_base = desc["feature_group"] == "base"
        if self.source:
            if self.source.group != "base" or self.source.manifest.get("simulation"):
                raise ValueError("须使用真实的 base 来源快照")
            self.input_sha = self.source.snapshot_id
            self.total = self.skipped = 0
            for key in self.source.index:
                row = self.source.row(key)
                if row.get("revoked") or row.get("deleted"):
                    continue
                if dates.includes(row):
                    self.total += 1
                else:
                    self.skipped += 1
            if not self.total and self.skipped:
                raise ValueError(f"{dates}，快照内没有符合条件的成片")
        else:
            if self.paths:
                raise ValueError("依赖基础字段时必须使用 base 快照作为输入")
            self.input_sha = sha(path)
            stats = inspect(path, dates=dates)
            self.total = stats["total"]
            self.skipped = stats.get("skipped_by_date", 0)
        if self.existing and (self.existing.group != desc["feature_group"]
                              or self.existing.manifest.get("simulation")):
            raise ValueError("已有快照必须属于目标特征组且非模拟数据")
        if mode not in MODES or (mode == "failed" and not (self.existing and self.existing.partial)):
            raise ValueError("failed 模式需要未完成的工作目录")
        self.header = dict(plan_format=1, selected_only=selected_only, mode=mode, albums=sorted(self.albums), assets=sorted(self.assets),
                           feature_group=desc["feature_group"], feature_version=desc["feature_version"],
                           input_sha=self.input_sha, source_snapshot_id=self.source.snapshot_id if self.source else None,
                           existing_snapshot_id=self.existing.snapshot_id if self.existing else None, **dates.fields())
        self.counts, self.actions = Counter(), Counter()
        self.plan_id = None

    def _source_rows(self):
        if self.source is None:
            for row in rows(self.path):
                if self.dates.includes(row):
                    yield row, None if self.is_base else {}
            return
        for key in self.source.index:
            row = clean(self.source.row(key))
            if row.get("deleted") or row.get("revoked") or not self.dates.includes(row):
                continue
            if not valid_sha(row.get("content_id")):
                raise ValueError("来源快照缺少有效内容摘要")
            facts = self.source.facts(key)
            if self.is_base:
                reuse = self.desc["feature_spec"].get("understanding", {})
                allow = not isinstance(reuse, dict) or reuse.get("reuse_asr", True)
                inputs = saved_input(facts, timed=self.desc["schema_version"] >= 2) if allow else ""
            else:
                inputs = dependency(facts, self.paths)
            yield row, inputs

    def _classify(self, row, inputs):
        prev = self.existing
        key = business_key(row)
        if not prev:
            return "missing", None
        if key in prev.failed:
            return "failed", None
        prior = prev.row(key) if key in prev.index else None
        if prior and (prior.get("revoked") or prior.get("deleted")):
            prior = None
        same_version = prev.version == self.desc["feature_version"]
        if self.source:
            _, fid = ids(self.desc, row, row["content_id"], inputs)
            match = prev.by_feature.get(fid) if same_version else None
            if match and prev.row(match)["content_id"] == row["content_id"]:
                return "ready", match
        if not prior:
            return "missing", None
        if row.get("content_id") and prior["content_id"] != row["content_id"]:
            return "content_changed", None
        if not same_version or self.source:
            return "stale", None
        # 仅明确重试同一冻结作业时，沿用已校验成功的分片行。
        if (self.mode == "failed" and prev.partial and prev.manifest["input_sha"] == self.input_sha
                and valid_sha(prior["content_id"])):
            return "ready", key
        return "reverify", None

    def items(self):
        for row, inputs in self._source_rows():
            if ((self.albums and row["album_id"] not in self.albums)
                    or (self.assets and row["asset_id"] not in self.assets)):
                continue
            state, match = self._classify(row, inputs)
            if state in MODES[self.mode]:
                action = "compute"
            elif self.selected_only:
                action = "skip"
            else:
                action = "reuse" if match else "blocked"
            yield Item(row, inputs, state, action, match)

    def execution_items(self):
        for item in self.items():
            if item.action == "blocked":
                raise ValueError("存在未覆盖的记录")
            if item.action != "skip":
                yield item

    def check_unchanged(self):
        if self.source:
            self.source.check_unchanged()
        elif sha(self.path) != self.input_sha:
            raise ValueError("输入在运行中发生变化")
        if self.existing:
            self.existing.check_unchanged()

    def lines(self):
        self.counts.clear()
        self.actions.clear()
        yield encode(self.header) + "\n"
        for item in self.items():
            self.counts[item.state] += 1
            self.actions[item.action] += 1
            yield encode(item.record()) + "\n"
        self.check_unchanged()
        if not self.counts:
            raise ValueError("计划范围为空")

    def write(self, output):
        output = Path(output)
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=output.parent, mode="w", encoding="utf-8") as temp:
            temp.writelines(self.lines())
            temp.flush()
            output.hardlink_to(temp.name)
        return dict(plan_id=sha(output), feature_version=self.desc["feature_version"],
                    states=self.counts, actions=self.actions, total=self.counts.total(), output=str(output),
                    skipped_by_date=self.skipped, **self.dates.fields())

    @classmethod
    def replay(cls, path, desc, existing, plan, *, dates=FinishedRange()):
        with Path(plan).open(encoding="utf-8") as src:
            header = json.loads(src.readline())
        dates.require_same(header)
        job = cls(path, desc, existing=existing, mode=header["mode"], albums=header["albums"],
                  assets=header["assets"], selected_only=header["selected_only"], dates=dates)
        checksum = sha256()
        for line in job.lines():
            checksum.update(line.encode())
        job.plan_id = checksum.hexdigest()
        if job.plan_id != sha(plan):
            raise ValueError("回填计划与当前输入、基线或特征版本不一致")
        if job.actions["skip"] == job.actions.total():
            raise ValueError("没有需要单独回填的记录")
        if job.actions["blocked"]:
            raise ValueError("目标范围存在未覆盖的记录，请用 all、--selected-only 或缩小范围重新规划")
        return job

    def manifest(self, part_rows):
        return dict(self.desc, format_version=2, input_sha=self.input_sha, part_rows=part_rows,
                    input_rows=self.counts.total() - self.actions["skip"] if self.plan_id else self.total,
                    selected_only=self.selected_only, source_rows=self.total,
                    source_snapshot_id=self.header["source_snapshot_id"],
                    existing_snapshot_id=self.header["existing_snapshot_id"], plan_id=self.plan_id,
                    **self.dates.fields())


def unchanged_feature(manifest, previous, row):
    """只对同一业务素材使用与旧版实测 SHA 绑定的文件路径、有效 MD5、大小和实际 ASR 输入。"""
    md5 = str(row.get("file_md5") or "").strip().lower()
    if (not re.fullmatch("[0-9a-f]{32}", md5) or md5 != str(previous.get("file_md5")).strip().lower()
            or not row.get("file_pid") or row["file_pid"] != previous.get("file_pid")
            or int(row.get("file_size") or 0) <= 0 or row["file_size"] != previous.get("file_size")
            or row.get("content_id", previous["content_id"]) != previous["content_id"]):
        return False
    inputs = ""
    if previous["_audio"] and manifest["feature_spec"]["understanding"]["reuse_asr"]:
        inputs = transcript_input(row, previous["_seconds"], timed=manifest.get("schema_version", 1) >= 2)
    return ids(manifest, row, previous["content_id"], inputs)[1] == previous["feature_id"]
