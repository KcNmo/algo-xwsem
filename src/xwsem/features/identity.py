"""业务身份负责关联，实测内容和实际输入决定能否共享计算。"""
import re


def business_key(row):
    fields = ("scope_id", "kind", "album_id", "asset_id", "version")
    return tuple(str(row.get(k, "")) for k in fields)


def domain(row):
    return str(row.get("scope_id", "")), str(row["album_id"])


def valid_sha(value):
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{64}", value))


def clean(row):
    return {k: v for k, v in row.items() if k not in
            {"_part", "part_id", "_seconds", "_audio", "pos", "missing", "feature_id", "stage", "error", "asr_result", "audio_file_pid"}}


def dependency(facts, paths):
    """显式选择基础字段。缺失路径是配置或版本错误，合法的 null 保留。"""
    values = {}
    for path in paths:
        value = facts
        for name in path.split("."):
            if not isinstance(value, dict) or name not in value:
                raise ValueError(f"上游缺少声明字段 {path}")
            value = value[name]
        values[path] = value
    return values
