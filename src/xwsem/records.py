"""读取 history-manifest.sql 中 Q2、Q3 的 JSONL 输出。"""
import hashlib
import json
import math
from collections import Counter
from pathlib import Path

from .embedding.builder import DIMS
from .features.identity import business_key, valid_sha
from .finished_range import FinishedRange


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def digest(obj):
    return hashlib.sha256(encode(obj).encode()).hexdigest()


def sha(path):
    with Path(path).open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def rows(path):
    with Path(path).open(encoding="utf-8") as src:
        for line_no, line in enumerate(src, 1):
            row = json.loads(line)
            yield validate_row(row, line_no)


def validate_row(row, line_no):
    if row.get("kind") not in {"finished", "segment", "archive"}:
        raise ValueError(f"清单第 {line_no} 行素材类型无效")
    for key in ("asset_id", "album_id", "version"):
        if type(row.get(key)) not in (str, int) or not str(row[key]).strip():
            raise ValueError(f"清单第 {line_no} 行 {key} 缺失或有精度风险")
        row[key] = str(row[key])
    if "content_id" in row and not valid_sha(row["content_id"]):
        raise ValueError(f"清单第 {line_no} 行 content_id 无效")
    if "scope_id" in row and type(row["scope_id"]) not in (str, int):
        raise ValueError(f"清单第 {line_no} 行 scope_id 无效")
    if row.get("deleted") or row.get("revoked") or row.get("file_type") not in {"video", "", None}:
        raise ValueError(f"清单第 {line_no} 行包含撤权、删除或非视频记录")
    if row["kind"] == "segment" and not row.get("file_type") and row.get("segment_type") not in (0, 1, 4):
        raise ValueError(f"清单第 {line_no} 行物料类型不明")
    return row


def script(row, seconds):
    """保守复用 xwmis 的 []SentenceSegment。无版本证据的归档片重新转写。"""
    if row.get("asr_status") != 1 or row["kind"] == "archive":
        return ""
    if row.get("asr_source_md5") and row["asr_source_md5"] != row.get("file_md5"):
        return ""
    # 复用已绑定的音频时检查 xwmis FinishedVideo.AudioIdentity。
    if row.get("audio_source_md5"):
        identity = (row.get("file_md5") or "").strip() or hashlib.sha256(
            f"{row['version']}:{row['file_pid']}".encode()).hexdigest()
        if row["audio_source_md5"] != identity:
            return ""
    raw = row.get("asr_result")
    try:
        parts = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(parts, list):
            return ""
        last = -1
        words = []
        for item in parts:
            start, end = float(item["start_time"]), float(item["end_time"])
            if not (0 <= start < end <= seconds + 1 and start >= last and math.isfinite(end)):
                return ""
            if not isinstance(item["text"], str):
                return ""
            last = start
            words.append(item["text"].strip())
        return " ".join(filter(bool, words))
    except (KeyError, TypeError, ValueError, OverflowError):
        return ""


def inspect(path, *, dates=FinishedRange()):
    counts, seen = Counter(), set()
    for r in rows(path):
        if not dates.includes(r):
            counts["skipped_by_date"] += 1
            continue
        identity = business_key(r)
        if identity in seen:
            raise ValueError("清单包含重复的业务版本")
        seen.add(identity)
        counts["total"] += 1
        counts[r["kind"]] += 1
        seconds = int(r.get("duration_ms") or 0) / 1000
        counts["duration_ms"] += int(r.get("duration_ms") or 0)
        counts["asr_candidates"] += bool(script(r, seconds))
        counts["missing_key"] += not r.get("file_pid")
        counts["missing_md5"] += not r.get("file_md5")
    if not counts["total"]:
        if counts["skipped_by_date"]:
            raise ValueError(f"{dates}，清单 {counts['skipped_by_date']} 条均在范围外")
        raise ValueError("清单为空")
    return dict(counts, **dates.fields())
