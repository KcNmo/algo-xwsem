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
from .records import encode
from .understanding.parser import parse
from .understanding.validator import prompt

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


def _infer(*args):
    with torch.inference_mode():
        if job == "asr":
            return model.transcribe(audio=str(args[0]), language=None)[0].text.strip()
        path, seconds, payload = args
        if job == "vl":
            task = config.get("task", {"engine": "base"})
            prompt = ("口播记录 " + encode(payload or None) if task["engine"] == "base"
                      else "上游字段 " + encode(payload))
            lengths = []
            for attempt in range(2):
                inputs = _inputs([prompt], path, seconds)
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
                    prompt += "\n" + task.get(
                        "retry_prompt", "核对五组 18 个键、枚举与数组类型，文本每项限 30 字，无证据保留键并填 null。")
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
