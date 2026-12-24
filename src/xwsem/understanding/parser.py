"""模型响应中只允许一个完整对象，可带一层 Markdown 代码围栏。"""
import json

from .validator import validate


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate_field")
    return dict(pairs)


def parse(raw, validator=validate):
    lines = raw.strip().splitlines()
    if len(lines) >= 3 and lines[0].lower() in {"```", "```json"} and lines[-1] == "```":
        raw = "\n".join(lines[1:-1])
    return validator(json.loads(raw, object_pairs_hook=_unique))
