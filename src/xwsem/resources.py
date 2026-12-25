"""源码目录和安装后的 wheel 使用同一套版本化资源。"""
import os
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
ROOT = PACKAGE if (PACKAGE / "configs").is_dir() else PACKAGE.parents[1]


def config_path(name):
    """导出和存储配置依次使用显式路径、本机私有文件、随包默认文件。"""
    if override := os.getenv(f"XWSEM_{name.upper()}_CONFIG"):
        return Path(override)
    directory = ROOT / "configs"
    local = directory / f"{name}.json"
    return local if local.exists() else directory / "defaults" / local.name
