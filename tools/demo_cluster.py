"""生成可复算的教育类模拟快照与七视角离线聚类报告，不访问原片或网络。"""
import argparse
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from tools import demo_business as examples
from tools.demo_snapshot import write
from xwsem.clustering.report import cluster
from xwsem.layout import BEIJING
from xwsem.records import DIMS, digest
from xwsem.understanding.validator import validate

TOPICS = [
    (examples.math, 192, "亲子解题", "线段图"),
    (examples.english, 166, "英语口语", "早餐点餐"),
    (examples.science, 136, "光学实验", "人造彩虹"),
    (examples.geometry, 128, "分数启蒙", "分享披萨"),
    (examples.ancient, 112, "古诗赏析", "看图猜诗"),
    (examples.writing, 96, "写作技巧", "细节描写"),
    (examples.read, 88, "阅读理解", "侦探推理"),
    (examples.nature, 78, "自然观察", "豆芽日记"),
    (examples.clock, 68, "时间管理", "积木计划"),
    (examples.budget, 56, "财商启蒙", "超市挑战"),
]
STYLES = ["先提问再演示", "分步讲解", "对比两种做法", "先展示结果再回顾过程"]
START = datetime(2026, 12, 9, tzinfo=BEIJING)


def simulate(seed=42):
    rng = np.random.default_rng(seed)
    anchors = {}

    def unit(dim):
        x = rng.normal(size=dim)
        return x / np.linalg.norm(x)

    def anchor(key, category):
        if (key, category) not in anchors:
            anchors[key, category] = unit(DIMS[key])
        return anchors[key, category]

    rows = []
    for topic, (base, count, title, keyword) in enumerate(TOPICS):
        for j in range(count + 8):
            rare = j >= count
            day = int(np.clip(round(rng.normal(2 + topic % 5 * 2.5, 3.7)), 0, 14))
            when = START + timedelta(days=day, seconds=int(rng.integers(86400)))
            album = int(rng.choice([topic % 6, (topic + 2) % 6, (topic + 1) % 6], p=[.61, .27, .12]))
            style = int(rng.integers(4))
            fields = deepcopy(base)
            fields["general"]["keywords"] = [title, keyword, STYLES[style]]
            fields["general"]["summary"] = STYLES[style] + "。" + base["general"]["summary"]
            vectors = {}
            for key, dim in DIMS.items():
                if ((key == "script" and (j < 2 or (rare and j % 2)))
                        or (key == "proof" and j % 9 == 5)
                        or (key in ("pain", "solution", "benefit") and j % 29 == 4)):
                    continue
                # 叙事按讲法、表现按场景、其余通道主要按主题。留出跨主题复用镜头的样本。
                main = topic
                if key in ("story", "hook"):
                    main = ("story", style)
                if key == "presentation":
                    main = fields["presentation"]["setting"]
                if key == "video" and j % 19 == 6:
                    main = (topic + 1) % len(TOPICS)
                x = unit(dim)
                concept = anchor(key, main)
                if key in ("story", "hook"):
                    concept = .48 * concept + .88 * anchor(key, topic)
                noise = rng.uniform(.95, 1.55) if rare else rng.uniform(.25, .56)
                x = (concept + .09 * anchor(key, ("style", style))
                     + .19 * anchor(key, ("album", album)) + noise * x)
                vectors[key] = (x / np.linalg.norm(x)).astype(np.float16)
            cid = digest(["cluster-demo", seed, topic, j])
            row = dict(asset_id=str(956012340000000001 + len(rows)), album_id=str(7101 + album),
                       kind="finished", version="1", create_time=int(when.timestamp()))
            facts = dict(content_id=cid, fields=validate(fields),
                         script=fields["general"]["summary"] if "script" in vectors else None)
            result = dict(facts=facts, vectors=vectors, feature_id=digest([cid, "simulation"]))
            rows.append((row, result))
            if j % 12 == 3:
                rows.append((dict(row, asset_id=str(int(row["asset_id"]) + 1), album_id=str(7101 + (album + 1) % 6)),
                             result))
    return rows


def demo(root):
    root.mkdir(parents=True, exist_ok=False)
    write(root / "snapshot", simulate(), size=256, revision="cluster-simulation-v1")
    return cluster(root, root / "report", resolution="all", neighbors=45)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    print(demo(parser.parse_args().directory))
