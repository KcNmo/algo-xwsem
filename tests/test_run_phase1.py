"""在隔离的项目目录启动真实 Bash 入口，模型、COS 和 MySQL 使用已有测试替身。"""
from contextlib import chdir, nullcontext, redirect_stderr
import fcntl
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

from tests import test_sync
from tools import phase1_artifacts as artifacts
from xwsem import snapshot

ROOT = Path(__file__).resolve().parents[1]

# 保留 CLI、快照、分片、缓存、评测和增量实现。用本地数据触发第二个分片读取失败。
CLI = """#!/usr/bin/env python3
import os, sys
from unittest.mock import patch
from xwsem import cli, pipeline
from tests.test_features import FeatureTest

if sys.argv[1] == 'doctor':
    sys.exit(0)
fake = FeatureTest()
fake.setUp()
try:
    fake.cfg['part_rows'] = 2
    if os.getenv('FAIL_FULL') and 'work/full' in sys.argv:
        fake.content['C'] = None
    run = pipeline.run
    def execute(path, work, cfg, source, *args, **kwargs):
        kwargs['worker_class'] = fake.start
        return run(path, work, fake.cfg, fake.source, *args, **kwargs)
    with patch.object(pipeline, 'run', execute):
        cli.main()
finally:
    fake.doCleanups()
"""


class LauncherTest(unittest.TestCase):
    def setUp(self):
        self.job = test_sync.DailyTest()
        self.addCleanup(self.job.doCleanups)
        self.job.setUp()
        self.root = self.job.root / "test project"
        for name in ("tools", "data/state", "data/daily", "work", ".venv/bin", "configs", "media files"):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        self.script = self.root / "tools/run_phase1.sh"
        shutil.copyfile(ROOT / "tools/run_phase1.sh", self.script)
        (self.root / "tools/daily_sync.py").symlink_to(ROOT / "tools/daily_sync.py")
        shutil.copyfile(ROOT / "pyproject.toml", self.root / "pyproject.toml")
        shutil.copyfile(ROOT / "configs/inference.json", self.root / "configs/inference.json")
        self.env = dict(os.environ, HOME=str(self.root), PYTHONPATH=os.pathsep.join(map(str, [ROOT / "src", ROOT])),
                        PYTHON_FOR_TEST=sys.executable, PYTHONDONTWRITEBYTECODE="1")
        self.env["PATH"] = f"{self.root}/.venv/bin:" + self.env["PATH"]
        for k in list(self.env):
            if k.startswith("XWSEM_"):
                del self.env[k]
        self.env["XWSEM_STORAGE_CONFIG"] = str(ROOT / "configs/storage.example.json")
        for name, code in {"python": '#!/bin/sh\nexec "$PYTHON_FOR_TEST" "$@"\n',
                           "xwsem": CLI.replace("#!/usr/bin/env python3", "#!/usr/bin/env python"),
                           "uv": "#!/bin/sh\nexit 0\n", "nvidia-smi": "#!/bin/sh\nexit 0\n"}.items():
            path = self.root / ".venv/bin" / name
            path.write_text(code)
            path.chmod(0o700)

    def launch(self, *args, fail=False, **env):
        result = subprocess.run(["bash", str(self.script), *args], cwd=self.job.root,
                                env=dict(self.env, **env), stdin=subprocess.DEVNULL, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
        self.assertEqual(result.returncode != 0, fail, result.stdout)
        return result.stdout

    def test_resume_full_and_preserve_library_and_reports(self):
        self.job.exporter.export("--all-albums", "--kind", "finished",
                                 "--output", self.root / artifacts.HISTORY)
        args = ["--preexported", "--offline-models", "--local-media", "media files"]
        self.launch("all", "--to", "smoke", *args)
        self.assertTrue((self.root / "work/smoke/snapshot/manifest.json").is_file())
        self.assertFalse((self.root / "work/full").exists())
        self.launch("resume", "--from", "full", *args, fail=True, FAIL_FULL="1")
        part = self.root / "work/full/snapshot/part-000000/manifest.json"
        modified = part.stat().st_mtime_ns
        state = self.root / "work/base/state/sync.json"
        self.assertFalse(state.exists())
        summary = self.root / artifacts.SUMMARY
        info = snapshot.read(summary)
        snapshot.save(summary, dict(info, cutoff_s=info["cutoff_s"] + 1))
        self.assertIn("摘要发生变化", self.launch("resume", fail=True))
        snapshot.save(summary, info)
        output = self.launch("resume", "--local-media", "media files")
        self.assertIn("开始 full", output)
        self.assertNotIn("开始 models", output)
        self.assertEqual(part.stat().st_mtime_ns, modified)
        original = state.read_bytes()
        report, = (self.root / "work/reports").glob("*/business_report.html")
        self.assertIn("复用已校验的报告", self.launch("resume"))
        self.assertEqual(state.read_bytes(), original)
        self.launch("report", "--query-id", "102")
        self.assertEqual(len(list(report.parent.parent.iterdir())), 2)
        report.write_text("corrupted")
        self.assertIn("报告校验失败", self.launch("report", fail=True))
        self.assertIn("sync.json", self.launch("status"))

    def test_missing_inputs_options_and_lock(self):
        self.assertIn("无效阶段范围", self.launch("all", "--from", "full", "--to", "check", fail=True))
        self.assertIn("批次名", self.launch("sync", "--batch", "../bad", fail=True))
        self.assertIn("禁止访问数据库", self.launch("daily", "--preexported", fail=True))
        self.assertIn("只能选择一种", self.launch("source-check", "--public-media",
                                                "--local-media", "media files", fail=True))
        self.assertIn("请先上传", self.launch("export", "--preexported", fail=True))
        (self.root / artifacts.HISTORY).write_text("{}\n")
        self.assertIn("补齐", self.launch("export", fail=True))
        self.assertFalse((self.root / artifacts.SUMMARY).exists())
        with (self.root / "work/.phase1.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertIn("已有一期任务", self.launch("check", fail=True))

    def test_storage_only_on_gpu_host_without_models(self):
        # 模拟 SDK 的对象接口，禁止任何外部请求。只传 DMP 凭证。
        (self.root / "qcloud_cos.py").write_text("""import io, os
from types import SimpleNamespace
def CosConfig(**options):
    assert os.environ['ZYB_CLUSTER_TYPE'] == 'docker'
    assert options['SecretId'] == 'test-output'
    return options
class CosS3Client:
    def __init__(self, cfg):
        self.data = {}
    def put_object(self, Key, Body, **kw):
        self.data[Key] = Body.read()
    def get_object(self, Key, **kw):
        return {'Body': SimpleNamespace(get_raw_stream=lambda: io.BytesIO(self.data[Key]))}
""")
        env = dict(XWSEM_OUTPUT_SECRET_ID="test-output", XWSEM_OUTPUT_SECRET_KEY="test-only",
                   XWSEM_ZOS_SOCKET=str(self.root / "missing.sock"))
        self.launch("setup-storage")
        self.assertIn("ZOS 边车套接字", self.launch("storage-check", fail=True, **env))
        self.assertIn("验收通过", self.launch("storage-check", "--cos-only", **env))
        reports = [snapshot.read(p) for p in (self.root / "work/storage-check").glob("*/result.json")]
        self.assertEqual({r["readback"]: r["ok"] for r in reports}, {"cos": True, "cos+zos": False})
        self.assertNotIn("test-only", (self.root / "work/logs/storage-check.log").read_text())
        self.assertFalse((self.root / "weights").exists())

    def test_source_check_uses_private_config_or_explicit_public_mode(self):
        manifest = self.root / artifacts.HISTORY
        snapshot.save(manifest, dict(kind="finished", album_id="7", version=1, asset_id="101",
                                     file_pid="one.mp4", file_size=3, asr_result="private-transcript"))
        path = self.root / "configs/storage.local.json"
        cfg = snapshot.read(ROOT / "configs/storage.example.json")
        cfg["cos"].update(secretId="source", secretKey="private-key")
        snapshot.save(path, cfg)
        (self.root / "qcloud_cos.py").write_text("""from io import BytesIO
def CosConfig(**kw):
    assert kw["SecretKey"] == "private-key"
    return kw
class CosS3Client:
    def __init__(self, config): pass
    def get_object(self, Key, Bucket):
        assert Key == "one.mp4"
        return {"Body": self}
    def get_raw_stream(self): return BytesIO(b"abc")
    def __len__(self): return 3
""")
        (self.root / "httpx.py").write_text("""from contextlib import contextmanager
from types import SimpleNamespace
@contextmanager
def stream(method, url, **kw):
    assert url.startswith("https://") and url.endswith("/one.mp4")
    yield SimpleNamespace(status_code=200, headers={}, iter_raw=lambda size: iter([b"abc"]))
""")
        self.assertIn('"mode":"sdk"', self.launch("source-check", XWSEM_STORAGE_CONFIG=str(path)))
        self.assertIn('"mode":"public"', self.launch("source-check", "--public-media", "--query-id", "101"))
        log = (self.root / "work/logs/source-check.log").read_text()
        self.assertNotIn("private-", log)
        self.assertNotIn("one.mp4", log)
        self.assertFalse((self.root / "work/base").exists())

    def test_one_click_and_split_increment(self):
        # 内网和 GPU 机共用临时目录来模拟文件传输。
        with chdir(self.root), patch("tools.export_snapshot.snapshot_cursor",
                                     side_effect=lambda _: nullcontext(self.job.exporter.cur)), \
                redirect_stderr(io.StringIO()), patch("time.time", return_value=100):
            artifacts.export_history()
        original = (self.root / artifacts.HISTORY).read_bytes()
        self.launch("all", "--offline-models", "--local-media", "media files")
        state = self.root / "work/base/state/sync.json"
        batch = snapshot.read(state)["batch_id"]
        shutil.copyfile(state, self.root / "data/state/sync.json")
        self.job.db.execute("UPDATE tblXwFinishedVideo SET deleted=1,update_time=150 WHERE id=1")
        with chdir(self.root), patch("tools.export_snapshot.snapshot_cursor",
                                     return_value=nullcontext(self.job.exporter.cur)), \
                redirect_stderr(io.StringIO()), patch("time.time", return_value=200):
            artifacts.export_daily()
        with chdir(self.root), patch("tools.export_snapshot.snapshot_cursor", side_effect=AssertionError):
            artifacts.export_daily()
        self.launch("sync", "--batch", batch, "--local-media", "media files")
        self.assertEqual(snapshot.read(state)["last_success_s"], 200)
        self.launch("init")
        self.assertEqual(snapshot.read(state)["last_success_s"], 200)
        # 同机执行在导出后中断，重试应直接使用已冻结批次，无需再输入数据库密码。
        pending = state.parents[1] / "inbox" / snapshot.read(state)["batch_id"] / "delta.jsonl"
        self.job.exporter.export("--all-albums", "--kind", "finished", "--incremental",
                                 "--state", state, "--output", pending, "--cutoff-s", 300, "--overlap-s", 0)
        self.assertIn("重试已冻结", self.launch("daily", "--local-media", "media files"))
        self.assertEqual(snapshot.read(state)["last_success_s"], 300)
        self.assertEqual((self.root / artifacts.HISTORY).read_bytes(), original)
        (self.root / artifacts.HISTORY).write_bytes(original + b"\n")
        self.assertIn("清单与导出摘要不匹配", self.launch("resume", fail=True))
