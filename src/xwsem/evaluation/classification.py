"""多标签只表述相似特征。来源和修复关系必须另有业务证据。"""


def compare_tags(a, b):
    result = {}
    for group, fields in (("marketing", ("audience", "product")), ("creative", ("proof_method",)),
                          ("narrative", ("hook_type",)), ("presentation", ("creative_format",)),
                          ("conversion", ("cta", "offer"))):
        for key in fields:
            left, right = a[group][key], b[group][key]
            if left is None or right is None:
                status = "unknown"
            elif isinstance(left, list):
                status = "same" if set(left) == set(right) else "different"
            else:
                status = "same" if left.strip() == right.strip() else "different"
            result[key] = dict(query=left, history=right, status=status)
    return result


def classify(scores, proof, same_file, tags, thresholds):
    def high(name):
        return scores[name] >= thresholds[name]

    def low(name):
        return scores[name] < thresholds["low"]

    labels = []
    if same_file:
        labels.append("完全相同文件")
    if high("visual") and high("script") and high("creative"):
        labels.append("高度重复候选")
    if high("script") and low("visual"):
        labels.append("同脚本重拍候选")
    if high("creative") and (low("visual") or low("presentation")
                             or tags["creative_format"]["status"] == "different"):
        labels.append("同创意衍生候选")
    if high("marketing") and low("creative"):
        labels.append("同卖点不同创意候选")
    if high("narrative") and high("presentation"):
        labels.append("同模板候选")
    if proof >= thresholds["proof"] and low("script"):
        labels.append("同案例不同话术候选")
    if (high("overall") or high("visual_context")) and any(
            tags[key]["status"] == "different" for key in ("cta", "offer")):
        labels.append("转化策略变化候选")
    return labels


def advice(labels):
    if "完全相同文件" in labels:
        return "核对历史 ID 和已有投放，避免重复测试相同文件。"
    if "同脚本重拍候选" in labels:
        return "若要验证新创意，优先更换开场和脚本逻辑。"
    if "同创意衍生候选" in labels or "高度重复候选" in labels:
        return "核对核心构思和论证案例，尝试另一种解决机制或论证。"
    if "转化策略变化候选" in labels:
        return "核对价格与领取条件，适合单独验证转化方案。"
    if "同模板候选" in labels:
        return "尝试调整开场和叙事顺序。"
    return "结合最相似历史片的分项和覆盖率复核。"
