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

# 本片、对照片、相似度基线、分项覆盖值。各组在同一专辑的不同向量轴上。
CASES = [
    (math, change(math, offer="免费领取"), .96, {}),
    (english, change(english, persona="外教和学生", setting="校园咖啡馆", visual_style="实拍长镜头"), .96,
     dict(video=.29, presentation=.28)),
    (science, nature, .33, {}),
    (writing, writing, 1., {}),
    (clock, clock, .94, {}),
    (geometry, change(geometry, creative_idea="三个小动物分苹果", proof_case="切苹果认识分数",
                      persona="卡通小猫", setting="果园", story_structure=["分苹果", "讲分数", "练习"]),
     .83, dict(presentation=.88, story=.87, hook=.96, pain=.97, solution=.93, benefit=.95, video=.66)),
    (ancient, read, .52, {}),
    (read, change(read, creative_format=["访谈"], persona="老师与学生", setting="教室",
                  visual_style="双人访谈"), .94, dict(video=.64, presentation=.34, script=.82)),
    (nature, change(nature, hook_content="不用花盆能养豆芽吗", story_structure=["摆放豆子", "观察七天", "记录高度"]),
     .95, dict(script=.42, hook=.45, story=.71, video=.87)),
    (budget, change(budget, creative_idea="用零花钱做一本收支账簿", proof_case="登记每天花销",
                    hook_content="钱都花到哪里了", story_structure=["提出疑问", "记账", "总结开销"],
                    persona="数学老师", setting="教室", creative_format=["真人口播"]),
     .34, dict(pain=.97, solution=.86, benefit=.96)),
    (change(english, creative_idea="在家模拟机场值机", proof_case="问答登机口和起飞时间",
            hook_content="第一次出国怎么问路", story_structure=["模拟机场", "练习问路", "完成值机"]),
     change(english, creative_idea="在家模拟机场值机", proof_case="问答登机口和起飞时间",
            hook_content="第一次出国怎么问路", story_structure=["模拟机场", "练习问路", "完成值机"]), .95, {}),
    (change(science, creative_idea="用两只纸杯打一通电话", proof_case="比较棉线松紧对声音的影响",
            pain="理解声音传播很难", mechanism="用纸杯传声", feature="观察声音的传播",
            hook_content="隔一堵墙能听到悄悄话吗", story_structure=["制作纸杯电话", "传声", "解释振动"],
            benefit="理解声音传播"), ancient, .29, {}),
    (change(math, creative_idea="让公交车报站带出加减法", proof_case="计算每站上下车的人数",
            feature="用乘车情境学加减", mechanism="用站点拆分计算", hook_content="车里还剩几个人",
            story_structure=["公交到站", "清点人数", "验证答案"], persona="公交司机", setting="车厢"),
     geometry, .55, {}),
    (change(writing, creative_idea="用一张老照片串起三代人的故事", proof_case="观察合影里奶奶的双手",
            hook_content="谁的手上有茧", story_structure=["看老照片", "找线索", "写回忆"]),
     change(writing, creative_idea="给家里的旧物写小传", proof_case="写一只旧闹钟",
            hook_content="旧闹钟为什么不舍得丢", story_structure=["展示旧物", "讲闹钟来历", "写小传"]),
     .78, dict(hook=.64, story=.68, presentation=.95, pain=.94, benefit=.97)),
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
        q.append(sample(i, str(10000+i), new, 1., {}, cid=cid, missing=missing, album="71" if i == 13 else "70"))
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
