"""只解释已入选的历史素材。字段重合不改变相似分、排名、覆盖率或计数。"""
import unicodedata

import numpy as np

# 固定列顺序，技术明细、业务表和按 ID 查询使用同一对照素材。
VERSION = 1
ATTRIBUTES = {
    "product_type": "产品形态", "education_stage": "学段", "grades": "年级",
    "subjects": "学科", "knowledge_points": "知识点", "teaching_methods": "教学方法",
    "keywords": "关键词",
}
STATUS = {"same": "相同", "partial": "部分重合", "different": "不同", "unknown": "信息不足"}
NEW_TYPES = ("同知识点不同创意候选", "同教学方法不同案例候选", "同痛点不同解决方案候选", "跨学科创意复用候选")
CASE_ALIAS = "同案例不同讲解候选"


def attributes(fields):
    general, education = fields.get("general") or {}, fields.get("education") or {}
    return {key: (general if key in ("product_type", "keywords") else education).get(key)
            for key in ATTRIBUTES}


def model_summary(fields):
    return (fields.get("general") or {}).get("summary") or None


def normalized(value):
    values = value if isinstance(value, list) else [value]
    result = {}
    for item in values:
        if not item:
            continue
        key = " ".join(unicodedata.normalize("NFKC", item).casefold().split())
        if key and key != "其他":
            result.setdefault(key, item)
    return result


def compare_attributes(query, history):
    a, b = attributes(query), attributes(history)
    result = {}
    for key in ATTRIBUTES:
        left, right = normalized(a[key]), normalized(b[key])
        shared = [left[k] for k in left if k in right]
        status = ("unknown" if not left or not right else "same" if left.keys() == right.keys()
                  else "partial" if shared else "different")
        result[key] = dict(status=status, shared=shared)
    return result


def has_education(fields):
    return any(normalized(value) for value in (fields.get("education") or {}).values())


def channel_score(match, rules, name):
    value = match["cosine"][name]
    if value is None:
        return None
    x, y = zip(*rules["calibration"][name])
    return float(np.interp(value, x, y) * 100)


def explain(query, match, rules):
    """按同一对素材的已有标定值判定。各榜单可能共用一个 match。"""
    if "education_comparison" in match:
        return
    history = match["fields"]
    attrs = compare_attributes(query, history)
    match["education_comparison"] = attrs
    labels = match["education_labels"] = []
    if match["same_file"] or not (has_education(query) and has_education(history)):
        return
    thresholds = rules["thresholds"]
    creative = match["scores"]["creative"]
    proof, pain, solution = (channel_score(match, rules, k) for k in ("proof", "pain", "solution"))
    if attrs["knowledge_points"]["shared"] and creative is not None and creative < thresholds["low"]:
        labels.append("同知识点不同创意候选")
    if attrs["teaching_methods"]["shared"] and proof is not None and proof < thresholds["low"]:
        labels.append("同教学方法不同案例候选")
    if "同案例不同话术候选" in match["labels"]:
        labels.append(CASE_ALIAS)
    if pain is not None and pain >= thresholds["marketing"] and solution is not None and solution < thresholds["low"]:
        labels.append("同痛点不同解决方案候选")
    if attrs["subjects"]["status"] == "different" and creative is not None and creative >= thresholds["creative"]:
        labels.append("跨学科创意复用候选")
    # 综合标签保留原来的案例标签，教育视角给它换名，避免同一依据重复展示。
    match["labels"].extend(k for k in labels if k != CASE_ALIAS)


def reference(item):
    mode = "same_file" if item["metrics"]["same_file"]["high_ids"] else item["primary_mode"]
    return next(iter(item["matches"][mode]), None)


def enrich(item, rules):
    for group in item["matches"].values():
        for match in group:
            explain(item["query_fields"], match, rules)
    ref = reference(item)
    item["labels"] = ref["labels"] if ref else []
    item["education_labels"] = ref["education_labels"] if ref else []
    item["education_version"] = VERSION


def comparison_rows(fields, ref):
    old = ref["fields"] if ref else {}
    comparison = ref.get("education_comparison") if ref else None
    comparison = comparison or compare_attributes(fields, old)
    current, history = attributes(fields), attributes(old)
    return [dict(key=k, name=name, current=current[k], old=history[k], **comparison[k])
            for k, name in ATTRIBUTES.items()]
