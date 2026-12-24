"""沿用技术报告的主模式和未舍入分级。建议与重复程度分开。"""

LEVELS = {"exact": "完全重复", "high": "高度重复", "partial": "部分重复",
          "low": "相似度较低", "unknown": "信息不足"}
ACTIONS = ("test", "variant", "special", "revise", "skip", "review")
TYPES = ("同脚本重拍候选", "同创意衍生候选", "同模板候选", "同案例不同话术候选",
         "同卖点不同创意候选", "转化策略变化候选")


def decide(item, rules, config):
    mode = item["primary_mode"]
    stats = item["metrics"][mode]
    if item["metrics"]["same_file"]["high_ids"]:
        return "exact", "skip", ["完全重复"], item["matches"]["same_file"][0]
    if not stats["evaluated_ids"]:
        return "unknown", "review", ["暂无法判断"], None

    # 只读与主结论对应的最佳版本。绝不拼接不同分项的最佳历史片。
    match = item["matches"][mode][0]
    labels = match["labels"]
    if stats["high_ids"]:
        level = "high"
    elif stats["top_score"] >= rules["thresholds"]["review"]:
        level = "partial"
    else:
        level = "low"
    types = [config["labels"][k] for k in TYPES if k in labels]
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
