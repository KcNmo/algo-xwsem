"""从技术明细逐行生成可离线分发的 HTML 和 UTF-8 CSV。"""
from collections import Counter
import csv
import json
from pathlib import Path
import tempfile

from ... import snapshot
from ...records import digest, encode, sha
from ...resources import ROOT
from ..scoring import version
from .decision import ACTIONS, LEVELS, TYPES
from .narrative import business_item

TEMPLATE = Path(__file__).with_name("template.html")
DEFAULT_CONFIG = ROOT / "configs/business.json"
COLUMNS = {
    "asset": "素材ID", "version": "版本", "album": "专辑ID", "subject": "素材主题",
    "grade": "重复程度", "types": "重复类型（供复核）", "advice": "测试建议",
    "overlap": "主要相似点", "change": "变化线索", "reference": "对照素材ID", "ref_version": "对照版本",
    "mode": "对比方式", "eligible": "可见历史素材数", "evaluated": "本次可比素材数",
    "basis": "统计对象", "hits": "相似历史素材数", "files": "去重后文件数",
    "summary": "业务总结", "guide": "测试方向", "tips": "编导参考", "notes": "范围说明", "source": "数据说明",
}


def load_config(path=None):
    cfg = snapshot.read(Path(path) if path else DEFAULT_CONFIG)
    if (not isinstance(cfg.get("title"), str) or not cfg["title"].strip()
            or type(cfg.get("page_size")) is not int or not 1 <= cfg["page_size"] <= 200):
        raise ValueError("业务报告标题或每页行数无效")
    for group, keys in (("labels", TYPES), ("actions", ACTIONS), ("guidance", ACTIONS)):
        mapping = cfg.get(group)
        if (not isinstance(mapping, dict) or set(mapping) != set(keys)
                or any(not isinstance(v, str) or not v.strip() for v in mapping.values())):
            raise ValueError(f"业务配置 {group} 缺失或无效")
    return cfg


def cell(value):
    if value is None:
        return "—"
    if isinstance(value, list):
        value = "；".join(" · ".join(v) if isinstance(v, tuple) else v for v in value)
    text = str(value).replace("\r", " ").replace("\n", " ")
    if text.lstrip(" \t\ufeff").startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
        return "'" + text
    return text


def inline(value):
    # 在非执行 JSON 节点中嵌入，避免素材字段中的结束标签改变文档结构。
    return encode(value).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def render(details, output, meta, cfg):
    template = TEMPLATE.read_text(encoding="utf-8")
    head, tail = template.split("<!--REPORT_DATA-->")
    levels, actions = Counter(), Counter()
    settings = dict(title=cfg["title"], pageSize=cfg["page_size"], levels=LEVELS,
                    actions=cfg["actions"], simulation=meta["simulation"],
                    experimental=meta["calibration_status"] == "experimental")
    source = "模拟数据" if settings["simulation"] else "离线评测"
    if settings["experimental"]:
        source += " · 试验规则，供复核"
    n = 0
    with (details.open(encoding="utf-8") as src,
          (output / "business_summary.csv").open("w", encoding="utf-8-sig", newline="") as tab,
          (output / "business_report.html").open("w", encoding="utf-8") as html):
        writer = csv.writer(tab)
        writer.writerow(COLUMNS.values())
        html.write(head + '{"settings":' + inline(settings) + ',"items":[')
        for line in src:
            raw = json.loads(line)
            if any(raw[key] != meta[key] for key in ("evaluation_version", "history_snapshot",
                                                     "query_snapshot", "simulation", "calibration_status")):
                raise ValueError("技术明细与评测清单不一致")
            row = business_item(raw, meta["rules"], cfg)
            row.update(basis="同一文件" if row["level"] == "exact" else "高度相似", source=source)
            levels[row["level"]] += 1
            actions[row["action"]] += 1
            writer.writerow(cell(row[k]) for k in COLUMNS)
            html.write(("," if n else "") + inline(row) + "\n")
            n += 1
        if not n or n != meta["queries"]:
            raise ValueError("业务报告条数与技术报告不符")
        html.write("]}" + tail)
    return dict(version=digest({"revision": "business-v1", "config": cfg, "template": sha(TEMPLATE)}),
                config=cfg, levels=dict(levels), actions=dict(actions))


def regenerate(report, output, config_path=None):
    """从已完成的评测报告单独再生成，始终写入新目录。"""
    root, output = Path(report), Path(output)
    if output.exists():
        raise FileExistsError("请为业务报告选择新目录")
    meta = snapshot.read(root / "manifest.json")
    details = root / "details.jsonl"
    if sha(details) != meta["checksums"]["details.jsonl"] or version(meta["rules"]) != meta["evaluation_version"]:
        raise ValueError("技术报告明细校验失败")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        folder = Path(tmp)
        business = render(details, folder, meta, load_config(config_path))
        snapshot.save(folder / "manifest.json", dict(
            source_details=meta["checksums"]["details.jsonl"], queries=meta["queries"],
            simulation=meta["simulation"], evaluation_version=meta["evaluation_version"],
            business=business, checksums={p.name: sha(p) for p in folder.iterdir()}))
        folder.rename(output)
    return dict(queries=meta["queries"], output=str(output), business_version=business["version"])
