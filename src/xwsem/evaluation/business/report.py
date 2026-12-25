"""从技术明细逐行生成可离线分发的 HTML 和 UTF-8 CSV。"""
from collections import Counter
import csv
import json
import shutil
from pathlib import Path
import tempfile

from ... import snapshot
from ...records import digest, encode, sha
from ...resources import ROOT
from ..education import ATTRIBUTES, CASE_ALIAS, NEW_TYPES, STATUS, VERSION as EDUCATION_VERSION, enrich
from ..scoring import version
from ..statistics import LABELS, SCOPES, batch_stats
from .decision import ACTIONS, LEVELS, TYPES
from .narrative import business_item

TEMPLATE = Path(__file__).with_name("template.html")
DEFAULT_CONFIG = ROOT / "configs/business.json"
COLUMNS = {
    "asset": "素材ID", "scope_id": "授权域", "version": "版本", "album": "专辑ID", "subject": "素材主题",
    "grade": "重复程度", "types": "重复类型（供复核）", "advice": "测试建议",
    "overlap": "主要相似点", "change": "变化线索", "reference": "对照素材ID", "ref_version": "对照版本",
    "mode": "对比方式", "eligible": "可见历史素材数", "evaluated": "本次可比素材数",
    "basis": "统计对象", "hits": "相似历史素材数", "files": "去重后文件数",
    "hit_rate": "相似素材占比", "file_rate": "相似独立文件占比", "coverage_rate": "主模式评测覆盖率",
    "max_score": "主模式最高分", "top5": "主模式前五平均分", "ref_album": "对照专辑ID",
    "summary": "业务总结", "guide": "测试方向", "tips": "编导参考", "notes": "范围说明", "source": "数据说明",
}


def load_config(path=None):
    cfg = snapshot.read(Path(path) if path else DEFAULT_CONFIG)
    if (not isinstance(cfg.get("title"), str) or not cfg["title"].strip()
            or type(cfg.get("page_size")) is not int or not 1 <= cfg["page_size"] <= 200):
        raise ValueError("业务报告标题或每页行数无效")
    # 兼容旧版自定义文案，只补新增的教育类型。
    if path and isinstance(cfg.get("labels"), dict):
        defaults = snapshot.read(DEFAULT_CONFIG)["labels"]
        for label in (*NEW_TYPES, CASE_ALIAS):
            cfg["labels"].setdefault(label, defaults[label])
    for group, keys in (("labels", (*TYPES, CASE_ALIAS)), ("actions", ACTIONS), ("guidance", ACTIONS)):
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


def business_version(cfg=None):
    """手动和增量评测共用报告缓存版本，独立于评分规则和特征版本。"""
    return digest(dict(revision="business-v3", education_version=EDUCATION_VERSION,
                       config=cfg if cfg is not None else load_config(), template=sha(TEMPLATE)))


def breakdown(raw):
    """业务表和详情页共用相同分母，空范围没有比例。"""
    for key in LABELS:
        for region in SCOPES:
            metric = raw["scopes"][region]["metrics"][key]
            yield [metric["high_ids"], metric["evaluated_ids"], metric["high_id_rate"]]


def render(details, output, meta, cfg):
    template = TEMPLATE.read_text(encoding="utf-8")
    head, tail = template.split("<!--REPORT_DATA-->")
    levels, actions = Counter(), Counter()
    settings = dict(title=cfg["title"], pageSize=cfg["page_size"], levels=LEVELS,
                    actions=cfg["actions"], simulation=meta["simulation"], attributeStatus=STATUS,
                    experimental=meta["calibration_status"] == "experimental")
    extended = meta.get("comparison") == "same_scope_history"
    if extended:
        settings.update(dimensions=list(LABELS.values()), ranges=list(SCOPES.values()))
    source = "模拟数据" if settings["simulation"] else "离线评测"
    if settings["experimental"]:
        source += " · 试验规则，供复核"
    n = 0
    with (details.open(encoding="utf-8") as src,
          (output / "business_summary.csv").open("w", encoding="utf-8-sig", newline="") as tab,
          (output / "business_report.html").open("w", encoding="utf-8") as html):
        writer = csv.writer(tab)
        extra = [area + name + field for name in LABELS.values() for area in SCOPES.values()
                 for field in ("命中数", "可比数", "命中比例")] if extended else []
        education_columns = [prefix + name + suffix for name in ATTRIBUTES.values()
                             for prefix, suffix in (("", ""), ("对照", ""), ("", "对比"))]
        writer.writerow([*COLUMNS.values(), *extra, "模型摘要", "对照模型摘要", "教育内容对比",
                         "教育重复类型（供复核）", *education_columns])
        html.write(head + '{"settings":' + inline(settings) + ',"items":[')
        for line in src:
            raw = json.loads(line)
            if any(raw[key] != meta[key] for key in ("evaluation_version", "history_snapshot",
                                                     "query_snapshot", "simulation", "calibration_status")):
                raise ValueError("技术明细与评测清单不一致")
            row = business_item(raw, meta["rules"], cfg)
            row.update(scope_id=raw.get("scope_id") or "", basis="同一文件" if row["level"] == "exact" else "高度相似", source=source)
            levels[row["level"]] += 1
            actions[row["action"]] += 1
            if extended:
                main = raw["metrics"][raw["primary_mode"]]
                hit = raw["metrics"]["same_file"] if row["level"] == "exact" else main
                row.update(hit_rate=hit["high_id_rate"], file_rate=hit["high_file_rate"],
                           coverage_rate=main["coverage_rate"], max_score=main["top_score"],
                           top5=main["top5_mean"], breakdown=list(breakdown(raw)))
            writer.writerow([cell(row.get(k)) for k in COLUMNS] +
                            [cell(v) for group in row.get("breakdown", []) for v in group] +
                            [cell(row[k]) for k in ("model_summary", "ref_model_summary", "education_note")] +
                            [cell(row["education_types"] or None)] +
                            [cell(v) for r in row["education_rows"] for v in
                             (r["current"], r["old"], STATUS[r["status"]])])
            html.write(("," if n else "") + inline(row) + "\n")
            n += 1
        if not n or n != meta["queries"]:
            raise ValueError("业务报告条数与技术报告不符")
        html.write("]}" + tail)
    return dict(version=business_version(cfg),
                config=cfg, levels=dict(levels), actions=dict(actions), batch_stats=batch_stats(levels))


def regenerate(report, output, config_path=None, *, complete=False):
    """从已完成的评测报告单独再生成，始终写入新目录。"""
    root, output = Path(report), Path(output)
    if output.exists():
        raise FileExistsError("请为业务报告选择新目录")
    meta = snapshot.read(root / "manifest.json")
    details = root / "details.jsonl"
    expected = (version(meta["rules"]) if meta.get("schema_version") == 2 else
                digest({"revision": "similarity-v1", "rules": meta["rules"]}))
    if sha(details) != meta["checksums"]["details.jsonl"] or expected != meta["evaluation_version"]:
        raise ValueError("技术报告明细校验失败")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        folder = Path(tmp)
        if complete:
            from ..publish import checked_manifest
            checked_manifest(root)
            if not meta.get("education_version"):
                # 从旧版已入选候选重建扩展列，保留原始得分、排序、统计和报告时间。
                from ..report import write_row
                with (details.open(encoding="utf-8") as src,
                      (folder / "details.jsonl").open("w", encoding="utf-8") as dst,
                      (folder / "summary.csv").open("w", encoding="utf-8-sig", newline="") as tab):
                    writer = None
                    for line in src:
                        item = json.loads(line)
                        enrich(item, meta["rules"])
                        writer = write_row(item, dst, tab, writer)
                meta["education_version"] = EDUCATION_VERSION
            else:
                for name in ("details.jsonl", "summary.csv"):
                    shutil.copyfile(root / name, folder / name)
            details = folder / "details.jsonl"
        business = render(details, folder, meta, load_config(config_path))
        if complete:
            context = dict(meta["context"], type="business")
            context["source_batch_id"] = context.pop("batch_id", None)
            manifest = dict(meta, context=context, batch_stats=business["batch_stats"])
        else:
            manifest = dict(queries=meta["queries"], simulation=meta["simulation"],
                            evaluation_version=meta["evaluation_version"])
        manifest.update(source_details=meta["checksums"]["details.jsonl"], business=business,
                        checksums={p.name: sha(p) for p in folder.iterdir()})
        snapshot.save(folder / "manifest.json", manifest)
        folder.rename(output)
    return dict(queries=meta["queries"], output=str(output), business_version=business["version"])
