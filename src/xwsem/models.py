"""推理进程只看见一张物理卡。不下载权重，不调用在线模型。"""
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from queue import Queue

import numpy as np

from .embedding.builder import CONFIG, DIMS
from .features.spec import validate_output
from .records import encode, script_text
from .understanding.parser import parse
from .understanding.validator import RETRY_PROMPT, prompt

PROMPT = prompt()
INSTRUCTION = CONFIG["instruction"]


def prepare_frames(path, limit, seconds):
    frames = np.load(path, mmap_mode="r", allow_pickle=False)
    count = min(limit, len(frames))
    # 用偶数帧配合 Qwen3-VL 的时间维合并。仅单帧时复制一次。
    count = max(2, count - count % 2)
    positions = np.rint(np.linspace(0, len(frames) - 1, count)).astype(int)
    metadata = dict(total_num_frames=len(frames), fps=len(frames) / seconds,
                    frames_indices=positions.tolist(), duration=seconds)
    return frames[positions], metadata


def short_vector(vector, dim):
    x = np.asarray(vector[:dim], dtype=np.float32)
    norm = np.linalg.norm(x)
    if x.shape != (dim,) or not np.isfinite(norm) or norm < 1e-8:
        raise ValueError("invalid_vector")
    return (x / norm).astype(np.float16)


def _start(gpu, role, cfg):
    global model, processor, torch, config, job
    os.environ.update(CUDA_VISIBLE_DEVICES=str(gpu), HF_HUB_OFFLINE="1",
                      TOKENIZERS_PARALLELISM="false", OMP_NUM_THREADS="1")
    import torch
    torch.set_num_threads(1)
    torch.cuda.set_device(0)
    job, config = role, cfg
    path = str(Path(cfg["models"][role]).resolve(strict=True))
    if role == "asr":
        from qwen_asr import Qwen3ASRModel
        model = Qwen3ASRModel.from_pretrained(path, dtype=torch.bfloat16, device_map="cuda:0",
                                              max_inference_batch_size=1, max_new_tokens=2048)
    else:
        from transformers import AutoProcessor, Qwen3VLForConditionalGeneration
        processor = AutoProcessor.from_pretrained(path, local_files_only=True)
        loaded, info = Qwen3VLForConditionalGeneration.from_pretrained(
            path, dtype=torch.bfloat16, attn_implementation="sdpa", device_map={"": 0},
            output_loading_info=True, local_files_only=True)
        # Embedding 检查点可不带生成头。
        missing = set(info["missing_keys"]) - ({"lm_head.weight"} if role == "emb" else set())
        if missing or info["mismatched_keys"] or info["error_msgs"]:
            raise RuntimeError("模型检查点与预期不符")
        model = (loaded.model if role == "emb" else loaded).eval()


def _inputs(texts, path=None, seconds=None):
    instruction = config.get("task", {}).get("prompt", PROMPT) if job == "vl" else INSTRUCTION
    dialogs = []
    for text in texts:
        user = [{"type": "video"}] if path else []
        if text:
            user.append({"type": "text", "text": text})
        dialogs.append([{"role": "system", "content": instruction},
                        {"role": "user", "content": user}])
    prompts = processor.apply_chat_template(dialogs, tokenize=False, add_generation_prompt=True)
    args = {}
    if path:
        frames, metadata = prepare_frames(path, config["frame_limit"][job], seconds)
        args = dict(videos=[frames], video_metadata=[metadata], do_sample_frames=False,
                    do_resize=False)
    inputs = processor(text=prompts, padding=True, return_tensors="pt", **args)
    if inputs.input_ids.size(1) > config["input_limit"]:
        raise ValueError("context_limit")
    if path and "pixel_values_videos" not in inputs:
        raise ValueError("missing_video_tensor")
    return inputs.to(model.device)


def _embed(inputs):
    states = model(**inputs, use_cache=False).last_hidden_state
    mask = inputs["attention_mask"]
    idx = mask.shape[1] - mask.flip(1).long().argmax(1) - 1
    return states[torch.arange(len(states), device=states.device), idx].float().cpu().numpy()


def video_context(seconds, transcript):
    """仅向基础模型提供时长和内容证据。没有有效分句时不得推测口播时间。"""
    if isinstance(transcript, list):
        lines = [f'[{p["start_time"]:g}-{p["end_time"]:g}s] {encode(p["text"])}' for p in transcript]
        speech = "口播分句（秒）\n" + "\n".join(lines)
    elif transcript:
        speech = "完整口播（无分句时间）\n" + encode(transcript)
    else:
        speech = "无可用口播。只依据画面及可辨认的文字。"
    # 不让转写中的特殊标记改变对话边界或引入额外的视觉占位符。
    return f"素材时长 {seconds:g} 秒\n" + speech.replace("<|", "\\u003c|")


def _infer(*args):
    with torch.inference_mode():
        if job == "asr":
            return model.transcribe(audio=str(args[0]), language=None)[0].text.strip()
        path, seconds, payload = args
        if job == "vl":
            task = config.get("task", {"engine": "base"})
            base = task["engine"] == "base"
            context = video_context(seconds, payload) if base else "上游字段 " + encode(payload)
            timed = base and isinstance(payload, list)
            lengths = []
            for attempt in range(2):
                retry = "\n" + task.get("retry_prompt", RETRY_PROMPT) if attempt else ""
                try:
                    inputs = _inputs([context + retry], path, seconds)
                except ValueError as exc:
                    if not timed or str(exc) != "context_limit":
                        raise
                    # 仅重做输入编码，不增加模型生成次数，不截断口播或牺牲视频帧。
                    timed = False
                    context = video_context(seconds, script_text(payload))
                    inputs = _inputs([context + retry], path, seconds)
                output = model.generate(**inputs, do_sample=False, max_new_tokens=config["generation_limit"])
                lengths.append(output.shape[1] - inputs.input_ids.shape[1])
                raw = processor.batch_decode(output[:, inputs.input_ids.shape[1]:],
                                             skip_special_tokens=True)[0]
                del inputs, output
                try:
                    return parse(raw, lambda obj: validate_output(task, obj)), lengths
                except (TypeError, ValueError):
                    if attempt:
                        reason = "vl_invalid_at_limit" if lengths[-1] >= config["generation_limit"] else "vl_invalid"
                        raise ValueError(reason) from None
        dims = config.get("dims", DIMS)
        video = _embed(_inputs([""], path, seconds))[0]
        result = {"video": short_vector(video, dims["video"])}
        names = [name for name in dims if payload.get(name)]
        if names:
            texts = _embed(_inputs([payload[k] for k in names]))
            for key, x in zip(names, texts, strict=True):
                result[key] = short_vector(x, dims[key])
        return result


def _ready():
    return dict(role=job, gpu=os.environ["CUDA_VISIBLE_DEVICES"],
                name=torch.cuda.get_device_name(), free_mb=torch.cuda.mem_get_info()[0] >> 20)


class Workers(ExitStack):
    """每卡常驻一个独立进程，调用者只传文件路径与文本。"""
    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg
        self.queues = {}

    def __enter__(self):
        ctx = multiprocessing.get_context("spawn")
        try:
            started = []
            for role, devices in self.cfg["gpus"].items():
                q = self.queues[role] = Queue()
                for gpu in devices:
                    pool = self.enter_context(ProcessPoolExecutor(
                        max_workers=1, mp_context=ctx, initializer=_start,
                        initargs=(gpu, role, self.cfg)))
                    started.append(pool.submit(_ready))
                    q.put(pool)
            for task in started:
                print(encode(task.result()), flush=True)
            return self
        except BaseException:
            self.close()
            raise

    def call(self, role, *args):
        if not self.cfg["gpus"][role]:
            raise RuntimeError("missing_worker")
        q = self.queues[role]
        pool = q.get()
        try:
            return pool.submit(_infer, *args).result()
        finally:
            q.put(pool)
