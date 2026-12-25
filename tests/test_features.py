"""独立任务使用测试模型和临时权重，覆盖计划、合并、版本和读取。"""
from contextlib import nullcontext, redirect_stdout
from copy import deepcopy
import io
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from xwsem import cli, models, pipeline, records, snapshot
from xwsem.evaluation.report import evaluate
from xwsem.features.planner import Job
from xwsem.features.reader import FeatureReader, Store, lines
from xwsem.features.spec import configure, validate_output
from xwsem.features.version import descriptor, feature_spec, ids
from xwsem.resources import ROOT
from xwsem.understanding.parser import parse

VL = dict(feature_group="fixture", schema_version=1, revision="test-v1", engine="vl",
          inputs=["script", "fields.marketing.product"], prompt="返回包含 label 的 JSON",
          retry_prompt="核对 label", schema={"type": "object", "required": ["label"],
          "properties": {"label": {"type": "string"}}, "additionalProperties": False})
VIDEO = dict(feature_group="fixture_video", schema_version=2, revision="test-v1", engine="embedding",
             inputs=[], dimensions={"video": 32})


def asset(n, **extra):
    return dict(dict(kind="finished", album_id="7", version="1", asset_id=str(n), file_pid=f"{n}.mp4"), **extra)


class FeatureTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.raw = self.root / "assets.jsonl"
        self.cfg = dict(snapshot.read(ROOT / "configs/inference.json"), workers=2, part_rows=128)
        for role in self.cfg["gpus"]:
            folder = self.root / role
            folder.mkdir()
            (folder / "m.safetensors").write_text(role)
            self.cfg["models"][role] = str(folder)
        self.fields = snapshot.read(ROOT / "docs/examples/understanding_v2.json")
        self.downloads = []
        self.calls = []
        self.content = {}
        self.pool = Mock()
        self.pool.call.side_effect = self.call
        self.source = Mock()
        self.source.fetch.side_effect = self.fetch
        for ctx in (patch("xwsem.media.probe", return_value={"seconds": 2, "audio": False}),
                    patch("xwsem.media.sample", return_value=2), redirect_stdout(io.StringIO())):
            ctx.__enter__()
            self.addCleanup(ctx.__exit__, None, None, None)
        self.write(asset(1), asset(2))

    def write(self, *rows):
        self.raw.write_text("".join(records.encode(row) + "\n" for row in rows))

    def fetch(self, row, dest):
        pid = row["file_pid"]
        self.downloads.append(pid)
        raw = self.content.get(pid, pid)
        if raw is None:
            raise FileNotFoundError()
        return records.digest(raw), 2

    def start(self, cfg):
        self.settings = cfg
        return nullcontext(self.pool)

    def call(self, role, frames, seconds, payload):
        self.calls.append((role, payload))
        if role == "vl":
            fields = self.fields if self.settings["task"]["engine"] == "base" else {"label": "ok"}
            return deepcopy(fields), [8]
        self.assertEqual(role, "emb")
        return {k: models.short_vector(np.ones(512), self.settings["dims"][k]) for k in ("video", *payload)}

    def execute(self, name, feature="base", path=None, **kw):
        work = self.root / name
        pipeline.run(path or self.raw, work, self.cfg, self.source, feature=feature, worker_class=self.start, **kw)
        return work

    def plan(self, path, task, existing, mode="all", **kw):
        desc = pipeline.describe(configure(self.cfg, task))
        job = Job(path, desc, existing=existing, mode=mode, **kw)
        plan = self.root / f"plan-{len(list(self.root.glob('plan-*')))}.jsonl"
        report = job.write(plan)
        return report, dict(plan=plan, existing=existing)

    def test_independent_versions(self):
        def version(task, cfg):
            return pipeline.describe(configure(cfg, task))["feature_version"]
        original = version("base", self.cfg)
        before = version(VL, self.cfg)
        cfg = dict(self.cfg, workers=88, part_rows=1, gpus={"vl": list(range(8))},
                   frame_limit={"vl": 120, "emb": 1000}, reuse_asr=False)
        self.assertEqual(before, version(VL, cfg))
        self.assertEqual(configure(cfg, VL)["gpus"], {"vl": list(range(8))})
        for task in (dict(VL, prompt="另一个测试"), dict(VL, revision="v2"),
                     dict(VL, schema_version=2), dict(VL, inputs=[])):
            self.assertNotEqual(before, version(task, cfg))
        self.assertNotEqual(before, version(VL, dict(cfg, frame_limit={"vl": 64})))
        self.assertEqual(original, version("base", self.cfg))
        old = feature_spec(self.cfg)
        # 接入存储配置不改变解码、抽帧算法，须继续兼容首次部署的基础特征库。
        self.assertEqual(old["understanding"]["preprocessing"],
                         "628424f672e26894e16792f6e42a2dc7a1de88f58ec9157b1611076aa78dd9c2")
        self.assertEqual(old["embedding"]["builder"], records.sha(ROOT / "src/xwsem/embedding/builder.py"))
        (self.root / "emb/m.safetensors").write_text("changed")
        self.assertEqual(before, version(VL, cfg))
        self.assertNotEqual(original, version("base", self.cfg))
        with self.assertRaises(ValueError):
            configure(cfg, dict(VL, feature_group="base"))
        with self.assertRaises(ValueError):
            configure(self.cfg, dict(VIDEO, dimensions={"../file": 1, "video": 5}))

    def test_json_only_alias_scope_and_join(self):
        self.write(asset(1), asset(2, file_pid="1.mp4"), asset(1, scope_id="other"), asset(2, album_id=9))
        base = self.execute("base")
        self.calls.clear()
        report, opts = self.plan(base, VL, None, "missing")
        self.assertEqual(report["states"], {"missing": 4})
        group = self.execute("group", VL, base, **opts)
        self.assertEqual(self.settings["gpus"], {"vl": [0, 1, 2, 3, 4]})
        self.assertEqual(self.calls, [("vl", {"script": None, "fields.marketing.product":
                                              self.fields["marketing"]["product"]})] * 3)
        self.assertFalse(list(group.rglob("*.npy")))
        reader = FeatureReader({"base": base, "fixture": group})
        found = reader.get(7, 1, 1, ["base", "fixture", "other"])
        self.assertEqual(found["other"]["status"], "missing")
        self.assertEqual(found["fixture"]["facts"]["fields"], {"label": "ok"})
        self.assertEqual(len(found["base"]["vectors"]), 9)
        self.assertEqual(found["fixture"]["vectors"], {})
        self.assertEqual(found["fixture"]["feature_id"], reader.get(7, 2, 1)["fixture"]["feature_id"])
        self.assertNotEqual(found["fixture"]["feature_id"],
                            reader.get(7, 1, 1, scope_id="other")["fixture"]["feature_id"])
        self.assertEqual(reader.get(7, 1, 1, scope_id="absent")["base"], {"status": "missing"})
        self.assertEqual(reader.get(7, 1, 2)["fixture"], {"status": "missing"})
        self.assertEqual(Store(group).manifest["source_snapshot_id"], found["base"]["snapshot_id"])
        with self.assertRaisesRegex(ValueError, "只支持 base"):
            evaluate(base, group, self.root / "report")

    def test_vectors_only_and_combined(self):
        video = self.execute("video", VIDEO)
        self.assertEqual([k for k, _ in self.calls], ["emb", "emb"])
        store = Store(video)
        key = next(iter(store.index))
        self.assertNotIn("fields", store.facts(key))
        self.assertEqual(store.result(key)["vectors"]["video"].shape, (32,))
        both = dict(VL, engine="vl_embedding", inputs=[], dimensions={"video": 16, "label": 8})
        store = Store(self.execute("both", both))
        self.assertEqual(store.result(key)["vectors"]["label"].shape, (8,))
        self.assertEqual(store.facts(key)["fields"]["label"], "ok")
        with self.assertRaises(ValueError):
            parse('{"label":"ok","label":"bad"}', lambda data: validate_output(VL, data))
        with self.assertRaises(ValueError):
            self.execute("bad", VL)

    def test_dependencies_and_stale(self):
        base = self.execute("base")
        group = self.execute("group", VL, base)
        self.fields["conversion"]["offer"] = None
        other = self.execute("other")
        report, opts = self.plan(other, VL, group)
        self.assertEqual(report["states"], {"ready": 2})
        self.downloads.clear()
        with patch.object(self, "start", side_effect=AssertionError):
            reused = self.execute("reuse", VL, other, **opts)
        self.assertFalse(self.downloads)
        self.assertEqual(Store(reused).version, Store(group).version)
        self.fields["marketing"]["product"] = "另一课程"
        changed = self.execute("changed")
        reader = FeatureReader({"base": changed, "fixture": group})
        self.assertEqual(reader.get(7, 1, 1)["fixture"], {"status": "stale"})
        report, opts = self.plan(changed, VL, group, "stale")
        self.assertEqual(report["states"], {"stale": 2})
        self.downloads.clear()
        updated = self.execute("update", VL, changed, **opts)
        self.assertEqual(len(self.downloads), 2)
        self.assertEqual(Store(updated).version, Store(group).version)
        self.assertNotEqual(Store(updated).snapshot_id, Store(group).snapshot_id)
        task = dict(VL, prompt="v2")
        report, opts = self.plan(changed, task, updated, "missing")
        self.assertEqual(report["actions"], {"blocked": 2})
        with self.assertRaisesRegex(ValueError, "未覆盖"):
            self.execute("blocked", task, changed, **opts)
        report, opts = self.plan(changed, task, updated, "stale")
        new = self.execute("new", task, changed, **opts)
        self.assertNotEqual(Store(new).version, Store(updated).version)
        reader = FeatureReader({"base": changed, "fixture": updated}, {"fixture": Store(new).version})
        self.assertEqual(reader.get(7, 1, 1)["fixture"], {"status": "stale"})

    def test_education_input_and_timed_asr_survive_base_reuse(self):
        segments = [dict(start_time=0., end_time=1., text="讲解"), dict(start_time=1., end_time=2., text="应用题")]
        self.write(asset(1, asr_status=1, asr_result=segments))
        with patch("xwsem.media.probe", return_value=dict(seconds=2., audio=True)):
            base = self.execute("timed")
        self.assertEqual(self.calls[0], ("vl", segments))
        self.assertEqual(self.calls[1][1]["script"], "讲解 应用题")
        store = Store(base)
        self.assertEqual(store.manifest["schema_version"], 2)
        key, = store.index
        facts = store.facts(key)
        self.assertEqual(facts["asr_segments"], segments)
        self.assertEqual(facts["script"], "讲解 应用题")
        bad = dict(facts, script="不匹配")
        with self.assertRaisesRegex(ValueError, "口播分句"):
            snapshot.check_features(store.manifest, set(), [store.row(key)], [bad])
        self.downloads.clear()
        self.calls.clear()
        report, opts = self.plan(base, "base", base)
        self.assertEqual(report["states"], {"ready": 1})
        self.execute("copied", path=base, **opts)
        self.assertFalse(self.downloads or self.calls)
        task = dict(VL, inputs=["fields.education.subjects", "fields.general.summary"])
        self.execute("edu", task, base)
        self.assertEqual(self.calls[0][1]["fields.education.subjects"], ["数学"])
        self.assertEqual(self.calls[0][1]["fields.general.summary"], self.fields["general"]["summary"])

    def test_replacement_and_original_byte_check(self):
        base = self.execute("base")
        group = self.execute("group", VL, base)
        self.content["1.mp4"] = "new"
        newer = self.execute("new")
        result = FeatureReader({"base": newer, "fixture": group}).get("7", "1", "1")
        self.assertEqual(result["fixture"], {"status": "source_mismatch"})
        report, opts = self.plan(newer, VL, group, "stale")
        self.assertEqual(report["states"], {"ready": 1, "content_changed": 1})
        self.content["1.mp4"] = "changed_again"
        with self.assertRaises(RuntimeError):
            self.execute("bad", VL, newer, **opts)
        self.assertFalse((self.root / "bad/snapshot/manifest.json").exists())
        self.assertIn("content_mismatch", (self.root / "bad/snapshot/part-000000/failures.jsonl").read_text())
        self.content["1.mp4"] = "new"
        self.downloads.clear()
        self.execute("bad", VL, newer, **opts)
        self.assertEqual(self.downloads, ["1.mp4"])

    def test_selected_only_mixed_and_no_inference_for_ready(self):
        base = self.execute("base")
        _, opts = self.plan(base, VL, None, assets=["1"])
        previous = self.execute("first", VL, base, **opts)
        task = dict(VL, revision="test-v2")
        report, opts = self.plan(base, task, previous, "missing", selected_only=True)
        self.assertEqual(report["states"], {"stale": 1, "missing": 1})
        self.assertEqual(report["actions"], {"compute": 1, "skip": 1})
        self.downloads.clear()
        subset = Store(self.execute("subset", task, base, **opts))
        self.assertEqual(self.downloads, ["2.mp4"])
        self.assertTrue(subset.manifest["selected_only"])
        self.assertEqual(len(subset.index), 1)
        self.assertEqual(subset.manifest["source_rows"], 2)

    def test_raw_reverify_and_plan_integrity(self):
        old = self.execute("old")
        self.write(asset(2), asset(3), asset(4, file_pid="2.mp4"))
        report, opts = self.plan(self.raw, "base", old, "missing")
        self.assertEqual(report["states"], {"reverify": 1, "missing": 2})
        self.downloads.clear()
        self.calls.clear()
        next_path = self.execute("next", **opts)
        self.assertCountEqual(self.downloads, ["2.mp4", "3.mp4", "2.mp4"])
        self.assertEqual([k for k, _ in self.calls], ["vl", "emb"])
        self.assertEqual({k[3] for k in Store(next_path).index}, {"2", "3", "4"})
        opts["plan"].write_text(opts["plan"].read_text().replace("reverify", "ready"))
        with self.assertRaisesRegex(ValueError, "回填计划"):
            self.execute("tampered", **opts)
        _, opts = self.plan(self.raw, "base", old)
        self.write(asset(42))
        with self.assertRaisesRegex(ValueError, "回填计划"):
            self.execute("changed", **opts)
        with self.assertRaisesRegex(ValueError, "回填计划"):
            self.execute("other", **dict(opts, existing=next_path))

    def test_failed_only_and_partial_status(self):
        self.content["2.mp4"] = None
        with self.assertRaises(RuntimeError):
            self.execute("partial")
        partial = self.root / "partial"
        report, opts = self.plan(self.raw, "base", partial, "failed")
        self.assertEqual(report["states"], {"failed": 1, "ready": 1})
        self.assertEqual(FeatureReader({"base": partial}).get(7, 2, 1)["base"], {"status": "failed"})
        self.content.clear()
        self.downloads.clear()
        work = self.execute("repaired", **opts)
        self.assertEqual(self.downloads, ["2.mp4"])
        self.assertEqual(snapshot.verify(work / "snapshot")["rows"], 2)
        self.assertFalse((partial / "snapshot/manifest.json").exists())

    def test_incremental_thousand_plus_ten(self):
        # 每条的原片身份不同。使用合成模型，旧快照无共享缓存。
        self.write(*(asset(i) for i in range(1010)))
        base = self.execute("full")
        report, opts = self.plan(base, VL, None, assets=range(1000))
        first = self.execute("first", VL, base, **opts)
        self.assertEqual(report["total"], 1000)
        report, opts = self.plan(base, VL, first, "missing")
        self.assertEqual(report["states"], {"ready": 1000, "missing": 10})
        self.downloads.clear()
        self.calls.clear()
        second = self.execute("second", VL, base, **opts)
        self.assertCountEqual(self.downloads, [f"{i}.mp4" for i in range(1000, 1010)])
        self.assertEqual(len(self.calls), 10)
        store = Store(second)
        self.assertEqual(len(store.index), 1010)
        self.assertEqual(len(store.by_feature), 1010)
        self.assertEqual(len(Store(first).index), 1000)

    def test_cli_filters_and_version_pin(self):
        self.enterContext(patch.dict(os.environ, XWSEM_EXPORT_CONFIG=str(ROOT / "tests/fixtures/export.json")))
        task = self.root / "spec.json"
        cfg = self.root / "cfg.json"
        snapshot.save(task, VIDEO)
        snapshot.save(cfg, self.cfg)
        assets = self.root / "ids.txt"
        assets.write_text("2\n")
        output = self.root / "subset.jsonl"
        argv = ["xwsem", "plan", "--input", str(self.raw), "--feature", str(task), "--config", str(cfg),
                "--output", str(output), "--album-id", "7", "--asset-list", str(assets)]
        with patch.object(sys, "argv", argv):
            cli.main()
        header, row = list(lines(output))
        self.assertEqual(row["asset_id"], "2")
        self.assertTrue(row["selected"])
        with patch.object(sys, "argv", argv + ["--feature-version", "wrong"]), self.assertRaises(SystemExit), \
                patch.object(sys, "stderr", io.StringIO()):
            cli.main()
        with self.assertRaises(FileExistsError), patch.object(sys, "argv", argv):
            cli.main()

    def test_v1_base_is_readable_and_must_not_mix_with_v2(self):
        current = Store(self.execute("base-v2"))
        legacy = self.root / "base-v1"
        legacy.mkdir()
        spec = deepcopy(current.manifest["feature_spec"])
        spec["understanding"] = dict(revision="vl-asr-v1", reuse_asr=True,
                                     schema=snapshot.read(ROOT / "schemas/understanding_v1.json"))
        desc = descriptor(dict(feature_group="base", engine="base", schema_version=1), spec)
        base = dict(desc, input_sha=current.manifest["input_sha"], input_rows=2, part_rows=2, format_version=2)
        results = []
        for key in current.index:
            row, result = current.row(key), current.result(key)
            uid, fid = ids(desc, row, row["content_id"], "")
            facts = dict(result["facts"], understanding_id=uid,
                         fields=snapshot.read(ROOT / "docs/examples/understanding_v1.json"))
            facts.pop("asr_segments")
            results.append((row, dict(result, facts=facts, feature_id=fid)))
        part = legacy / "part-000000"
        snapshot.write_part(part, records.digest(base), results)
        snapshot.save(legacy / "manifest.json", dict(base, version=records.digest(base),
                                                    parts=[records.sha(part / "manifest.json")]))
        self.assertEqual(snapshot.verify(legacy)["rows"], 2)
        report, _ = self.plan(legacy, "base", legacy)
        self.assertEqual(report["states"], {"stale": 2})
        evaluate(legacy, legacy, self.root / "old-report", selected=["1"])
        with self.assertRaisesRegex(ValueError, "understanding_version"):
            evaluate(legacy, current.root, self.root / "mixed-report", selected=["1"])

    def test_read_old_snapshot_and_reuse_without_cache(self):
        work = self.execute("v2")
        store = Store(work)
        legacy = self.root / "legacy"
        legacy.mkdir()
        fields = ("input_sha", "input_rows", "part_rows", "feature_spec", "dims",
                  "embedding_version", "understanding_version")
        m = {k: store.manifest[k] for k in fields}
        version = records.digest(m)
        part = legacy / "part-000000"
        snapshot.write_part(part, version, [(store.row(k), store.result(k)) for k in store.index])
        snapshot.save(legacy / "manifest.json", dict(m, version=version, parts=[records.sha(part / "manifest.json")]))
        self.assertEqual(snapshot.verify(legacy)["rows"], 2)
        self.assertEqual(Store(legacy).version, store.version)
        self.downloads.clear()
        report, opts = self.plan(legacy, "base", legacy, "missing")
        self.assertEqual(report["states"], {"ready": 2})
        new = self.execute("copied", path=legacy, **opts)
        self.assertFalse(self.downloads)
        evaluate(legacy, new, self.root / "report", selected=["1"])
        self.assertEqual(snapshot.read(self.root / "report/manifest.json")["feature_version"], store.version)
        self.assertEqual(FeatureReader({"base": legacy}).get(7, 1, 1)["base"]["status"], "ready")

    def test_no_revoked_and_wrong_domain(self):
        self.write(asset(1, revoked=True))
        with self.assertRaisesRegex(ValueError, "撤权"):
            self.execute("forbidden")
        self.write(asset(1))
        store = Store(self.execute("valid"))
        key = next(iter(store.index))
        item = store.facts(key)
        with self.assertRaisesRegex(ValueError, "输入摘要"):
            snapshot.check_features(store.manifest, set(), [dict(store.row(key), scope_id="other")], [item])
        from tools.demo_snapshot import record, write
        legacy = self.root / "revoked"
        write(legacy, [record("1", revoked=True)])
        self.assertEqual(FeatureReader({"base": legacy}).get(7, 1, 1)["base"], {"status": "forbidden"})

    def test_task_prompt_retry_and_validation(self):
        cfg = configure(self.cfg, VL)
        fake_inputs = type("Inputs", (dict,), {"input_ids": np.zeros((1, 1))})()
        engine = Mock()
        engine.generate.return_value = np.zeros((1, 4))
        proc = Mock()
        proc.batch_decode.side_effect = [['{"other":1}'], ['{"label":"success"}']]
        with patch.multiple(models, create=True, config=cfg, job="vl", model=engine, processor=proc,
                            torch=SimpleNamespace(inference_mode=nullcontext)), \
                patch("xwsem.models._inputs", return_value=fake_inputs) as inputs:
            fields, attempts = models._infer("sample.npy", 2, {"script": None})
            self.assertEqual(fields, {"label": "success"})
            self.assertEqual(attempts, [3, 3])
            self.assertIn(VL["retry_prompt"], inputs.call_args.args[0][0])
            self.assertNotIn("18 个键", inputs.call_args.args[0][0])

    def test_specialty_remote_restore_and_publish(self):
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

        with patch("xwsem.snapshot.cos_client", return_value=Remote()), \
                patch.dict("os.environ", XWSEM_OUTPUT_BUCKET="test", XWSEM_READBACK="cos"), \
                patch.dict(sys.modules, {"qcloud_cos.cos_exception": SimpleNamespace(CosServiceError=Missing)}):
            task = dict(VL, inputs=[])
            first = self.execute("first", task, stage_prefix="stage")
            self.downloads.clear()
            other = self.execute("other", task, stage_prefix="stage")
            self.assertFalse(self.downloads)
            self.assertEqual(Store(first).snapshot_id, Store(other).snapshot_id)
            snapshot.publish(other / "snapshot", "published")
            self.assertEqual(len(objects), 9)
            self.assertFalse(any(k.endswith(".npy") for k in objects))
            self.assertTrue(list(objects)[-1].endswith("manifest.json"))
