"""只拼接有内容的子项，按原顺序保留叙事，不把标签或 null 编码成向量。"""
import json

from ..resources import ROOT

CONFIG = json.loads((ROOT / "configs/embedding.json").read_text(encoding="utf-8"))
DIMS = CONFIG["dimensions"]
if (set(CONFIG["sources"]) != set(DIMS) - {"script", "video"}
        or not all(type(d) is int and 64 <= d <= 2048 for d in DIMS.values())):
    raise ValueError("向量维度与文本构造配置不符")


def build(fields, script, config=CONFIG):
    texts = {"script": script.strip()} if script and script.strip() else {}
    for name, paths in config["sources"].items():
        values = []
        for path in paths:
            group, key = path.split(".")
            value = fields[group][key]
            if isinstance(value, list):
                value = config["sequence_separator"].join(v.strip() for v in value)
            if value and value.strip() not in values:
                values.append(value.strip())
        if values:
            texts[name] = config["field_separator"].join(values)
    return texts
