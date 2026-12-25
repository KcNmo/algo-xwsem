"""独立的 CPU 聚类作业。重依赖仅在执行时加载。"""
from pathlib import Path

VIEWS = dict(overall="综合", visual="画面", script="脚本", creative="创意",
             marketing="营销", narrative="叙事", presentation="表现形式")
RESOLUTIONS = dict(coarse=0.35, medium=1., fine=2.5)


def add_command(commands):
    p = commands.add_parser("cluster", help="在选定成片范围内聚类，生成离线分布地图")
    p.add_argument("--input", type=Path, required=True, help="正式库或已提交的 base 快照")
    p.add_argument("--output", type=Path, required=True, help="新的本地报告目录")
    p.add_argument("--scope-id", help="每次分析一个授权域")
    p.add_argument("--start-date", help="成片创建日期起点（北京，含当日）")
    p.add_argument("--end-date", help="成片创建日期终点（北京，含当日）")
    for key, desc in (("album-id", "专辑 ID"), ("asset-id", "成片 ID"), ("education-stage", "学段"),
                      ("subject", "学科"), ("knowledge-point", "知识点")):
        p.add_argument("--" + key, action="append", default=[], help=desc + "，可多次指定")
    p.add_argument("--asset-list", type=Path, help="每行一个素材 ID，与 --asset-id 取并集")
    p.add_argument("--views", default="all", help="all 经典七项，extended 含扩展项，或逗号分隔视角名")
    p.add_argument("--cluster-config", type=Path, help="聚类视角、图参数、质量与复核配置")
    p.add_argument("--review", action="store_true", help="精确配对、近重复候选分组和逐日回看")
    p.add_argument("--publish", action="store_true", help="上传至 DMP 独立聚类目录并回读")
    p.add_argument("--resolution", choices=[*RESOLUTIONS, "all"], default="medium", help="粗、中、细或全部粒度")
    p.add_argument("--rules", type=Path, help="沿用评测的相似度配置 JSON")
    p.add_argument("--neighbors", type=int, help="覆盖各视角近邻上限，默认 25")
    p.add_argument("--min-score", type=float, help="覆盖各视角连边最低分，默认 70")
    p.add_argument("--min-size", type=int, help="覆盖各视角最小簇规模，默认 4")
    p.add_argument("--exact-limit", type=int, default=5000, help="超过该文件数使用 HNSW 召回后精排")
    p.add_argument("--html-limit", type=int, default=20000, help="交互页最多显示的文件数，0 为不限制")
    p.add_argument("--seed", type=int, default=42)
    p = commands.add_parser("cluster-publish", help="校验并补传已有聚类报告")
    p.add_argument("--report", type=Path, required=True)
