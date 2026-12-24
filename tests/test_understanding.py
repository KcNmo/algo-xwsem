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
from xwsem.understanding.validator import prompt, validate

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "docs/examples/understanding_v1.json"


class ContractTest(unittest.TestCase):
    def setUp(self):
        self.data = snapshot.read(EXAMPLE)

    def test_schema_and_ten_inputs(self):
        data = parse("```json\n" + EXAMPLE.read_text() + "\n```")
        self.assertEqual(data, self.data)
        self.assertEqual(len(data), 5)
        self.assertEqual(sum(map(len, data.values())), 18)
        self.assertIn("角色", prompt())
        self.assertIn("亲子情景短剧", prompt())
        self.assertNotIn("{{", prompt())
        texts = builder.build(data, "完整口播")
        self.assertEqual(set(texts) | {"video"}, set(records.DIMS))
        self.assertEqual(sum(records.DIMS.values()), 3072)
        self.assertEqual(len(texts), 9)
        self.assertEqual(texts["solution"], "图形化应用题教学。画线段图来展示复杂的数量关系")
        self.assertEqual(texts["story"], "辅导时发生冲突 → 孩子画图解题 → 妈妈认可 → 推荐课程")
        self.assertEqual(texts["presentation"], "母亲与小学生，孩子担任讲解者。家庭书房。真人实拍，穿插板书特写")
        data["conversion"]["offer"] = "免费"
        data["presentation"]["creative_format"] = ["动画"]
        self.assertEqual(builder.build(data, "完整口播"), texts)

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
            cfg["workers"] += 1
            self.assertEqual(before, versions())
            cfg["frame_limit"]["emb"] = 32
            emb = versions()
            self.assertEqual(before["understanding_version"], emb["understanding_version"])
            self.assertNotEqual(before["embedding_version"], emb["embedding_version"])
            cfg["generation_limit"] += 1
            self.assertNotEqual(emb["understanding_version"], versions()["understanding_version"])
            self.assertEqual(emb["embedding_version"], versions()["embedding_version"])
