"""运行数据与项目资源独立。分区使用冻结的导出截止秒，不使用重试时间。"""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path

BEIJING = timezone(timedelta(hours=8))


def partition(cutoff_s):
    return datetime.fromtimestamp(cutoff_s, BEIJING).strftime("dt=%Y%m%d")


def library_partition(state):
    """仅导入 CSV 时还没有每日截止秒，用已冻结的清单日期归档。"""
    if state["last_success_s"] == 0 and "csv" in state:
        day = datetime.strptime(state["csv"]["import_dt"], "%Y%m%d")
        return day.strftime("dt=%Y%m%d")
    return partition(state["last_success_s"])


def data_root():
    return Path(os.environ.get("XWSEM_DATA_ROOT") or "/data/xwsem").expanduser().absolute()


def runtime(library):
    """正式 library 使用同级私有目录。自定义独立库各自维护状态。"""
    root = Path(library)
    return root.parent if root.name == "library" else root


def state_path(library):
    root = Path(library)
    legacy = root / "state/sync.json"
    if legacy.is_file():
        return legacy
    return runtime(root) / "state/sync.json"
