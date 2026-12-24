"""可选，使用本地随机小模型验证 4.57.6 张量输入和池化，不下载权重。"""
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from xwsem import models


@unittest.skipUnless(all(importlib.util.find_spec(x) for x in ("torch", "transformers", "torchvision")),
                     "未安装可选模型依赖")
class ModelTest(unittest.TestCase):
    def test_video_and_text(self):
        import torch
        from transformers import (Qwen2TokenizerFast, Qwen2VLImageProcessor, Qwen3VLProcessor,
                                  Qwen3VLVideoProcessor, Qwen3VLConfig, Qwen3VLForConditionalGeneration)
        from tokenizers import Tokenizer
        from tokenizers.models import WordLevel
        from tokenizers.pre_tokenizers import Whitespace
        tokens = ["<|endoftext|>", "<|vision_start|>", "<|vision_end|>", "<|video_pad|>", "<|image_pad|>"]
        backend = Tokenizer(WordLevel({t: i for i, t in enumerate(tokens)}, unk_token=tokens[0]))
        backend.pre_tokenizer = Whitespace()
        tok = Qwen2TokenizerFast(tokenizer_object=backend, additional_special_tokens=tokens[1:])
        template = ("{% for item in messages[1].content %}{% if item.type == 'video' %}"
                    "<|vision_start|><|video_pad|><|vision_end|>{% else %}{{ item.text }}"
                    "{% endif %}{% endfor %} end")
        proc = Qwen3VLProcessor(Qwen2VLImageProcessor(), tok, Qwen3VLVideoProcessor(), chat_template=template)
        config = Qwen3VLConfig(
            vision_config=dict(depth=1, num_heads=2, hidden_size=32, out_hidden_size=32,
                               intermediate_size=64, deepstack_visual_indexes=[]),
            text_config=dict(vocab_size=32, hidden_size=32, intermediate_size=64, num_hidden_layers=1,
                             num_attention_heads=2, num_key_value_heads=2, head_dim=16,
                             rope_scaling={"rope_type": "default", "mrope_section": [2, 3, 3]}),
            vision_start_token_id=1, vision_end_token_id=2, video_token_id=3, image_token_id=4)
        net = Qwen3VLForConditionalGeneration(config).eval()
        cfg = {"input_limit": 1000, "frame_limit": {"emb": 4, "vl": 4}}
        with tempfile.TemporaryDirectory() as d, torch.inference_mode(), patch.multiple(
                models, create=True, torch=torch, processor=proc, job="emb", config=cfg, model=net.model):
            path = Path(d) / "frames.npy"
            np.save(path, np.ones((6, 64, 96, 3), dtype=np.uint8))
            video = models._inputs([""], path, 6)
            self.assertEqual(video.video_grid_thw.tolist(), [[2, 4, 6]])
            self.assertEqual(models._embed(video).shape, (1, 32))
            texts = models._inputs(["hello", "hello world"])
            self.assertEqual(models._embed(texts).shape, (2, 32))
            models.job, models.model = "vl", net
            inputs = models._inputs(["hello"], path, 6)
            out = net.generate(**inputs, do_sample=False, max_new_tokens=2, pad_token_id=0)
            self.assertGreater(out.shape[1], inputs.input_ids.shape[1])
