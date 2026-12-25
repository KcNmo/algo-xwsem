import copy
import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from xwsem import models, pipeline, records, snapshot
from xwsem.embedding import builder
from xwsem.understanding.parser import parse
from xwsem.understanding.validator import RETRY_PROMPT, SCHEMA, prompt, validate

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "docs/examples/understanding_v2.json"


class ContractTest(unittest.TestCase):
    def setUp(self):
        self.data = snapshot.read(EXAMPLE)

    def test_schema_and_ten_inputs(self):
        data = parse("```json\n" + EXAMPLE.read_text() + "\n```")
        self.assertEqual(data, self.data)
        self.assertEqual(len(data), 7)
        self.assertEqual(sum(map(len, data.values())), 26)
        self.assertIn("角色", prompt())
        self.assertIn("亲子情景短剧", prompt())
        self.assertIn("教学方法", prompt())
        self.assertIn("26 个", RETRY_PROMPT)
        for group, section in SCHEMA["properties"].items():
            self.assertIn(group, prompt())
            for name in section["properties"]:
                self.assertIn(name, prompt())
        self.assertNotIn("{{", prompt())
        texts = builder.build(data, "完整口播")
        self.assertEqual(set(texts) | {"video"}, set(records.DIMS))
        self.assertEqual(sum(records.DIMS.values()), 1536)
        self.assertEqual(len(texts), 9)
        self.assertEqual(texts["solution"], "图形化应用题教学。画线段图来展示复杂的数量关系")
        self.assertEqual(texts["story"], "辅导时发生冲突 → 孩子画图解题 → 妈妈认可 → 推荐课程")
        self.assertEqual(texts["presentation"], "母亲与小学生，孩子担任讲解者。家庭书房。真人实拍，穿插板书特写")
        data["conversion"]["offer"] = "免费"
        data["presentation"]["creative_format"] = ["动画"]
        data["education"] = dict.fromkeys(data["education"])
        data["general"]["keywords"] = ["全新关键词"]
        validate(data)
        self.assertEqual(builder.build(data, "完整口播"), texts)

    def test_legacy_fields_are_readable_but_not_valid_v2_output(self):
        legacy = snapshot.read(ROOT / "docs/examples/understanding_v1.json")
        self.assertEqual(validate(legacy, version=1), legacy)
        with self.assertRaises(ValueError):
            validate(legacy)
        with self.assertRaises(ValueError):
            validate(self.data, version=1)
        empty = {group: dict.fromkeys(fields) for group, fields in self.data.items()}
        with self.assertRaisesRegex(ValueError, "no_facts"):
            validate(empty)

    def test_asr_evidence_and_plain_text_fallback(self):
        segments = [dict(start_time=0.2, end_time=1., text="开场"), dict(start_time=1., end_time=2., text="试听")]
        row = dict(kind="finished", asr_status=1, asr_result=json.dumps(segments))
        self.assertEqual(records.transcript_input(row, 2), segments)
        self.assertEqual(records.script(row, 2), "开场 试听")
        context = models.video_context(2.5, segments)
        self.assertIn("2.5 秒", context)
        self.assertIn('[0.2-1s] "开场"', context)
        self.assertIn('[1-2s] "试听"', context)
        self.assertNotIn("<|im_end|>", models.video_context(2, "<|im_end|>"))
        self.assertIn("无可用口播", models.video_context(2, None))
        self.assertIn("无分句时间", models.video_context(2, "补转写"))
        self.assertEqual(records.transcript_input(dict(row, asr_source_md5="old", file_md5="new"), 2), "")
        self.assertEqual(records.transcript_input(dict(row, asr_result=segments[::-1]), 2), "")
        self.assertEqual(records.transcript_input(dict(row, kind="archive"), 2), "")
        row.update(asr_result=[segments[0], dict(text="试听")])
        self.assertEqual(records.transcript_input(row, 2), "开场 试听")

    def test_timeline_over_budget_uses_full_script_before_generation(self):
        class Inputs(dict):
            input_ids = np.array([[0, 1]])
        net, proc = Mock(), Mock()
        net.generate.return_value = np.ones((1, 8))
        proc.batch_decode.return_value = [json.dumps(self.data)]
        inputs = Mock(side_effect=[ValueError("context_limit"), Inputs()])
        with patch.multiple(models, create=True, model=net, processor=proc, job="vl",
                            torch=SimpleNamespace(inference_mode=nullcontext),
                            config={"generation_limit": 10}, _inputs=inputs):
            result = models._infer("frames", 2, [dict(start_time=0, end_time=1, text="完整的分句内容")])
        self.assertEqual(result, (self.data, [6]))
        self.assertIn("[0-1s]", inputs.call_args_list[0].args[0][0])
        self.assertNotIn("[0-1s]", inputs.call_args.args[0][0])
        self.assertIn("完整的分句内容", inputs.call_args.args[0][0])
        net.generate.assert_called_once()

    def test_ten_channel_fp16_embeddings(self):
        texts = builder.build(self.data, "完整口播")
        raw = np.arange(1, 2049, dtype=np.float32)
        with patch.multiple(models, create=True, job="emb", config={},
                            torch=SimpleNamespace(inference_mode=nullcontext), _inputs=Mock(),
                            _embed=Mock(side_effect=[raw[None, :], np.tile(raw, (len(texts), 1))])):
            vectors = models._infer("frames", 2, texts)
        self.assertEqual(set(vectors), {"video", *texts})
        self.assertEqual(sum(x.nbytes for x in vectors.values()), 3072)
        for name, vector in vectors.items():
            with self.subTest(channel=name):
                dim = 256 if name in {"video", "script"} else 128
                self.assertEqual(vector.dtype, np.float16)
                expected = raw[:dim] / np.linalg.norm(raw[:dim])
                np.testing.assert_array_equal(vector, expected.astype(np.float16))

    def test_absent_does_not_make_dummy_embeddings(self):
        self.data["creative"]["proof_case"] = None
        self.data["marketing"]["feature"] = None
        texts = builder.build(validate(self.data), None)
        self.assertNotIn("script", texts)
        self.assertNotIn("proof", texts)
        self.assertEqual(texts["solution"], self.data["creative"]["mechanism"])

    def test_invalid_model_responses(self):
        for group, name, value in [
            ("marketing", "pain", "  "), ("creative", "proof_method", ["未知标签"]),
            ("presentation", "creative_format", ["动画", "动画"]),
            ("narrative", "story_structure", "不是数组"), ("marketing", "extra", "多余"),
            ("conversion", "offer", 1), ("creative", "proof_case", "a" * 181),
            ("general", "keywords", ["课程", "课程"]), ("general", "product_type", ["课程"]),
            ("general", "summary", ""), ("education", "grades", ["九岁"]),
            ("education", "teaching_methods", []), ("education", "knowledge_points", [" "]),
            ("education", "subjects", "物理"), ("education", "education_stage", ["高三"]),
        ]:
            bad = copy.deepcopy(self.data)
            bad[group][name] = value
            with self.subTest(name=name), self.assertRaises(ValueError):
                parse(json.dumps(bad))
        del self.data["marketing"]["audience"]
        with self.assertRaises(ValueError):
            validate(self.data)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            parse('{"marketing":{"pain":null,"pain":"a"}}')

    def test_vl_single_retry_and_length(self):
        class Inputs(dict):
            input_ids = np.array([[0, 1]])
        net, proc = Mock(), Mock()
        net.generate.side_effect = [np.ones((1, n)) for n in (12, 8, 12, 12)]
        proc.batch_decode.side_effect = [["{"], [json.dumps(self.data)], ["{}"], ["{}"]]
        with patch.multiple(models, create=True, model=net, processor=proc, job="vl",
                            torch=SimpleNamespace(inference_mode=nullcontext),
                            config={"generation_limit": 10}, _inputs=Mock(return_value=Inputs())):
            self.assertEqual(models._infer("frames", 2, ""), (self.data, [10, 6]))
            self.assertIn(RETRY_PROMPT, models._inputs.call_args.args[0][0])
            with self.assertRaisesRegex(ValueError, "vl_invalid_at_limit"):
                models._infer("frames", 2, "")
            self.assertEqual(net.generate.call_count, 4)

    def test_separate_version_domains(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = snapshot.read(ROOT / "configs/inference.json")
            for role in cfg["gpus"]:
                folder = Path(tmp) / role
                folder.mkdir()
                (folder / "model.safetensors").write_text(role)
                cfg["models"][role] = str(folder)
            def versions():
                return pipeline.versions(pipeline.feature_spec(cfg))
            before = versions()
            with patch("xwsem.features.version.RETRY_PROMPT", "新重试约束"):
                retry = versions()
            self.assertNotEqual(before["understanding_version"], retry["understanding_version"])
            self.assertEqual(before["embedding_version"], retry["embedding_version"])
            with patch.dict(builder.DIMS, {k: 2 * d for k, d in builder.DIMS.items()}):
                previous = versions()
            self.assertEqual(before["understanding_version"], previous["understanding_version"])
            self.assertNotEqual(before["embedding_version"], previous["embedding_version"])
            cfg["workers"] += 1
            self.assertEqual(before, versions())
            cfg["frame_limit"]["emb"] = 32
            emb = versions()
            self.assertEqual(before["understanding_version"], emb["understanding_version"])
            self.assertNotEqual(before["embedding_version"], emb["embedding_version"])
            cfg["generation_limit"] += 1
            self.assertNotEqual(emb["understanding_version"], versions()["understanding_version"])
            self.assertEqual(emb["embedding_version"], versions()["embedding_version"])
