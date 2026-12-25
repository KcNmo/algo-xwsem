"""教育字段只解释既有结果。用固定向量检查报告口径和旧版兼容。"""
import csv
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from tests.test_business import csv_rows, payload
from tools.demo_snapshot import record, write
from xwsem import snapshot
from xwsem.evaluation.business.report import load_config, regenerate
from xwsem.evaluation.education import CASE_ALIAS, NEW_TYPES, compare_attributes
from xwsem.evaluation.publish import asset_items, asset_key, checked_manifest
from xwsem.evaluation.report import evaluate
from xwsem.evaluation.scoring import load_rules
from xwsem.records import encode, sha
from xwsem.resources import ROOT


def education_record(aid, *, summary="测试摘要", subjects=None, **kw):
    row, item = record(aid, **kw)
    fields = item["facts"]["fields"]
    sample = snapshot.read(ROOT / "docs/examples/understanding_v2.json")
    fields.update(general=sample["general"], education=sample["education"])
    fields["general"]["summary"] = summary
    if subjects is not None:
        fields["education"]["subjects"] = subjects
    return row, item


def technical(folder):
    with (folder / "summary.csv").open(encoding="utf-8-sig", newline="") as src:
        return next(csv.DictReader(src))


class EducationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def evaluate_one(self, query, history, name="report", **kwargs):
        out = self.root / name
        h, q = self.root / (name + "-h"), self.root / (name + "-q")
        write(h, history)
        write(q, [query])
        evaluate(h, q, out, top_k=8, block_size=1, **kwargs)
        return out, json.loads((out / "details.jsonl").read_text())

    def test_attribute_normalization_and_missing(self):
        fields = snapshot.read(ROOT / "docs/examples/understanding_v2.json")
        fields["general"]["keywords"] = ["ＡＩ  学习", "AI 学习", "课程"]
        other = deepcopy(fields)
        other["general"].update(product_type=None, keywords=["课程", "ai 学习"])
        other["education"].update(grades=["六年级", "初一"], subjects=["其他"],
                                  knowledge_points=["方程"], teaching_methods=None)
        attrs = compare_attributes(fields, other)
        self.assertEqual(attrs["keywords"], dict(status="same", shared=["ＡＩ  学习", "课程"]))
        self.assertEqual(attrs["grades"], dict(status="partial", shared=["六年级"]))
        self.assertEqual(attrs["knowledge_points"], dict(status="different", shared=[]))
        for name in ("subjects", "product_type", "teaching_methods"):
            self.assertEqual(attrs[name], dict(status="unknown", shared=[]))

    def test_education_does_not_change_scores_or_counts(self):
        q = education_record("query")
        h = [education_record("a", sim=.94, values=dict(creative_idea=.2, proof=.2, pain=.99, solution=.2)),
             education_record("b", sim=.98, album_id="8", subjects=["物理"]),
             education_record("c", sim=.94, values=dict(script=.2)),
             education_record("d", sim=.98, missing=("proof", "pain", "solution"), subjects=["数学", "物理"]),
             education_record("e", sim=.96, subjects=["其他"])]
        out, rich = self.evaluate_one(q, h)
        by_id = {m["history"]["asset_id"]: m for m in rich["matches"]["overall"]}
        self.assertCountEqual(by_id["a"]["education_labels"], NEW_TYPES[:3])
        self.assertEqual(by_id["b"]["education_labels"], ["跨学科创意复用候选"])
        self.assertEqual(by_id["c"]["education_labels"], [CASE_ALIAS])
        self.assertIn("同案例不同话术候选", by_id["c"]["labels"])
        for aid in ("d", "e"):
            self.assertEqual(by_id[aid]["education_labels"], [])
        for _, item in [q, *h]:
            fields = item["facts"]["fields"]
            for group in ("general", "education"):
                fields[group] = dict.fromkeys(fields[group])
        plain, empty = self.evaluate_one(q, h, "empty")
        for key in ("evaluation_version", "primary_mode", "scopes", "metrics", "risk", "advice"):
            self.assertEqual(rich[key], empty[key])
        for mode, matches in rich["matches"].items():
            for a, b in zip(matches, empty["matches"][mode], strict=True):
                for key in ("history", "cosine", "scores", "coverage"):
                    self.assertEqual(a[key], b[key])
                self.assertEqual(b["education_labels"], [])
        self.assertEqual(snapshot.read(out / "manifest.json")["batch_stats"],
                         snapshot.read(plain / "manifest.json")["batch_stats"])
        for key in ("level", "action", "reference", "breakdown"):
            self.assertEqual(payload(out)["items"][0][key], payload(plain)["items"][0][key])

    def test_exact_reference_and_csv_safety(self):
        text = "=1+2 </script><b>摘要</b>"
        q = education_record("q", summary=text, cid="shared")
        h = [education_record("not-exact", summary="最高综合", sim=.99),
             education_record("same", summary="同文件摘要", sim=.95, cid="shared", subjects=["英语"])]
        out, item = self.evaluate_one(q, h)
        self.assertEqual(item["education_labels"], [])
        business, = payload(out)["items"]
        self.assertEqual(business["model_summary"], text)
        self.assertNotEqual(business["summary"], text)
        self.assertNotIn(text, (out / "business_report.html").read_text())
        self.assertEqual(business["ref_model_summary"], "同文件摘要")
        tech, row = technical(out), csv_rows(out)[0]
        self.assertEqual((tech["model_summary"], row["模型摘要"]), ("'" + text,) * 2)
        self.assertEqual((tech["reference_asset_id"], row["对照素材ID"]), ("same", "same"))
        self.assertEqual((tech["reference_model_summary"], row["对照模型摘要"]), ("同文件摘要",) * 2)
        self.assertEqual((tech["subjects_status"], row["学科对比"]), ("different", "不同"))

    def test_calibration_missing_summary_and_no_reference(self):
        q = education_record("q", summary=None)
        h = [education_record("h", sim=.97, values=dict(solution=.2))]
        rules = load_rules()
        rules["calibration"]["pain"] = [[0, 0], [1, .4]]
        snapshot.save(self.root / "config", rules)
        out, item = self.evaluate_one(q, h, rules_path=self.root / "config")
        self.assertEqual(item["education_labels"], [])
        self.assertIsNone(payload(out)["items"][0]["model_summary"])
        self.assertEqual(technical(out)["model_summary"], "")
        h[0][0]["scope_id"] = "private"
        folder, item = self.evaluate_one(q, h, "isolated")
        _, (entry,) = next(asset_items(folder / "details.jsonl", {asset_key("q"): 1}))
        self.assertIsNone(entry["reference"])
        self.assertIsNone(entry["general"]["summary"])
        self.assertEqual(technical(folder)["subjects_status"], "unknown")
        self.assertEqual(csv_rows(folder)[0]["学科"], "数学")

    def test_rebuild_from_pre_education_report_with_legacy_config(self):
        source, item = self.evaluate_one(education_record("q"), [education_record("h", subjects=["英语"])])
        expected = technical(source)
        for group in item["matches"].values():
            for m in group:
                m.pop("education_comparison")
                m.pop("education_labels")
                m["labels"] = [k for k in m["labels"] if k not in NEW_TYPES]
        item.pop("education_version")
        item.pop("education_labels")
        item["labels"] = item["matches"]["overall"][0]["labels"]
        details = source / "details.jsonl"
        details.write_text(encode(item) + "\n")
        meta = snapshot.read(source / "manifest.json")
        meta.pop("education_version")
        meta["checksums"]["details.jsonl"] = sha(details)
        snapshot.save(source / "manifest.json", meta)
        cfg = load_config()
        for label in (*NEW_TYPES, CASE_ALIAS):
            cfg["labels"].pop(label)
        snapshot.save(self.root / "old-config", cfg)
        _, (entry,) = next(asset_items(details, {asset_key("q"): 1}))
        self.assertNotIn("general", entry)  # 原归档直接补传时保持旧索引协议
        rebuilt = self.root / "rebuilt"
        regenerate(source, rebuilt, self.root / "old-config", complete=True)
        self.assertEqual(technical(rebuilt), expected)
        self.assertIn("跨学科创意复用", payload(rebuilt)["items"][0]["types"])
        new = checked_manifest(rebuilt)
        self.assertEqual(new["source_details"], sha(details))
        self.assertEqual(new["education_version"], 1)
        self.assertEqual(new["created_ns"], meta["created_ns"])
