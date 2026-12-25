"""业务文案只引用已知事实。修改方向单列，不把模型表述差异当成制作记录。"""
from ..education import comparison_rows, model_summary
from .comparison import compare
from .decision import LEVELS, decide


def describe(level, rows):
    if level == "exact":
        return "整个视频文件", "同一文件", "历史库中已有完全相同的视频文件。请先核对对应素材的使用记录。"
    if level == "unknown":
        return "无法判断", "无法判断", "当前没有足够的信息判断重复程度。"
    similar = [r for r in rows if r["status"] == "similar"]
    changes = [r for r in rows if r["status"] in ("check", "different")]
    # 优先点出可单独验证的权益变化。文字不一致需对照原片核实。
    changes.sort(key=lambda r: r["key"] not in ("offer", "cta"))
    overlap = "、".join(r["name"] for r in similar[:3])
    changed = "、".join(r["name"] for r in changes[:3])
    text = "在已比较的历史素材中，未发现整体高度相似的版本。" if level == "low" else ""
    if overlap:
        text += f"本片与历史片在{overlap}上比较接近。"
    if not text:
        text = "整体内容很接近。" if level == "high" else "部分内容接近，请结合原片核对。"
    for r in similar:
        if r["key"] in ("creative_idea", "proof", "hook") and r["current"] and r["old"]:
            if r["current"] == r["old"]:
                text += f'两条片子的{r["name"]}都是“{r["current"].rstrip("。")}”。'
            else:
                text += f'本片的{r["name"]}是“{r["current"]}”，历史片中是“{r["old"]}”。'
            break
    if changes:
        r = changes[0]
        if r["status"] == "check":
            text += f'{r["name"]}的记录有差异，历史片为“{r["old"]}”，本片为“{r["current"]}”，请核对原片。'
        else:
            text += f"差异较明显的部分是{changed}。"
    return overlap or "未见明显相似项", changed or "未识别出明确变化", text


def edit_tips(level, action, labels, rows):
    if level == "exact":
        return [("优先", "先查已有素材是否已安排测试，再决定是否需要另做版本。")]
    if level == "unknown":
        return [("优先", "先确认历史素材范围和内容识别结果是否完整，再安排对比。")]
    if action == "review":
        return [("优先", "核对两条原片的开场、案例和口播。缺少可比素材时先补充历史记录。")]
    if action == "test":
        return [("优先", "保留当前切入点，记录这次希望验证的创意假设，避免同时更换多个要素。")]
    tips = []
    if "转化策略变化候选" in labels:
        tips.append(("优先", "核对权益和领取条件。测试转化方案时，尽量固定剧情、主体画面和口播内容。"))
    if "同脚本重拍候选" in labels:
        tips.append(("优先", "若要对照拍摄表现，保留口播，单独改变场景或演绎方式。"))
    if "同案例不同话术候选" in labels:
        tips.append(("优先", "保持案例和演示顺序一致，分别测试提问式讲解与直接讲解。"))
    if "同创意衍生候选" in labels or level == "high":
        tips.append(("可尝试" if tips else "优先", "若要测试新创意，可把讲述者换成使用者，从结果倒推解决过程。"))
    keys = {r["key"] for r in rows if r["status"] == "similar"}
    if "proof" in keys and action != "special":
        tips.append(("可尝试", "换一个能说明同一卖点的真实案例，观察用户是否更容易理解。"))
    if "同模板候选" in labels or keys.intersection({"hook", "story"}):
        tips.append(("可尝试", "把结果放到开场，再用一个问题引出过程，改变原有的叙事顺序。"))
    return tips[:3] or [("优先", "先明确本次要验证的差异，其他要素尽量保持一致。")]


def education_note(rows, ref):
    if not ref:
        return "没有可用的历史对照片，仅展示本片信息。"
    comparable = {r["key"]: r for r in rows if r["status"] != "unknown"}
    if not comparable:
        return "双方可比的属性信息不足，无法判断重合情况。"
    # 只引用同一候选的字段原值。没有共同标签不代表概念一定不同。
    order = ("knowledge_points", "teaching_methods", "subjects", "education_stage", "grades", "product_type", "keywords")
    known = [comparable[k] for k in order if k in comparable]
    common = [r["name"] + "“" + "、".join(r["shared"][:2]) + "”" for r in known if r["shared"]]
    sentences = ["两条素材共有" + "、".join(common[:2]) + "。"] if common else []
    different = [r for r in known if r["status"] == "different"]
    if different:
        row = different[0]

        def display(value):
            return "、".join(value) if isinstance(value, list) else value

        sentences.append(f'{row["name"]}不同，本片为“{display(row["current"])}”，'
                         f'历史片为“{display(row["old"])}”。')
    return "".join(sentences)


def business_item(item, rules, config):
    level, action, types, ref = decide(item, rules, config)
    mode, metrics = item["primary_mode"], item["metrics"]
    main = metrics[mode]
    counts = metrics["same_file"] if level == "exact" else main
    fields = item["query_fields"]
    attributes = comparison_rows(fields, ref)
    rows = compare(fields, ref, rules)
    overlap, change, text = describe(level, rows)
    notes = []
    if not item["eligible_ids"]:
        notes.append("当前范围内没有可见的历史素材。")
    elif not main["evaluated_ids"]:
        notes.append("现有信息无法支持综合判断。")
    if mode == "visual_context":
        notes.append("本片缺少可用口播，只对比画面和内容，无法判断台词是否相似。")
    elif metrics["visual_context"]["evaluated_ids"]:
        other = metrics["visual_context"]
        notes.append(f'另按画面和内容对比了 {other["evaluated_ids"]} 条缺少可用口播的历史素材，'
                     f'其中 {other["high_ids"]} 条高度相似。两组可能有同一素材的不同版本，请勿相加。')
    if main["missing_ids"]:
        notes.append(f'这种对比方式未覆盖 {main["missing_ids"]} 条历史素材，无法据此判断全部历史。')
    if item["unknown_time_rows"]:
        notes.append(f'另有 {item["unknown_time_rows"]} 条记录因缺少版本时间而排除。')
    q = item["query"]
    subject = (fields["creative"]["creative_idea"] or fields["narrative"]["hook_content"]
               or fields["marketing"]["product"] or "暂无主题描述")
    return dict(asset=q["asset_id"], version=q["version"], album=q["album_id"], subject=subject,
                model_summary=model_summary(fields), ref_model_summary=model_summary(ref["fields"]) if ref else None,
                education_types=[config["labels"][k] for k in ref.get("education_labels", [])] if ref else [],
                education_rows=attributes, education_note=education_note(attributes, ref),
                level=level, grade=LEVELS[level], types=types, action=action, advice=config["actions"][action],
                guide=config["guidance"][action], overlap=overlap, change=change, summary=text, notes=notes,
                mode="画面与内容" if mode == "visual_context" else "含口播的综合对比",
                eligible=item["eligible_ids"], evaluated=counts["evaluated_ids"],
                hits=counts["high_ids"] if counts["evaluated_ids"] else None,
                files=counts["high_files"] if counts["evaluated_ids"] else None,
                reference=ref["history"]["asset_id"] if ref else None,
                ref_album=ref["history"]["album_id"] if ref else None,
                ref_version=ref["history"]["version"] if ref else None,
                rows=rows, tips=edit_tips(level, action, ref["labels"] if ref else [], rows))
