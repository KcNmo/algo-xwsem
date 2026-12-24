"""在 5090 上核验 UDA 全量分区并生成可复验的本地批次。"""
from collections import Counter
from datetime import datetime
import hashlib
from itertools import batched
import json
from pathlib import Path
import sqlite3

from xwsem.features.index import active_key
from xwsem.features.planner import unchanged_feature
from xwsem.finished_range import BEIJING, DAY, FinishedRange, coverage, csv_progress, merge
from xwsem.layout import partition
from xwsem.media import object_key
from xwsem.records import digest, encode, sha, validate_row

from . import batches


def check_day(dt):
    if not isinstance(dt, str) or len(dt) != 8 or not dt.isascii() or not dt.isdigit():
        raise ValueError("UDA 业务日须为 yyyyMMdd")
    day = datetime.strptime(dt, "%Y%m%d").replace(tzinfo=BEIJING)
    if day.date() >= datetime.now(BEIJING).date():
        raise ValueError("请选择已结束的北京时间业务日")
    return day


def selection(cfg):
    ids = cfg.get("allowed_album_ids")
    return sorted(map(str, ids)) if ids is not None else "all"


def check_version(row, existing):
    if (row["update_time"] < (existing.get("update_time") or 0)
            or (row["version"].isdecimal() and str(existing["version"]).isdecimal()
                and int(row["version"]) < int(existing["version"]))):
        raise ValueError("素材版本或更新时间早于当前库，拒绝回退")


class FullSnapshot:
    """临时磁盘索引只保存授权行。多月回补只解析一次全量清单。"""

    def __init__(self, db, path, dt, cfg):
        self.db, self.dt = db, dt
        self.cutoff = int((check_day(dt) + DAY).timestamp())
        self.selection = selection(cfg)
        allowed = set(self.selection) if self.selection != "all" else None
        self.initial = FinishedRange.from_config(cfg)
        self.albums = set()
        db.execute("CREATE TABLE assets (id TEXT PRIMARY KEY, album TEXT, asset TEXT, created INTEGER,"
                   " payload TEXT, UNIQUE(album, asset))")
        checksum = hashlib.sha256()
        count = expected = 0
        with path.open("rb") as src, db:
            for count, line in enumerate(src, 1):
                checksum.update(line)
                row = json.loads(line)
                if not isinstance(row, dict) or row.pop("snapshot_dt", None) != dt:
                    raise ValueError("业务日不匹配或缺少全量标记，请使用新版 UDA 全量 SQL")
                total = row.pop("snapshot_rows", None)
                if type(total) is not int or count > total or (count > 1 and total != expected):
                    raise ValueError("UDA 全量行数标记不一致")
                expected = total
                validate_row(row, count)
                if (row["kind"] != "finished" or row.get("file_type") != "video"
                        or not isinstance(row.get("file_pid"), str)
                        or "scope_id" in row or "op" in row
                        or any(not str(row.get(k, "")).isdecimal() or int(row[k]) <= 0
                               for k in ("row_id", "album_id", "asset_id"))
                        or type(row.get("create_time")) is not int or not 0 < row["create_time"] < self.cutoff
                        or type(row.get("update_time")) is not int):
                    raise ValueError(f"UDA 第 {count} 行标识、类型或时间无效")
                object_key(row["file_pid"])
                album = row["album_id"]
                if allowed is not None and album not in allowed:
                    continue
                self.albums.add(album)
                row["row_id"] = str(row["row_id"])
                row["uda_record_sha"] = digest(row)
                try:
                    db.execute("INSERT INTO assets VALUES (?,?,?,?,?)",
                               (row["row_id"], album, row["asset_id"], row["create_time"], encode(row)))
                except sqlite3.IntegrityError:
                    raise ValueError(f"UDA 第 {count} 行重复的行号或业务 ID") from None
        if not count or count != expected:
            raise ValueError(f"UDA 全量清单不完整，预期 {expected}，实际 {count}")
        db.execute("CREATE INDEX by_date ON assets(created, id)")
        self.rows = db.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
        self.source = dict(dt=dt, sha256=checksum.hexdigest(), rows=count, authorized=self.rows)

    def check(self, state, allow_shrink=False):
        if state["kind"] != "finished" or self.selection != state["selection"]:
            raise ValueError("UDA 只接入相同授权范围的成片库，请核对类型和专辑")
        self.initial.require_same(state)
        last = state.get("uda", {}).get("source")
        if self.dt < csv_progress(state).get("import_dt", ""):
            raise ValueError("UDA 快照早于手动清单，请使用同日或更新的全量分区")
        if self.cutoff < state["last_success_s"] or (last and self.dt < last["dt"]):
            raise ValueError("UDA 快照早于已提交的进度，拒绝回退")
        if last and self.dt == last["dt"] and self.source != last:
            raise ValueError("已提交的同日 UDA 快照发生变化，请恢复原分区或使用更新业务日")
        if last and self.rows * 10 < last["authorized"] * 9 and not allow_shrink:
            raise ValueError("UDA 授权清单异常缩量超过 10%，核实后指定 --dt 和 --allow-shrink")

    def select(self, ranges):
        for r in ranges:
            # 两端均有 SQL 边界，以便在全历史回补中按月走索引。
            start = r.start_s if r.start else 0
            end = r.end_s if r.end else self.cutoff
            for (payload,) in self.db.execute(
                    "SELECT payload FROM assets WHERE created>=? AND created<? ORDER BY created,id", (start, end)):
                yield json.loads(payload)

    def daily_rows(self, ranges, existing):
        yield from self.select(ranges)
        # 按稳定的数据库行号跟踪范围外单条导入。区间已经回补时，交由常规扫描维护。
        extra = (r["row_id"] for r in existing.values() if r.get("csv_import")
                 and not any(d.includes(r) for d in ranges))
        for chunk in batched(extra, 500):
            marks = ",".join("?" for _ in chunk)
            for (payload,) in self.db.execute(f"SELECT payload FROM assets WHERE id IN ({marks}) ORDER BY id", chunk):
                row = json.loads(payload)
                if not any(d.includes(row) for d in ranges):
                    yield dict(row, csv_import=True)

    def months(self, target):
        """从近到远按自然月提交。最早有数据的月份同时覆盖更早的空白日期。"""
        if not self.rows:
            raise ValueError("授权清单为空，无法确定历史起点")
        end = target.end
        while True:
            # 把没有素材的空白月份并入相邻批次，避免反复发布相同的大索引。
            bound = FinishedRange(end=end).end_s
            newest = self.db.execute("SELECT MAX(created) FROM assets WHERE created<?", (bound,)).fetchone()[0]
            if newest is None:
                yield FinishedRange(None, end)
                break
            start = datetime.fromtimestamp(newest, BEIJING).date().replace(day=1)
            if not self.db.execute("SELECT 1 FROM assets WHERE created<? LIMIT 1",
                                   (FinishedRange(start=start).start_s,)).fetchone():
                yield FinishedRange(None, end)
                break
            yield FinishedRange(start, end)
            end = start - DAY

    def estimate(self, ranges, old, *, skip_imported=False):
        counts = Counter(total=0, existing=0, new=0, check_media=0, file_bytes=0, duration_ms=0)
        imported = ({r["row_id"] for _, r in old.index.values() if r.get("csv_import")}
                    if skip_imported else set())
        for row in self.select(ranges):
            if row["row_id"] in imported:
                continue
            prior = old.index.get((*active_key(row), row["version"]))
            counts["total"] += 1
            counts["file_bytes"] += row.get("file_size") or 0
            counts["duration_ms"] += row.get("duration_ms") or 0
            counts["existing" if prior else "new"] += 1
            if not prior or (prior[1].get("uda_record_sha") != row["uda_record_sha"]
                             and not unchanged_feature(old.manifest, prior[1], row)):
                counts["check_media"] += 1
        return dict(counts, size_gib=round(counts["file_bytes"] / 2**30, 3),
                    duration_hours=round(counts["duration_ms"] / 3600000, 3))

    def freeze(self, root, temp, old=None, *, additions=None, reconcile=False, allow_shrink=False):
        """回补只写新记录。日常差异由完整覆盖区间内的当前 ID 集合计算。"""
        history = additions is not None
        previous = old.state if old else {}
        ranges = coverage(previous) if old else [self.initial]
        if old and not history and not previous["last_success_s"]:
            ranges = merge([self.initial, *ranges])
        target = merge([*ranges, *additions]) if history else ranges
        albums = sorted(self.albums | set(previous["albums"]) if history else self.albums)
        cutoff = self.cutoff
        operation = "backfill" if history else ("update" if old else "bootstrap")
        progress = dict(previous.get("uda", {}), source=self.source, operation=operation)
        progress.update(csv_progress(previous))
        if history:
            progress.update(backfill_batches=progress.get("backfill_batches", 0) + 1,
                            last_backfill=dict(dt=self.dt, ranges=[r.record() for r in additions]))
        else:
            progress["daily_dt"] = self.dt
        state = dict(uda=progress, finished_coverage=[r.record() for r in target])
        mode = "export" if not old else ("reconcile" if reconcile else "incremental")
        payload = Path(temp) / "batch.jsonl"
        counts = Counter()
        remaining = {key[:-1]: row for key, (_, row) in old.index.items()} if old else {}
        physical = {str(r["row_id"]): r for r in remaining.values() if r.get("row_id")}
        with payload.open("w", encoding="utf-8") as dst:
            def emit(row):
                dst.write(encode(row) + "\n")
                counts[row["album_id"]] += 1

            for row in (self.select(additions) if history else self.daily_rows(ranges, physical)):
                if not old:
                    emit(row)
                    continue
                key = active_key(row)
                prior = remaining.pop(key, None)
                existing = prior or physical.get(row["row_id"])
                if history and existing:
                    if prior and prior.get("csv_import") and prior["row_id"] == row["row_id"]:
                        continue  # 已单独导入，由每日更新处理其变更。
                    raise ValueError("回补行与现有索引冲突，先用最新分区执行日常更新")
                if existing:
                    check_version(row, existing)
                    if not reconcile and prior and prior.get("uda_record_sha") == row["uda_record_sha"]:
                        continue
                emit(dict(row, op="upsert", change_s=self.cutoff - 1))

            if old and not history:
                if len(remaining) * 10 > len(old.index) and not allow_shrink:
                    raise ValueError(f"待移除 {len(remaining)} 条，超过当前库 10%，核实后指定 --dt 和 --allow-shrink")
                if not reconcile:
                    for row in remaining.values():
                        if row["album_id"] not in self.albums:
                            continue  # changes 按有效专辑集合整组撤销。
                        emit(dict(kind="finished", op="remove", row_id=row["row_id"], album_id=row["album_id"],
                                  asset_id=row["asset_id"], version=row["version"], change_s=self.cutoff - 1))

        if not old and not counts.total():
            raise ValueError("首次建库范围内没有有效成片")
        parts = [dict(album_id=a, kind="finished", rows_written=counts[a], rows_expected=counts[a]) for a in albums]
        info = dict(mode=mode, operation=operation, kind="finished", cutoff_s=cutoff, selection=self.selection,
                    albums=albums, partitions=parts, totals=dict(rows_expected=counts.total()),
                    file=payload.name, sha256=sha(payload), rows_written=counts.total(),
                    **self.initial.fields(), **state)
        if old:
            info.update(previous_batch=old.state["batch_id"], since_s=0, start_s=old.state["last_success_s"])
        folder = root / "exports" / partition(cutoff)
        if old:
            folder = root / "exports" / f"dt={self.dt}" / "uda"
        path = batches.seal(folder, payload, payload.with_suffix(".summary.json"), info)
        return path, info, state
