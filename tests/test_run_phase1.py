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
from tests.test_csv_import import csv_bytes
from tests.test_uda import partition, video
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
    if os.getenv('FAIL_FULL') and any(s.endswith('/tmp/bootstrap') for s in sys.argv):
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
        self.data = self.job.root / "separate data"
        self.enterContext(patch.dict(os.environ, XWSEM_DATA_ROOT=str(self.data)))
        for name in ("tools", ".venv/bin", "configs", "media files"):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        self.script = self.root / "tools/run_phase1.sh"
        shutil.copyfile(ROOT / "tools/run_phase1.sh", self.script)
        shutil.copytree(ROOT / "tools/5090", self.root / "tools/5090")
        (self.root / "tools/daily_sync.py").symlink_to(ROOT / "tools/daily_sync.py")
        shutil.copyfile(ROOT / "pyproject.toml", self.root / "pyproject.toml")
        shutil.copyfile(ROOT / "configs/inference.json", self.root / "configs/inference.json")
        self.env = dict(os.environ, HOME=str(self.root), PYTHONPATH=os.pathsep.join(map(str, [ROOT / "src", ROOT])),
                        PYTHON_FOR_TEST=sys.executable, PYTHONDONTWRITEBYTECODE="1")
        self.env["PATH"] = f"{self.root}/.venv/bin:" + self.env["PATH"]
        for k in list(self.env):
            if k.startswith("XWSEM_"):
                del self.env[k]
        self.env["XWSEM_DATA_ROOT"] = str(self.data)
        self.env["XWSEM_EXPORT_CONFIG"] = str(ROOT / "tests/fixtures/export.json")
        self.env["XWSEM_STORAGE_CONFIG"] = str(ROOT / "tests/fixtures/storage.json")
        for name, code in {"python": '#!/bin/sh\nexec "$PYTHON_FOR_TEST" "$@"\n',
                           "xwsem": CLI.replace("#!/usr/bin/env python3", "#!/usr/bin/env python"),
                           "uv": "#!/bin/sh\nexit 0\n", "nvidia-smi": "#!/bin/sh\nexit 0\n"}.items():
            path = self.root / ".venv/bin" / name
            path.write_text(code)
            path.chmod(0o700)

    def launch(self, *args, via=None, fail=False, **env):
        cmd = [self.root / "tools/5090" / f"{via}.sh"] if via else ["bash", self.script]
        result = subprocess.run([*cmd, *args], cwd=self.job.root,
                                env=dict(self.env, **env), stdin=subprocess.DEVNULL, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
        self.assertEqual(result.returncode != 0, fail, result.stdout)
        return result.stdout

    def test_source_launchers_help_status_and_invalid_routes(self):
        for via in ("uda", "mysql", "csv"):
            self.assertIn(f"{via}.sh", self.launch("--help", via=via))
            self.assertIn(str(self.data), self.launch("status", via=via))
        for via, args in (("uda", ["--mysql"]), ("uda", ["--preexported"]), ("uda", ["export"]),
                          ("mysql", ["backfill"]), ("mysql", ["--dt", "20261220"]),
                          ("csv", []), ("csv", ["update"]), ("csv", ["--input", "a.csv", "--cos-key", "b.csv"])):
            with self.subTest(via=via, args=args):
                self.launch(*args, via=via, fail=True)
        self.assertFalse(self.data.exists())

    def test_source_launchers_reject_wrong_initial_manifest(self):
        self.export()
        self.assertIn("mysql.sh", self.launch("all", "--from", "check", "--to", "check", via="uda", fail=True))
        self.assertIn("预计处理", self.launch("all", "--from", "check", "--to", "check", via="mysql"))
        self.assertFalse((self.data / "library").exists())

    def export(self):
        with patch("tools.export_snapshot.snapshot_cursor",
                   side_effect=lambda _: nullcontext(self.job.exporter.cur)), \
                redirect_stderr(io.StringIO()), patch("time.time", return_value=100):
            return artifacts.export_history()

    def test_resume_full_and_preserve_library_and_reports(self):
        history = self.export()
        args = ["--preexported", "--offline-models", "--local-media", "media files"]
        self.launch("all", "--to", "smoke", *args)
        self.assertTrue((self.data / "tmp/smoke/snapshot/manifest.json").is_file())
        self.assertFalse((self.data / "tmp/bootstrap").exists())
        self.launch("resume", "--from", "full", *args, fail=True, FAIL_FULL="1")
        part = self.data / "tmp/bootstrap/snapshot/part-000000/manifest.json"
        modified = part.stat().st_mtime_ns
        state = self.data / "state/sync.json"
        self.assertFalse(state.exists())
        summary = history.with_suffix(".summary.json")
        info = snapshot.read(summary)
        snapshot.save(summary, dict(info, cutoff_s=info["cutoff_s"] + 1))
        self.assertIn("摘要校验失败", self.launch("resume", fail=True))
        snapshot.save(summary, info)
        output = self.launch("resume", "--to", "report", "--local-media", "media files")
        self.assertIn("开始 full", output)
        self.assertNotIn("开始 models", output)
        self.assertEqual(part.stat().st_mtime_ns, modified)
        original = state.read_bytes()
        report, = (self.data / "reports").glob("dt=*/*/business_report.html")
        self.assertIn("复用已校验的报告", self.launch("resume", "--to", "report"))
        self.assertEqual(state.read_bytes(), original)
        self.launch("--query-id", "102", "--local-only", via="evaluate")
        self.assertEqual(len(list(report.parent.parent.iterdir())), 2)
        self.launch("--query-id", "101", "--query-id", "102", "--local-only", via="evaluate")
        manifests = list(report.parent.parent.glob("*/manifest.json"))
        self.assertEqual(sorted(snapshot.read(x)["queries"] for x in manifests), [1, 1, 2])
        report.write_text("corrupted")
        self.assertIn("报告校验失败", self.launch("report", "--local-only", fail=True))
        self.assertIn("sync.json", self.launch("status"))

    def test_missing_inputs_options_and_lock(self):
        self.assertIn("无效阶段范围", self.launch("all", "--from", "full", "--to", "check", fail=True))
        self.assertIn("批次名", self.launch("sync", "--batch", "../bad", fail=True))
        self.assertIn("禁止访问数据库", self.launch("daily", "--preexported", fail=True))
        self.assertIn("只能选择一种", self.launch("source-check", "--public-media",
                                                "--local-media", "media files", fail=True))
        self.assertIn("请先上传", self.launch("export", "--preexported", fail=True))
        history = self.export()
        history.unlink()
        self.assertIn("补齐", self.launch("export", fail=True))
        self.assertFalse(history.exists())
        with (self.data / "state/.phase1.lock").open("a") as lock:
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
        reports = [snapshot.read(p) for p in (self.data / "tmp/storage-check").glob("*/result.json")]
        self.assertEqual({r["readback"]: r["ok"] for r in reports}, {"cos": True, "cos+zos": False})
        self.assertNotIn("test-only", next(self.data.glob("logs/dt=*/storage-check.log")).read_text())
        self.assertFalse((self.data / "weights").exists())

    def test_source_check_uses_private_config_or_explicit_public_mode(self):
        manifest = self.export()
        snapshot.save(manifest, dict(kind="finished", album_id="7", version=1, asset_id="101",
                                     file_pid="one.mp4", file_size=3, asr_result="private-transcript"))
        path = self.root / "configs/storage.local.json"
        cfg = snapshot.read(ROOT / "tests/fixtures/storage.json")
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
        log = next(self.data.glob("logs/dt=*/source-check.log")).read_text()
        self.assertNotIn("private-", log)
        self.assertNotIn("one.mp4", log)
        self.assertFalse((self.data / "library").exists())

    def test_one_click_and_split_increment(self):
        # 内网和 GPU 机共用临时目录来模拟文件传输。
        history = self.export()
        original = history.read_bytes()
        self.launch("all", "--offline-models", "--local-media", "media files")
        state = self.data / "state/sync.json"
        self.job.db.execute("UPDATE tblXwFinishedVideo SET deleted=1,update_time=150 WHERE id=1")
        with chdir(self.root), patch("tools.export_snapshot.snapshot_cursor",
                                     return_value=nullcontext(self.job.exporter.cur)), \
                redirect_stderr(io.StringIO()), patch("time.time", return_value=200):
            delta = artifacts.export_daily()
        with chdir(self.root), patch("tools.export_snapshot.snapshot_cursor", side_effect=AssertionError):
            self.assertEqual(artifacts.export_daily(), delta)
        self.launch("sync", "--batch", delta.stem, "--local-only", "--local-media", "media files", via="mysql")
        self.assertEqual(snapshot.read(state)["last_success_s"], 200)
        self.launch("init")
        self.assertEqual(snapshot.read(state)["last_success_s"], 200)
        # 同机执行在导出后中断，重试应直接使用已冻结批次，无需再输入数据库密码。
        with patch("tools.export_snapshot.snapshot_cursor", return_value=nullcontext(self.job.exporter.cur)), \
                redirect_stderr(io.StringIO()), patch("time.time", return_value=300):
            artifacts.export_daily()
        self.assertIn("重试已冻结", self.launch("daily", "--local-only", "--local-media", "media files", via="mysql"))
        self.assertEqual(snapshot.read(state)["last_success_s"], 300)
        self.assertEqual(history.read_bytes(), original)
        history.write_bytes(original + b"\n")
        self.assertIn("清单与导出摘要不匹配", self.launch("resume", fail=True))

    def test_update_bootstrap_and_followup(self):
        first = self.export()
        media = ["--offline-models", "--local-media", "media files"]
        self.launch("--local-only", "--preexported", *media, via="mysql")
        self.assertFalse((self.data / "reports").exists())
        self.assertEqual(snapshot.read(self.data / "library/latest.json")["batch_id"], first.stem)
        self.job.db.execute("UPDATE tblXwFinishedVideo SET folder_id=44,update_time=120 WHERE id=1")
        with patch("tools.export_snapshot.snapshot_cursor", return_value=nullcontext(self.job.exporter.cur)), \
                redirect_stderr(io.StringIO()), patch("time.time", return_value=210):
            second = artifacts.export_daily()
        self.assertEqual(first.parent, second.parent)
        self.assertNotEqual(first, second)
        self.assertIn("mysql.sh", self.launch("update", "--local-only", *media, via="uda", fail=True))
        self.assertIn("mysql.sh", self.launch("--dt", "20261220", via="uda", fail=True))
        self.assertEqual(snapshot.read(self.data / "library/latest.json")["batch_id"], first.stem)
        self.launch("update", "--local-only", *media)
        self.assertEqual(snapshot.read(self.data / "library/latest.json")["batch_id"], second.stem)
        self.assertFalse((self.root / "work").exists())
        self.assertFalse((self.root / "data").exists())
        self.assertIn(str(self.data), self.launch("status"))

    def test_fixed_start_and_end_dates_on_both_hosts(self):
        config = ROOT / "configs/defaults/export.json"
        self.job.db.execute("UPDATE tblXwFinishedVideo SET create_time=1796745600 WHERE id IN (1,2)")
        with (patch.object(artifacts.exporter, "CONFIG", config),
              patch("tools.export_snapshot.snapshot_cursor", side_effect=lambda _: nullcontext(self.job.exporter.cur)),
              redirect_stderr(io.StringIO()), patch("time.time", return_value=1796745610)):
            first = artifacts.export_history()
        self.assertEqual(snapshot.read(first.with_suffix(".summary.json"))["rows_written"], 2)
        self.assertIn("时间范围不匹配", self.launch("check", fail=True))
        self.assertFalse((self.data / "tmp/bootstrap").exists())
        output = self.launch("update", "--local-only", "--preexported", "--offline-models",
                             "--local-media", "media files", XWSEM_EXPORT_CONFIG=str(config))
        self.assertIn("预计处理 2 条成片", output)
        state = snapshot.read(self.data / "state/sync.json")
        self.assertEqual(state["finished_time_range"], {"start_date": "2026-12-09", "end_date": "2026-12-23"})
        self.assertEqual(state["last_success_s"], 1796745610)

    def test_uda_update_and_backfill_share_one_root(self):
        env = dict(XWSEM_EXPORT_CONFIG=str(ROOT / "configs/defaults/export.json"))
        rows = [video(1, "2026-12-09"), video(2, "2026-12-08")]
        partition(self.data, "20261220", rows)
        local = ["--local-only", "--local-media", "media files"]
        self.launch("--dt", "20261220", "--offline-models", *local, via="uda", **env)
        state_path = self.data / "state/sync.json"
        first = snapshot.read(state_path)
        self.assertEqual(first["uda"]["daily_dt"], "20261220")
        self.assertIn("uda.sh", self.launch("update", *local, via="mysql", fail=True, **env))
        self.assertIn("uda.sh", self.launch("export", via="mysql", fail=True, **env))
        preview = self.launch("backfill", "--days", "30", "--dt", "20261220", "--dry-run", via="uda", **env)
        self.assertIn('"check_media":1', preview)
        self.assertEqual(snapshot.read(state_path), first)
        self.assertIn("请选择", self.launch("backfill", "--dry-run", "--days", "30", "--all-history",
                                            "--dt", "20261220", fail=True, **env))
        self.use_uda_driver()
        self.launch("backfill", "--days", "30", "--dt", "20261220", *local, via="uda", **env)
        second = snapshot.read(state_path)
        self.assertEqual(second["last_success_s"], first["last_success_s"])
        self.assertEqual(second["uda"]["backfill_batches"], 1)
        partition(self.data, "20261221", [*rows, video(3, "2026-12-21")])
        self.launch("update", "--dt", "20261221", *local, **env)
        current = snapshot.read(self.data / "library/latest.json")
        release = snapshot.read(self.data / "library" / current["release"])
        self.assertEqual(release["rows"], 3)
        self.assertEqual(release["previous_release_id"], second["release_id"])

    def use_uda_driver(self):
        # 模拟 GPU，保留正式命令行解析、清单、增量和提交逻辑。
        driver = self.root / "uda_driver.py"
        driver.write_text(CLI.replace("    with patch.object(pipeline, 'run', execute):",
                                      "    from tools import uda\n"
                                      "    from contextlib import redirect_stdout\n"
                                      "    from xwsem import snapshot\n"
                                      "    read = snapshot.read\n"
                                      "    snapshot.read = lambda p: fake.cfg if p.name == 'inference.json' else read(p)\n"
                                      "    with redirect_stdout(sys.__stdout__), patch.object(pipeline, 'run', execute):")
                          .replace("cli.main()", "uda.main()"))
        (self.root / ".venv/bin/python").write_text(
            '#!/bin/sh\nif [ "$2" = tools.uda ]; then shift 2; exec "$PYTHON_FOR_TEST" uda_driver.py "$@"; fi\n'
            'exec "$PYTHON_FOR_TEST" "$@"\n')

    def test_csv_launcher_bootstraps_without_daily_source(self):
        self.use_uda_driver()
        env = dict(XWSEM_EXPORT_CONFIG=str(ROOT / "configs/defaults/export.json"))
        path = self.root / "空库 首次.csv"
        row = video(1, "2026-10-02")
        path.write_bytes(csv_bytes(row))
        args = ["--input", str(path)]
        preview = self.launch(*args, "--dry-run", via="csv", **env)
        self.assertIn('"new":1', preview)
        self.assertNotIn("开始 models", preview)
        state = self.data / "state/sync.json"
        self.assertFalse(state.exists() or (self.data / "library/latest.json").exists())
        local = ["--local-only", "--local-media", "media files"]
        self.launch(*args, "--offline-models", *local, via="csv", **env)
        first = snapshot.read(state)
        self.assertNotIn("uda", first)
        self.assertEqual((first["last_success_s"], first["finished_coverage"]), (0, []))
        self.assertIn("尚未开始", self.launch("status", via="csv", **env))
        self.assertIn('"replay":true', self.launch(*args, *local, via="csv", **env))
        partition(self.data, "20261223", [row, video(2, "2026-12-21")])
        self.launch("--dt", "20261223", *local, via="uda", **env)
        current = snapshot.read(state)
        self.assertEqual(current["initial_batch"], first["batch_id"])
        self.assertEqual(current["uda"]["daily_dt"], "20261223")
        self.assertEqual(snapshot.read(self.data / "library" / current["release"])["rows"], 2)

    def test_import_local_and_cos_commands(self):
        env = dict(XWSEM_EXPORT_CONFIG=str(ROOT / "configs/defaults/export.json"))
        rows = [video(1, "2026-12-09"), video(2, "2026-10-02"), video(3, "2026-10-02")]
        partition(self.data, "20261220", rows)
        local = ["--local-only", "--local-media", "media files"]
        self.launch("update", "--dt", "20261220", "--offline-models", *local, **env)
        self.use_uda_driver()
        path = self.root / "手动 清单.csv"
        path.write_bytes(csv_bytes(rows[1]))
        for args in (["import"], ["import", "--input", str(path), "--dt", "20261220"],
                     ["import", "--cos-key", "a.csv", "--cos-prefix", "b/"],
                     ["import", "--input", str(path), "--reconcile"], ["update", "--input", str(path)]):
            self.launch(*args, fail=True, **env)
        preview = self.launch("--input", str(path), "--dry-run", via="csv", **env)
        self.assertIn('"check_media":1', preview)
        self.assertFalse((self.data / "imports").exists())
        self.launch("import", "--with-report", "--input", str(path), *local, via="csv", **env)
        result = snapshot.read(self.data / "state/sync.json")
        detail = snapshot.read(Path(result["reports"]) / "history/details.jsonl")
        self.assertEqual(detail["eligible_ids"], 1)
        self.assertIn("已提交 CSV 批次 1", self.launch("status", **env))
        env.update(XWSEM_COS_SECRET_ID="reader", XWSEM_COS_SECRET_KEY="test-only")
        (self.root / "part.csv").write_bytes(csv_bytes(rows[1], rows[2]))
        (self.root / "qcloud_cos.py").write_text("""from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
data = Path('part.csv').read_bytes()
def CosConfig(**kw):
    assert kw["SecretKey"] == "test-only"
    return kw
class CosS3Client:
    def __init__(self, config): pass
    def head_object(self, Bucket, Key):
        return {'Content-Length': len(data), 'ETag': 'csv'}
    def list_objects(self, Bucket, Prefix, **kwargs):
        assert Prefix == 'xwsem/manual/'
        return {'IsTruncated':False, 'Contents':[dict(Key=Prefix + name, Size=size, ETag='csv', LastModified='time')
                           for name,size in [('_SUCCESS',0),('part-01.csv',len(data))]]}
    def get_object(self, Bucket, Key, IfMatch):
        assert Bucket == 'zyb-toufang-1253445850' and Key == 'xwsem/manual/part-01.csv' and IfMatch == 'csv'
        return {'Body': SimpleNamespace(get_raw_stream=lambda: BytesIO(data))}
""")
        out = self.launch("--cos-key", "xwsem/manual/part-01.csv", "--dry-run", via="csv", **env)
        self.assertIn('"reuse":1', out)
        self.assertIn('"new":1', out)
        self.launch("--cos-prefix", "xwsem/manual/", *local, via="csv", **env)
        partition(self.data, "20261221", [*rows, video(4, "2026-10-02"), video(5, "2026-12-21")])
        self.launch("update", "--dt", "20261221", *local, via="uda", **env)
        current = snapshot.read(self.data / "library/latest.json")
        release = snapshot.read(self.data / "library" / current["release"])
        self.assertEqual(release["rows"], 4)
        self.assertEqual(release["progress"]["uda"]["import_batches"], 2)

    def test_update_publishes_library_by_default(self):
        first = self.export()
        (self.root / "qcloud_cos.py").write_text("""from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

class Absent(Exception):
    def get_error_code(self):
        return "NoSuchKey"

def CosConfig(**kw):
    return kw

class CosS3Client:
    def __init__(self, cfg):
        self.out = Path("mock-bucket")
    def put_object(self, Key, Body, **kw):
        target = self.out / Key
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(Body.read())
    def get_object(self, Key, **kw):
        target = self.out / Key
        if not target.exists():
            raise Absent()
        content = target.read_bytes()
        if "Range" in kw:
            first, last = map(int, kw["Range"].removeprefix("bytes=").split("-"))
            content = content[first:last + 1]
        return {"Body": SimpleNamespace(get_raw_stream=lambda: BytesIO(content)), "ETag": "existing"}
""")
        self.launch("update", "--offline-models", "--preexported", "--local-media", "media files",
                    "--cos-only", XWSEM_OUTPUT_SECRET_ID="test", XWSEM_OUTPUT_SECRET_KEY="test-only")
        bucket = self.root / "mock-bucket/xwsem"
        head = snapshot.read(bucket / "library/latest.json")
        self.assertEqual(head["batch_id"], first.stem)
        self.assertEqual(head, snapshot.read(self.data / "library/latest.json"))
        self.assertEqual([p.name for p in bucket.iterdir()], ["library"])
        self.assertEqual({p.name for p in (bucket / "library").iterdir()},
                         {"features", "catalog", "changes", "schemas", "releases", "latest.json"})
        for target in bucket.rglob("*"):
            if target.is_file():
                self.assertEqual(target.read_bytes(), (self.data / target.relative_to(bucket)).read_bytes())
        env = dict(XWSEM_OUTPUT_SECRET_ID="test", XWSEM_OUTPUT_SECRET_KEY="test-only",
                   PYTHONPATH=str(self.root) + os.pathsep + self.env["PYTHONPATH"])
        self.launch("--query-id", "101", "--query-id", "102", "--cos-only", via="evaluate", **env)
        reports = bucket / "reports"
        item = snapshot.read(reports / "assets/101/latest.json")
        self.assertEqual(item["items"][0]["ranges"]["global"]["evaluated_ids"], 2)
        self.assertFalse((reports / "latest.json").exists())
        self.launch("get", "--asset-id", "101", via="evaluate", **env)
        self.launch("get", "--asset-id", "102", "--detail", via="evaluate", **env)
        self.launch("get", "--batch-id", item["batch_id"], via="evaluate", **env)
        self.assertEqual(snapshot.read(bucket / "library/latest.json"), head)
