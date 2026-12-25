import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from tools.export_snapshot import export
from xwsem import media, models, pipeline, records, snapshot
from xwsem.understanding.parser import parse

ROOT = Path(__file__).resolve().parents[1]


def cpu_start(gpu, role, cfg):
    global identity
    identity = (gpu, role, os.getpid())


def cpu_ready():
    return identity


def cpu_infer():
    return identity


class SchedulingTest(unittest.TestCase):
    def test_eight_spawn_workers(self):
        cfg = snapshot.read(ROOT / "configs/inference.json")
        with patch.multiple(models, _start=cpu_start, _ready=cpu_ready, _infer=cpu_infer):
            with models.Workers(cfg) as pool:
                identities = [pool.call(role) for role, ids in cfg["gpus"].items() for _ in ids]
                self.assertEqual([(gpu, role) for gpu, role, _ in identities],
                                 [(gpu, role) for role, ids in cfg["gpus"].items() for gpu in ids])
                self.assertEqual(len({pid for _, _, pid in identities}), 8)
                self.assertEqual(pool.call("vl"), identities[0])


def example(asset_id, pid="a.mp4", **extra):
    return dict(kind="finished", album_id="7", asset_id=str(asset_id), file_pid=pid, version=1,
                duration_ms=2000, **extra)


class Fake:
    def __init__(self):
        self.calls = []

    def call(self, role, *args):
        self.calls.append(role)
        if role == "asr":
            assert args[0].read_bytes().startswith(b"RIFF")
            return "演示"
        frames, seconds, payload = args
        x, _ = models.prepare_frames(frames, 64, seconds)
        assert x.shape == (2, 64, 96, 3)
        if role == "vl":
            return snapshot.read(ROOT / "docs/examples/understanding_v2.json"), [450]
        return {k: models.short_vector(np.ones(2048), records.DIMS[k]) for k in ["video", *payload]}


class BatchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.base = Path(cls.directory.name)
        for has_audio, name in [(True, "a"), (False, "b")]:
            cmd = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=10"]
            if has_audio:
                cmd.extend(["-f", "lavfi", "-i", "sine=frequency=800"])
            subprocess.run(cmd + ["-t", "2", "-c:v", "mpeg4", str(cls.base / (name + ".mp4"))], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.source = media.Media(self.base, 1 << 20)
        self.path = self.work / "history.jsonl"
        self.cfg = dict(snapshot.read(ROOT / "configs/inference.json"), part_rows=2, workers=2, long_edge=96)
        self.models = Fake()

    def input(self, *rows):
        self.path.write_text("".join(records.encode(row) + "\n" for row in rows))

    def execute(self):
        return pipeline.run(self.path, self.work, self.cfg, self.source,
                            worker_class=lambda cfg: nullcontext(self.models), spec={"test": 1})

    def test_alias_asr_silent_restart_and_corruption(self):
        text = dict(asr_status=1, asr_result='[{"start_time":0,"end_time":1,"text":"已有"}]')
        self.input(example(2**60, **text), example(2, **text), example(3, "b.mp4"), example(4))
        self.assertEqual(records.inspect(self.path)["asr_candidates"], 2)
        stats = self.execute()
        self.assertEqual(stats, dict(rows=4, vectors=3, partial=1, failed=0))
        self.assertEqual(self.models.calls.count("asr"), 1)
        self.assertEqual(self.models.calls.count("vl"), 3)
        self.models.calls.clear()
        self.assertEqual(self.execute(), stats)
        self.assertEqual(self.models.calls, [])
        root = self.work / "snapshot"
        part = root / "part-000000"
        self.assertIn(str(2**60), (part / "metadata.jsonl").read_text())
        self.assertIn("xwmis", (part / "facts.jsonl").read_text())
        objects = {}
        with patch("xwsem.snapshot.cos_client") as client, patch.dict("os.environ", XWSEM_READBACK="cos"):
            client.return_value.put_object.side_effect = lambda Key, Body, **_: objects.update({Key: Body.read()})
            client.return_value.get_object.side_effect = lambda Key, **_: {
                "Body": SimpleNamespace(get_raw_stream=lambda: io.BytesIO(objects[Key]))}
            snapshot.publish(root, "demo")
            keys = [c.kwargs["Key"] for c in client.return_value.put_object.call_args_list]
            self.assertEqual(len(keys), 2 * (len(snapshot.FILES) + 1) + 1)
            self.assertTrue(keys[-1].endswith("/manifest.json"))
        with (part / "video.npy").open("ab") as dst:
            dst.write(b"corrupt")
        with self.assertRaises(ValueError):
            snapshot.verify(root)

    def test_retry_and_refuse_new_input(self):
        self.input(example(1), example(2, "missing.mp4"))
        with self.assertRaises(RuntimeError):
            self.execute()
        self.assertFalse((self.work / "snapshot/manifest.json").exists())
        (self.base / "missing.mp4").write_bytes((self.base / "b.mp4").read_bytes())
        self.assertEqual(self.execute()["rows"], 2)
        self.assertEqual(self.models.calls.count("vl"), 2)
        self.input(example(3))
        with self.assertRaises(ValueError):
            self.execute()

    def test_change_embedding_reuses_understanding_then_cpu_evaluates(self):
        from xwsem.evaluation.report import evaluate
        self.input(example(1), example(2))
        def run(name, emb):
            pipeline.run(self.path, self.work / name, self.cfg, self.source, cache=self.work / "shared",
                         worker_class=lambda cfg: nullcontext(self.models),
                         spec={"understanding": "vl", "embedding": emb})
        run("first", "e1")
        self.models.calls.clear()
        run("second", "e2")
        self.assertEqual(self.models.calls, ["emb"])
        with self.assertRaisesRegex(ValueError, "embedding_version"):
            evaluate(self.work / "first", self.work / "second", self.work / "bad")
        current = self.work / "second"
        evaluate(current, current, self.work / "reports", selected=["1"])
        report = snapshot.read(self.work / "reports/details.jsonl")
        self.assertEqual(report["metrics"]["same_file"]["high_ids"], 1)
        self.assertEqual(report["risk"], "同文件")
        self.assertEqual(self.models.calls, ["emb"])

    def test_failed_embedding_does_not_repeat_vl(self):
        self.input(example(1))
        infer = self.models.call
        def fail(role, *args):
            if role == "emb":
                raise ValueError("invalid_vector")
            return infer(role, *args)
        with patch.object(self.models, "call", side_effect=fail), self.assertRaises(RuntimeError):
            self.execute()
        self.assertEqual(self.execute()["rows"], 1)
        self.assertEqual(self.models.calls, ["asr", "vl", "emb"])

    def test_restore_clean_machine(self):
        objects = {}
        class Missing(Exception):
            def get_error_code(self):
                return "NoSuchKey"
        class Remote:
            def put_object(self, Key, Body, **kwargs):
                objects[Key] = Body.read()

            def get_object(self, Key, **kwargs):
                if Key not in objects:
                    raise Missing()
                return {"Body": SimpleNamespace(get_raw_stream=lambda: io.BytesIO(objects[Key]))}

        self.input(example(1), example(2, "b.mp4"))
        with patch("xwsem.snapshot.cos_client", return_value=Remote()), \
                patch.dict("os.environ", XWSEM_OUTPUT_BUCKET="test", XWSEM_READBACK="cos"), \
                patch.dict(sys.modules, {"qcloud_cos.cos_exception": SimpleNamespace(CosServiceError=Missing)}):
            for name in ("old", "replacement"):
                result = pipeline.run(self.path, self.work / name, self.cfg, self.source,
                                      worker_class=lambda cfg: nullcontext(self.models),
                                      spec={"test": 1}, stage_prefix="backup")
                self.assertEqual(result["rows"], 2)
                if name == "replacement":
                    self.assertFalse(self.models.calls)
                self.models.calls.clear()
            self.assertEqual(len(objects), len(snapshot.FILES) + 1)

    def test_checks(self):
        with self.assertRaises(ValueError):
            self.source.fetch(example(1, file_md5="0"*32), self.work / "tmp")
        for bad in ("../../x", "https://outside/x", "a?token=yes"):
            with self.assertRaises(ValueError):
                media.object_key(bad)
        self.assertFalse(records.script(example(1, asr_status=1, asr_result=[
            dict(text="过期", start_time=0, end_time=555)]), 2))
        with self.assertRaises(ValueError):
            parse('{"story":1,"story":2}')
        with self.assertRaises(ValueError):
            models.short_vector([0., 0.], 2)
        self.cfg["gpus"]["vl"].append(7)
        with self.assertRaises(ValueError):
            pipeline.config_check(self.cfg)

    def test_export(self):
        class Cursor:
            def execute(self, sql, params):
                assert "%(album_id)s" in sql
                if "UNION ALL" in sql:
                    self.batch = [{"kind": "finished", "max_id": 1, "rows_expected": 1},
                                  {"kind": "segment", "max_id": 0, "rows_expected": 0}]
                else:
                    self.batch = [example(2**60, row_id=1, folder_id=0)]
            def fetchall(self):
                return self.batch
        dst = io.StringIO()
        export(Cursor(), [7], 100, dst)
        self.assertEqual(json.loads(dst.getvalue())["asset_id"], str(2**60))
