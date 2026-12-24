"""授权 COS 或本地镜像，临时文件只在单条任务生命周期内使用。"""
import hashlib
import json
import math
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import numpy as np

from .storage import cos_client, settings
from .storage_config import origin


def object_key(raw):
    key = raw.removeprefix("/")
    if (any(s in ("", ".", "..") for s in key.split("/")) or "://" in key
            or any(ord(c) < 32 or c in "\\?#" for c in key)):
        raise ValueError("invalid_object_key")
    return key


def public_url(cfg, locator):
    """只接受配置桶的 Key 或允许列表中的无签名地址。"""
    if not cfg["isPublic"]:
        raise ValueError("原片桶未明确配置 isPublic=true")
    base = cfg["origin"]
    if "://" in locator:
        if any(ord(c) < 33 or c in "\\?#" for c in locator):
            raise ValueError("invalid_media_url")
        url = urlsplit(locator)
        base = origin(f"{url.scheme}://{url.netloc}")
        if base not in cfg["origins"]:
            raise ValueError("media_origin_not_allowed")
        locator = unquote(url.path, errors="strict")
    return base + "/" + quote(object_key(locator), safe="/")


class Media:
    def __init__(self, local_root, limit):
        self.root = Path(local_root).resolve() if local_root else None
        self.limit = limit
        cfg = None if self.root else settings()
        self.public = cfg["cos"] if cfg and cfg["cos"]["downloadMode"] == "public" else None
        self.client = None if self.root or self.public else cos_client(cfg=cfg)
        self.bucket = None if self.root else cfg["cos"]["bucket"]

    def fetch(self, row, dest):
        expected_size = int(row.get("file_size") or 0)
        if expected_size > self.limit:
            raise ValueError("size_limit")
        if self.public:
            return self._fetch_public(row, dest, expected_size)
        key = object_key(row["file_pid"])
        if self.root:
            path = (self.root / key).resolve()
            if not path.is_relative_to(self.root):
                raise ValueError("invalid_media_path")
            stream = path.open("rb")
            length = path.stat().st_size
        else:
            for attempt in range(3):
                try:
                    body = self.client.get_object(Bucket=self.bucket, Key=key)["Body"]
                    break
                except Exception:
                    if attempt == 2:
                        raise
                    time.sleep(2 ** attempt)
            stream = body.get_raw_stream()
            length = len(body)
        with stream:
            return self._write(iter(lambda: stream.read(1 << 20), b""), dest, row, length, expected_size)

    def _fetch_public(self, row, dest, expected_size):
        import httpx
        url = public_url(self.public, row["file_pid"])
        try:
            with httpx.stream("GET", url, timeout=self.public["timeout_s"], trust_env=False,
                              follow_redirects=False, headers={"Accept-Encoding": "identity"}) as response:
                if response.status_code != 200:
                    raise ValueError(f"public_cos_http_{response.status_code}")
                length = int(response.headers.get("Content-Length", 0))
                return self._write(response.iter_raw(1 << 20), dest, row, length, expected_size)
        except httpx.HTTPError as exc:
            raise OSError(f"public_cos_{type(exc).__name__}") from None

    def _write(self, chunks, dest, row, length, expected_size):
        if length > self.limit:
            raise ValueError("size_limit")
        sha, md5, size = hashlib.sha256(), hashlib.md5(usedforsecurity=False), 0
        with dest.open("wb") as dst:
            for chunk in chunks:
                size += len(chunk)
                if size > self.limit:
                    raise ValueError("size_limit")
                sha.update(chunk)
                md5.update(chunk)
                dst.write(chunk)
        if not size or (length and length != size) or (expected_size and expected_size != size):
            raise ValueError("size_mismatch")
        expected_md5 = (row.get("file_md5") or "").strip().lower()
        if re.fullmatch("[a-f0-9]{32}", expected_md5) and md5.hexdigest() != expected_md5:
            raise ValueError("md5_mismatch")
        return sha.hexdigest(), size


def probe(path, max_seconds):
    raw = subprocess.check_output(["ffprobe", "-v", "error", "-protocol_whitelist", "file",
                                   "-show_streams", "-show_format", "-of", "json", str(path)],
                                  timeout=60, stderr=subprocess.PIPE)
    info = json.loads(raw)
    streams = info["streams"]
    video = next((s for s in streams if s["codec_type"] == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    if not video:
        raise ValueError("no_video")
    seconds = float(video.get("duration") or info["format"]["duration"])
    if not 0 < seconds <= max_seconds:
        raise ValueError("duration_limit")
    w, h = video["width"], video["height"]
    if any(side.get("rotation", 0) % 180 for side in video.get("side_data_list", [])):
        w, h = h, w
    return dict(seconds=seconds, width=w, height=h, index=video["index"],
                audio=any(s["codec_type"] == "audio" for s in streams))


def ffmpeg(path, *args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist",
                    "file", "-threads", "2", "-filter_threads", "1", "-i", str(path), *args],
                   stderr=subprocess.PIPE, timeout=1200, check=True)


def sample(path, info, cfg, dest):
    """解码一次，保存有界 RGB 帧供两个 GPU 进程按路径读取。"""
    w, h = info["width"], info["height"]
    scale = cfg["long_edge"] / max(w, h)
    w, h = (max(32, round(edge * scale / 32) * 32) for edge in (w, h))
    n = min(max(cfg["frame_limit"].values()), max(2, math.ceil(info["seconds"] * cfg["fps"])))
    rate = n / info["seconds"]
    raw = dest.with_suffix(".rgb")
    ffmpeg(path, "-map", f"0:{info['index']}", "-an", "-vf",
           f"setpts=PTS-STARTPTS,fps={rate:.9f}:round=up,scale={w}:{h}",
           "-frames:v", str(n), "-pix_fmt", "rgb24", "-f", "rawvideo", str(raw))
    frames = np.fromfile(raw, dtype=np.uint8).reshape(-1, h, w, 3)
    if len(frames) < max(1, n - 1):
        raise ValueError("incomplete_video")
    np.save(dest, frames, allow_pickle=False)
    raw.unlink()
    return len(frames)


def audio(path, dest, max_seconds):
    ffmpeg(path, "-map", "0:a:0", "-vn", "-ar", "16000", "-ac", "1", "-t",
           str(max_seconds), "-c:a", "pcm_s16le", str(dest))
