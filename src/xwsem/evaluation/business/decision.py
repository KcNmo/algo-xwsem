"""沿用技术报告的主模式和未舍入分级。建议与重复程度分开。"""
from ..education import CASE_ALIAS, NEW_TYPES, explain, reference

LEVELS = {"exact": "完全重复", "high": "高度重复", "partial": "部分重复",
          "low": "相似度较低", "unknown": "信息不足"}
ACTIONS = ("test", "variant", "special", "revise", "skip", "review")
TYPES = ("同脚本重拍候选", "同创意衍生候选", "同模板候选", "同案例不同话术候选",
         "同卖点不同创意候选", "转化策略变化候选", *NEW_TYPES)


def decide(item, rules, config):
    mode = item["primary_mode"]
    stats = item["metrics"][mode]
    match = reference(item)
    if item["metrics"]["same_file"]["high_ids"]:
        return "exact", "skip", ["完全重复"], match
    if not stats["evaluated_ids"]:
        return "unknown", "review", ["暂无法判断"], None

    # 只读与主结论对应的最佳版本。绝不拼接不同分项的最佳历史片。
    # 旧技术报告也可仅靠已保存的字段、余弦和规则重建对比。
    explain(item["query_fields"], match, rules)
    labels = match["labels"]
    if stats["high_ids"]:
        level = "high"
    elif stats["top_score"] >= rules["thresholds"]["review"]:
        level = "partial"
    else:
        level = "low"
    case_alias = CASE_ALIAS in match["education_labels"]
    types = [config["labels"][CASE_ALIAS if case_alias and k == "同案例不同话术候选" else k]
             for k in TYPES if k in labels]
    if level == "high":
        types.insert(0, "高度重复")
    if not types:
        types = ["部分内容相似" if level == "partial" else "历史相似度较低"]

    if mode == "visual_context" or (level == "low" and stats["count_mode"] == "partial"):
        action = "review"
    elif "转化策略变化候选" in labels or "同案例不同话术候选" in labels:
        action = "special"
    elif "同脚本重拍候选" in labels or "同创意衍生候选" in labels:
        action = "variant"
    elif level == "high":
        action = "revise"
    elif "同模板候选" in labels:
        action = "revise"
    elif level == "low" and "高度重复候选" not in labels:
        action = "test"
    else:
        action = "review"
    return level, action, types, match
