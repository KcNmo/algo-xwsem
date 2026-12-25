"""默认配置与本机覆盖文件分开存放。"""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from xwsem import resources


class ConfigPathTest(unittest.TestCase):
    def test_default_local_and_explicit_config_paths(self):
        for name in ("export", "storage"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                default = Path("configs/defaults") / f"{name}.json"
                self.assertTrue((resources.ROOT / default).is_file())
                with patch.object(resources, "ROOT", root), patch.dict(os.environ, clear=True):
                    self.assertEqual(resources.config_path(name), root / default)
                    local = root / "configs" / f"{name}.json"
                    local.parent.mkdir()
                    local.touch()
                    self.assertEqual(resources.config_path(name), local)
                    # 显式配置缺失时应由调用者报错，不能静默切回本机配置。
                    override = root / "private.json"
                    os.environ[f"XWSEM_{name.upper()}_CONFIG"] = str(override)
                    self.assertEqual(resources.config_path(name), override)
