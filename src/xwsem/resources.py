"""源码目录和安装后的 wheel 使用同一套版本化资源。"""
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
ROOT = PACKAGE if (PACKAGE / "configs").is_dir() else PACKAGE.parents[1]
