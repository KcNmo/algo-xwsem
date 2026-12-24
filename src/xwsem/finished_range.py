"""成片创建日期的固定范围。与导出截止秒、增量变更窗口分别处理。"""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import cached_property
import json
import os
from pathlib import Path

from .layout import BEIJING
from .resources import ROOT


def export_config_path():
    if path := os.getenv("XWSEM_EXPORT_CONFIG"):
        return Path(path)
    local = ROOT / "configs/export.json"
    return local if local.exists() else ROOT / "configs/export.defaults.json"


def _day(value, key):
    if value is None:
        return None
    if isinstance(value, str):
        try:
            day = date.fromisoformat(value)
            if day.isoformat() == value:
                return day
        except ValueError:
            pass
    raise ValueError(f"finished_time_range.{key} 须为有效日期 YYYY-MM-DD 或 null")


@dataclass(frozen=True)
class FinishedRange:
    start: date | None = None
    end: date | None = None

    @classmethod
    def from_config(cls, config):
        value = config.get("finished_time_range", {})
        if not isinstance(value, dict) or set(value) - {"start_date", "end_date"}:
            raise ValueError("finished_time_range 只接受 start_date 和 end_date")
        start = _day(value.get("start_date"), "start_date")
        end = _day(value.get("end_date"), "end_date")
        if start and end and start > end:
            raise ValueError("成片起始日期不能晚于结束日期")
        return cls(start, end)

    @classmethod
    def configured(cls):
        return cls.from_config(json.loads(export_config_path().read_text(encoding="utf-8")))

    @cached_property
    def start_s(self):
        if self.start:
            return int(datetime.combine(self.start, time.min, BEIJING).timestamp())

    @cached_property
    def end_s(self):
        if self.end:
            return int(datetime.combine(self.end, time.min, BEIJING).timestamp()) + 86400

    def sql_params(self):
        return dict(finished_start_s=self.start_s, finished_end_s=self.end_s)

    def fields(self):
        # 旧的无限制摘要和状态无需改写，原有批次摘要保持可复验。
        if not self.start and not self.end:
            return {}
        return dict(finished_time_range=self.record())

    def record(self):
        return dict(start_date=self.start and self.start.isoformat(), end_date=self.end and self.end.isoformat())

    def require_same(self, other):
        if self != self.from_config(other):
            raise ValueError("成片创建时间范围不匹配，请恢复原配置或为新范围单独建库")

    def includes(self, row):
        if row["kind"] != "finished" or not (self.start or self.end):
            return True
        created = row.get("create_time")
        if type(created) is not int:
            raise ValueError("启用成片日期限制时 create_time 必须是 Unix 秒整数")
        return ((self.start_s is None or created >= self.start_s)
                and (self.end_s is None or created < self.end_s))

    def __str__(self):
        return f"成片创建日期（北京）{self.start or '不限'} 至 {self.end or '不限'}"


DAY = timedelta(days=1)


def merge(ranges):
    """合并相邻或相交的闭区间，空端点表示该侧不设限。"""
    result = []
    for r in sorted(ranges, key=lambda x: x.start or date.min):
        if not result:
            result.append(r)
            continue
        prev = result[-1]
        if prev.end and r.start and (r.start - prev.end).days > 1:
            result.append(r)
        else:
            end = max(prev.end, r.end) if prev.end and r.end else None
            result[-1] = FinishedRange(prev.start, end)
    return result


def coverage(state):
    """旧库仅记录首次范围。后续覆盖范围从已提交的进度恢复。"""
    initial = FinishedRange.from_config(state)
    if "finished_coverage" not in state:
        return [initial]
    saved = state["finished_coverage"]
    ranges = [FinishedRange.from_config(dict(finished_time_range=r)) for r in saved]
    # CSV 初建只覆盖清单中的行。在第一次完整同步前，配置范围仍待扫描。
    required = [] if state.get("last_success_s") == 0 and "csv" in state else [initial]
    if [r.record() for r in merge([*required, *ranges])] != saved:
        raise ValueError("成片覆盖区间异常，请检查库进度")
    return ranges


def csv_progress(state):
    """旧版 CSV 统计保存在 UDA 进度中。"""
    if "csv" in state:
        return state["csv"]
    uda = state.get("uda", {})
    return {k: uda[k] for k in ("import_batches", "import_dt", "last_import") if k in uda}


def mysql_checkpoint(state):
    """CSV 可以产生新发布，但不能让 MySQL 跳过新专辑或打断已导出的增量。"""
    if state.get("last_success_s") == 0 and "csv" in state:
        return dict(batch_id=state["initial_batch"], albums=[])
    return state.get("mysql", state)


def in_library_scope(row, ranges, imports):
    """手动清单按单条成片纳入维护，不扩大其所在日期的覆盖范围。"""
    return any(r.includes(row) for r in ranges) or (
        row.get("csv_import") is True and row["kind"] == "finished"
        and bool(row.get("row_id")) and imports.get("import_batches", 0) > 0
    )


def uncovered(target, covered):
    """从回补请求中扣掉已提交范围。target.end 必须是确定的历史日期。"""
    start = target.start
    for r in covered:
        if r.start and r.start > target.end:
            break
        if start and r.end and r.end < start:
            continue
        if r.start and (not start or r.start > start):
            yield FinishedRange(start, r.start - DAY)
        if not r.end or r.end >= target.end:
            return
        start = r.end + DAY
    if not start or start <= target.end:
        yield FinishedRange(start, target.end)


def history_target(state, days=None, all_history=False, start_date=None, end_date=None):
    if (days is not None) + bool(all_history) + bool(start_date or end_date) != 1:
        raise ValueError("请选择 --days N、--all-history 或 --start-date 和 --end-date")
    if start_date or end_date:
        if not start_date or not end_date:
            raise ValueError("自定义回补必须同时指定起止日期")
        return FinishedRange.from_config(dict(finished_time_range=dict(start_date=start_date, end_date=end_date)))
    if days is not None and days < 1:
        raise ValueError("--days 必须是正整数")
    initial = FinishedRange.from_config(state)
    if not initial.start:
        return None
    first = next(r.start for r in merge([initial, *coverage(state)])
                 if (not r.start or r.start <= initial.start) and (not r.end or r.end >= initial.start))
    if not first:
        return None
    if days and days >= first.toordinal():
        raise ValueError("--days 超出日期范围")
    return FinishedRange(first - timedelta(days=days) if days else None, first - DAY)
