"""整片与口播不展示原文。其余对照行保留同一对素材的字段证据。"""
import numpy as np

from ...embedding.builder import build

# 复用各路标定曲线。单路只作原因说明，不重复计入综合分。
DIMENSIONS = (
    ("video", "整片画面", "visual"), ("script", "口播文案", "script"),
    ("creative_idea", "核心创意", "creative"), ("proof", "论证案例", "proof"),
    ("pain", "用户痛点", "marketing"), ("solution", "解决方法", "marketing"),
    ("benefit", "使用收益", "marketing"), ("hook", "开场设计", "narrative"),
    ("story", "剧情顺序", "narrative"), ("presentation", "角色与场景", "presentation"),
)
TAGS = (("creative_format", "表现形式"), ("proof_method", "论证手法"),
        ("hook_type", "开场手法"), ("audience", "目标人群"), ("product", "产品"),
        ("offer", "优惠权益"), ("cta", "行动引导"))


def compare(fields, ref, rules):
    if ref is None:
        return []
    current, history = build(fields, None), build(ref["fields"], None)
    thresholds = rules["thresholds"]
    rows = []
    for key, name, group in DIMENSIONS:
        value = ref["cosine"][key]
        if value is None:
            status = "unknown"
        else:
            x, y = zip(*rules["calibration"][key])
            score = np.interp(value, x, y) * 100
            status = ("similar" if score >= thresholds[group] else
                      "different" if score < thresholds["low"] else "mixed")
        rows.append(dict(key=key, name=name, status=status, current=current.get(key), old=history.get(key)))
    for key, name in TAGS:
        tag = ref["tags"][key]

        def format_value(v):
            return "、".join(v) if isinstance(v, list) else v

        status = {"unknown": "unknown", "same": "same", "different": "check"}[tag["status"]]
        rows.append(dict(key=key, name=name, status=status,
                         current=format_value(tag["query"]), old=format_value(tag["history"])))
    return rows
