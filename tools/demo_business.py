"""在没有权重和视频的环境下构造多种选片场景。运行 python -m tools.demo_business 目标目录。"""
import argparse
from copy import deepcopy
from pathlib import Path

import numpy as np

from tools.demo_snapshot import write
from xwsem.evaluation.report import evaluate
from xwsem.records import DIMS, digest
from xwsem.understanding.validator import validate


def scene(product, idea, case, hook, pain, method, benefit, person, setting, form, offer="领取体验课"):
    return dict(
        marketing=dict(audience="小学生家长", product=product, pain=pain, feature=method, benefit=benefit),
        creative=dict(creative_idea=idea, proof_case=case, proof_method=["现场演示"], mechanism=method),
        narrative=dict(hook_type=["提问"], hook_content=hook, story_structure=[hook, case, benefit]),
        presentation=dict(creative_format=[form], persona=person, setting=setting,
                          visual_style="实拍配合细节特写" if form != "动画" else "平面手绘动画"),
        conversion=dict(cta="点击查看课程", offer=offer))


def change(fields, **kwargs):
    out = deepcopy(fields)
    for group in out.values():
        for name in group.keys() & kwargs.keys():
            group[name] = kwargs[name]
    return out


math = scene("数学思维课", "孩子反过来教妈妈解应用题", "用鸡兔同笼演示画线段图", "妈妈辅导作业时卡在一道题上",
             "读不懂应用题", "用线段图表示数量关系", "孩子能独立解应用题", "妈妈和小学生", "家庭书房", "亲子情景短剧",
             "9.9 元领取 10 节体验课")
english = scene("英语口语课", "把早餐桌变成英语点餐台", "用英语点三明治和牛奶", "只会背单词，开口怎么办",
                "单词会背却不敢开口", "用日常情景练习对话", "主动用英语表达", "父女二人", "家庭餐厅", "情景短剧")
science = scene("科学实验课", "用一杯水在家造一道彩虹", "手电筒照向水中的镜子", "阳光里藏着几种颜色",
                "光学原理难理解", "用生活用品做光学实验", "能解释彩虹的形成", "科学老师", "实验台", "教学演示")
writing = scene("写作课", "给丢失的雨伞写一封寻物信", "从伞柄的裂纹写到放学的雨天", "同一把伞可以怎么写",
                "作文缺少细节", "以物品线索串起回忆", "能写出具体细节", "语文老师", "教室", "真人口播")
clock = scene("时间管理课", "用积木搭出放学后的两小时", "不同颜色的积木对应各项活动", "写完作业为什么总是很晚",
              "课后时间分配不合理", "把时间变成可移动的积木", "能自己安排课后时间", "爸爸和孩子", "客厅", "亲子情景短剧")
geometry = scene("几何启蒙课", "把一张披萨分给三个小伙伴", "切披萨理解三分之一", "三个人怎么公平分一张披萨",
                 "分数概念很抽象", "用切分食物讲分数", "理解分数的含义", "卡通小熊", "披萨店", "动画")
ancient = scene("古诗课", "让诗人带孩子走进一幅山水画", "跟随诗句寻找画中白鹭", "看图能猜到是哪首诗吗",
                "背过诗却不懂意思", "将意象和画面一一对应", "用自己的话描述诗意", "卡通诗人", "山水画卷", "动画")
read = scene("阅读理解课", "扮演小侦探找出故事里的线索", "圈出前后矛盾的细节", "谁悄悄移动了书架上的书",
             "孩子阅读时抓不住重点", "根据问题定位原文", "能从文中找到关键证据", "侦探和小助手", "图书馆", "情景短剧")
nature = scene("自然观察课", "用七天延时记录豆芽破土", "对比每天豆芽的高度", "一颗种子醒来需要几天",
               "课本知识难以联系生活", "引导孩子持续记录", "养成观察和记录的习惯", "小学生", "阳台", "教学演示")
budget = scene("财商启蒙课", "十元预算挑战家庭小超市", "分配文具和零食预算", "十元能带走几件商品",
               "分不清想要和需要", "模拟购物练习取舍", "能做简单的消费计划", "母子二人", "客厅", "亲子情景短剧")


def profile(fields, summary, subject, points, methods, keywords, grades=None):
    """手写的 V2 模拟输出，仅用于离线演示。"""
    fields["general"] = dict(summary=summary, product_type="课程", keywords=keywords)
    fields["education"] = dict(education_stage=["小学"], grades=grades, subjects=[subject],
                               knowledge_points=points, teaching_methods=methods)


profile(math, "孩子教妈妈画线段图解鸡兔同笼题，展示数学思维课如何拆解数量关系。", "数学",
        ["鸡兔同笼", "数量关系"], ["画线段图", "学生反向讲解"], ["应用题", "线段图"], ["四年级", "五年级"])
profile(english, "父女在早餐桌上模拟英文点餐，让孩子练习开口说英语。", "英语",
        ["点餐用语"], ["情境对话"], ["早餐", "英语口语"])
profile(science, "老师用手电筒和水中的镜子制造彩虹，引导孩子观察光的色散。", "科学",
        ["光的色散"], ["实验观察"], ["彩虹", "手电筒"])
profile(writing, "语文老师从伞柄上的裂纹写起，示范如何用细节唤起回忆。", "语文",
        ["细节描写"], ["实物观察"], ["雨伞", "写作"])
profile(clock, "爸爸和孩子用不同颜色的积木安排放学后的两小时。", "其他",
        ["时间分配"], ["实物演示"], ["积木", "时间管理"])
profile(geometry, "小熊分披萨给三位朋友，用动画解释三分之一的含义。", "数学",
        ["分数", "平均分"], ["实物分割"], ["披萨", "三分之一"], ["三年级"])
profile(ancient, "卡通诗人带孩子在山水画里寻找白鹭，理解诗句中的意象。", "语文",
        ["古诗意象"], ["图文对照"], ["白鹭", "古诗"])
profile(read, "小侦探圈出故事里相互矛盾的细节，示范如何从原文里找证据。", "语文",
        ["定位关键信息"], ["角色扮演"], ["侦探", "阅读理解"])
profile(nature, "孩子连续七天测量豆芽的高度，记录种子的生长过程。", "科学",
        ["种子萌发"], ["实验观察", "连续记录"], ["豆芽", "观察日记"])
profile(budget, "母子模拟超市购物，在十元预算内选择文具和零食。", "数学",
        ["预算分配", "加减法"], ["情境模拟"], ["十元挑战", "购物"])

# 本片、对照片、相似度基线、分项覆盖值。各组使用不同向量轴，覆盖跨专辑和独立授权域。
CASES = [
    (math, change(math, offer="免费领取"), .96, {}),
    (english, change(english, persona="外教和学生", setting="校园咖啡馆", visual_style="实拍长镜头",
                     summary="外教带学生在校园咖啡馆用英语点餐，练习日常对话。", keywords=["咖啡馆", "英语口语"]), .96,
     dict(video=.29, presentation=.28)),
    (science, nature, .33, {}),
    (writing, writing, 1., {}),
    (clock, clock, .94, {}),
    (geometry, change(geometry, creative_idea="三个小动物分苹果", proof_case="切苹果认识分数",
                      summary="三只小动物在果园里分苹果，通过切分水果认识分数。",
                      knowledge_points=["分数"], keywords=["苹果", "分数"],
                      persona="卡通小猫", setting="果园", story_structure=["分苹果", "讲分数", "练习"]),
     .83, dict(presentation=.88, story=.87, hook=.96, pain=.97, solution=.93, benefit=.95, video=.66)),
    (ancient, read, .52, {}),
    (read, change(read, creative_format=["访谈"], persona="老师与学生", setting="教室",
                  summary="老师在访谈中引导学生寻找原文证据，发现故事中矛盾的细节。", teaching_methods=["问答引导"],
                  visual_style="双人访谈"), .94, dict(video=.64, presentation=.34, script=.82)),
    (nature, change(nature, hook_content="不用花盆能养豆芽吗", story_structure=["摆放豆子", "观察七天", "记录高度"]),
     .95, dict(script=.42, hook=.45, story=.71, video=.87)),
    (budget, change(budget, creative_idea="用零花钱做一本收支账簿", proof_case="登记每天花销",
                    summary="老师用零花钱收支账簿，示范如何记录花销和分配预算。", knowledge_points=["预算分配"],
                    teaching_methods=["示范记账"], keywords=["零花钱", "记账"], feature="记录收支再分配预算",
                    mechanism="示范记录开销与结余",
                    hook_content="钱都花到哪里了", story_structure=["提出疑问", "记账", "总结开销"],
                    persona="数学老师", setting="教室", creative_format=["真人口播"]),
     .34, dict(pain=.97, solution=.86, benefit=.96)),
    (change(english, creative_idea="在家模拟机场值机", proof_case="问答登机口和起飞时间",
            summary="父女在家模拟机场值机，用英语询问登机口和起飞时间。",
            knowledge_points=["机场问路用语"], keywords=["机场", "英语口语"],
            hook_content="第一次出国怎么问路", story_structure=["模拟机场", "练习问路", "完成值机"]),
     change(math, creative_idea="在家模拟机场值机", proof_case="根据起飞时间计算候机时长",
            summary="家长和孩子模拟机场值机，用登机牌上的时间练习计算时间差。",
            pain="不会计算经过的时间", feature="在值机场景中学习时间计算", mechanism="按小时和分钟分别计算",
            benefit="能算出还要等多久", persona="父女二人", setting="客厅", creative_format=["情景短剧"],
            offer="领取体验课",
            knowledge_points=["时间差"], teaching_methods=["情境对话"], keywords=["机场", "时间差"],
            hook_content="还要等多久才能登机", story_structure=["模拟机场", "计算时间差", "完成值机"]), .95, {}),
    (change(science, creative_idea="用两只纸杯打一通电话", proof_case="比较棉线松紧对声音的影响",
            summary="老师用纸杯和棉线做电话，演示振动如何传递声音。",
            knowledge_points=["声音传播"], keywords=["纸杯电话", "振动"],
            pain="理解声音传播很难", mechanism="用纸杯传声", feature="观察声音的传播",
            hook_content="隔一堵墙能听到悄悄话吗", story_structure=["制作纸杯电话", "传声", "解释振动"],
            benefit="理解声音传播"), ancient, .29, {}),
    (change(math, creative_idea="让公交车报站带出加减法", proof_case="计算每站上下车的人数",
            summary="跟随公交车报站，孩子通过乘客上下车的人数练习加减法。", grades=["一年级"],
            knowledge_points=["加减法"], teaching_methods=["情境模拟"], keywords=["公交车", "人数"],
            pain="遇到连续加减容易算错", benefit="能按顺序计算连续加减法",
            feature="用乘车情境学加减", mechanism="用站点拆分计算", hook_content="车里还剩几个人",
            story_structure=["公交到站", "清点人数", "验证答案"], persona="公交司机", setting="车厢"),
     geometry, .55, {}),
    (change(writing, creative_idea="用一张老照片串起三代人的故事", proof_case="观察合影里奶奶的双手",
            summary="老师从老照片里奶奶的双手讲起，示范如何描写三代人的故事。", keywords=["老照片", "写作"],
            hook_content="谁的手上有茧", story_structure=["看老照片", "找线索", "写回忆"]),
     change(writing, creative_idea="给家里的旧物写小传", proof_case="写一只旧闹钟",
            summary="老师用旧闹钟的来历示范如何按时间顺序写小传。", keywords=["闹钟", "写作"],
            feature="按时间顺序叙述旧物经历", mechanism="按时间列出事件", teaching_methods=["时间轴梳理"],
            hook_content="旧闹钟为什么不舍得丢", story_structure=["展示旧物", "讲闹钟来历", "写小传"]),
     .78, dict(hook=.64, story=.68, presentation=.95, pain=.94, solution=.48, benefit=.97)),
]


def sample(i, aid, fields, similarity, values, *, missing=(), cid=None, album="70"):
    row = dict(kind="finished", asset_id=aid, album_id=album, version="1")
    vectors = {}
    for key, dim in DIMS.items():
        if key in missing:
            continue
        v = np.zeros(dim, np.float16)
        s = values.get(key, similarity)
        v[2*i:2*i+2] = [s, np.sqrt(1-s*s)]
        vectors[key] = v
    facts = dict(content_id=cid or aid, fields=validate(fields),
                 script=None if "script" in missing else "模拟口播")
    return row, dict(feature_id=digest([facts, similarity, values, list(missing)]), facts=facts, vectors=vectors)


def demo(root):
    root.mkdir(parents=True, exist_ok=False)
    q, h = [], []
    for i, (new, old, sim, values) in enumerate(CASES, 1):
        cid = "same" if i == 4 else None
        missing = ("script",) if i == 11 else ()
        if i == 7:
            missing = tuple(k for k in DIMS if k not in ("video", "script"))
            new = {g: {k: None for k in fields} for g, fields in new.items()}
            new["marketing"]["product"] = "古诗课"
        q.append(sample(i, str(10000+i), new, 1., {}, cid=cid, missing=missing, album="71" if i in (1, 13) else "70"))
        if i == 13:
            q[-1][0]["scope_id"] = "isolated"
        h.append(sample(i, str(8000+i), old, sim, values, cid=cid))
        if i == 1:
            h.append(sample(i, "8101", old, sim, values, cid="8001"))
    write(root / "queries", q)
    write(root / "history", h)
    evaluate(root / "history", root / "queries", root / "report", top_k=2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    demo(parser.parse_args().directory)
