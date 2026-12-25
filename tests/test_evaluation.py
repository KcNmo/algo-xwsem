import csv
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from tools.demo_snapshot import demo, record, write
from tools.ablation import analyze
from xwsem import snapshot
from xwsem.evaluation.classification import classify, compare_tags
from xwsem.evaluation.report import evaluate
from xwsem.evaluation.scoring import load_rules, score
from xwsem.records import DIMS


class ScoreTest(unittest.TestCase):
    def setUp(self):
        self.rules = load_rules()

    def test_weighting_calibration_and_missing(self):
        raw = {key: np.ones((2, 3)) for key in DIMS}
        raw["video"][0, 0] = .3
        raw["creative_idea"][0, 0] = .4
        raw["proof"][0, 1] = np.nan
        raw["creative_idea"][0, 1] = .5
        raw["script"][1, 0] = np.nan
        for x in raw.values():
            x[0, 2] = np.nan
        raw["video"][0, 2] = 1
        raw["proof"][1, 1] = -0.5
        self.rules["calibration"]["creative_idea"] = [[0, 0], [.5, .25], [1, 1]]
        scores, coverage, proof = score(raw, self.rules)
        self.assertAlmostEqual(scores["creative"][0, 0], 48)
        self.assertAlmostEqual(scores["overall"][0, 0], 72.1)
        self.assertAlmostEqual(scores["creative"][0, 1], 25)
        self.assertAlmostEqual(coverage[0, 1], .9)
        self.assertAlmostEqual(proof[1, 1], 0)
        self.assertAlmostEqual(scores["visual_context"][1, 0], 100)
        self.assertTrue(np.isnan(scores["overall"][1, 0]))
        self.assertTrue(np.isnan(scores["visual_context"][0, 2]))
        self.assertTrue(np.isnan(scores["marketing"][0, 2]))
        self.assertAlmostEqual(scores["overall"][1, 2], 100)

    def test_invalid_calibration_and_weights(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rules.json"
            for key, name, value in (("weights", "visual", 7),
                                     ("calibration", "script", [[0, 1], [1, 0]])):
                cfg = load_rules()
                cfg[key][name] = value
                snapshot.save(path, cfg)
                with self.assertRaises(ValueError):
                    load_rules(path)

    def test_multilabel(self):
        _, item = record("Q")
        _, other = record("H")
        a, b = item["facts"]["fields"], other["facts"]["fields"]
        b["creative"]["proof_method"].reverse()
        b["conversion"]["offer"] = None
        tags = compare_tags(a, b)
        self.assertEqual(tags["proof_method"]["status"], "same")
        self.assertEqual(tags["offer"]["status"], "unknown")
        values = dict(visual=80, script=20, creative=50, marketing=90, narrative=91,
                      presentation=95, overall=75, visual_context=np.nan)
        types = classify(values, 97, False, tags, self.rules["thresholds"])
        self.assertCountEqual(types, ["同卖点不同创意候选", "同模板候选", "同案例不同话术候选"])


class ReportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "example"
        self.h, self.q = self.root / "history", self.root / "queries"

    def report(self, name="report", **kwargs):
        out = self.root / name
        evaluate(self.h, self.q, out, **kwargs)
        return [json.loads(s) for s in (out / "details.jsonl").read_text().splitlines()]

    def test_real_cli_formats_and_counts_independent_of_top_k(self):
        demo(self.root)
        a, = self.report(block_size=1, top_k=1, write_pairs=True)
        b, = self.report("all", block_size=20, top_k=10)
        self.assertEqual(a["metrics"], b["metrics"])
        self.assertEqual(a["eligible_ids"], 5)
        self.assertEqual(a["eligible_files"], 4)
        self.assertEqual(a["metrics"]["overall"]["evaluated_ids"], 4)
        self.assertEqual(a["metrics"]["overall"]["high_ids"], 2)
        self.assertEqual(a["metrics"]["overall"]["high_files"], 1)
        self.assertEqual(a["metrics"]["overall"]["count_mode"], "partial")
        self.assertEqual(a["metrics"]["script"]["high_ids"], 3)
        self.assertEqual(len(a["matches"]["overall"]), 1)
        self.assertIn("转化策略变化候选", a["labels"])
        self.assertEqual(len(b["matches"]["visual_context"]), 1)
        self.assertIn("同脚本重拍候选", b["matches"]["overall"][2]["labels"])
        self.assertIn("同创意衍生候选", b["matches"]["overall"][2]["labels"])
        files = self.root / "report"
        self.assertEqual(len((files / "pairs.jsonl").read_text().splitlines()), 5)
        with (files / "summary.csv").open(encoding="utf-8-sig") as src:
            self.assertEqual(next(csv.DictReader(src))["overall_high_files"], "1")
        with self.assertRaises(FileExistsError):
            self.report()

    def test_authorization_asof_same_file_and_id_versions(self):
        write(self.q, [record("q", cid="bytes", available_from=50)])
        write(self.h, [
            record("q", available_from=1), record("segment", kind="segment", available_from=1),
            record("arch", kind="archive", available_from=1), record("future", available_from=50),
            record("revoked", revoked=True, available_from=1), record("gone", available_from=1, available_to=50),
            record("private", scope_id="private", available_from=1),
            record("unknown", create_time=1), record("match", cid="bytes", available_from=1),
            record("match", cid="bytes", available_from=2, version="2")], size=2)
        a, = self.report()
        self.assertEqual(a["eligible_ids"], 1)
        self.assertEqual(a["unknown_time_rows"], 1)
        self.assertEqual(a["metrics"]["same_file"]["high_ids"], 1)
        self.assertEqual(a["risk"], "同文件")
        self.assertEqual(len(a["matches"]["overall"]), 1)

    def test_query_batch_missing_and_no_comparable_rows(self):
        write(self.q, [record("s", missing=("script",)), record("q", album_id="99", scope_id="private"), record("active")])
        write(self.h, [record("old"), record("past", available_to=25)])
        a, b, c = self.report(batch_size=3)
        self.assertEqual(a["primary_mode"], "visual_context")
        self.assertIsNone(a["metrics"]["script"]["top_score"])
        self.assertEqual(a["metrics"]["visual_context"]["high_ids"], 1)
        self.assertEqual(b["risk"], "证据不足")
        self.assertIsNone(b["metrics"]["overall"]["top_score"])
        self.assertEqual(c["metrics"]["overall"]["count_mode"], "exhaustive")
        self.assertEqual(c["metrics"]["overall"]["high_ids"], 1)

    def test_scoring_change_does_not_rewrite_snapshot(self):
        demo(self.root)
        a, = self.report()
        cfg = load_rules()
        cfg["thresholds"]["overall"] = 98
        path = self.root / "rules.json"
        snapshot.save(path, cfg)
        b, = self.report("strict", rules_path=path)
        self.assertEqual(a["history_snapshot"], b["history_snapshot"])
        self.assertEqual(a["embedding_version"], b["embedding_version"])
        self.assertNotEqual(a["evaluation_version"], b["evaluation_version"])
        self.assertEqual(b["metrics"]["overall"]["high_ids"], 0)

    def test_ablation_requires_human_labels_and_separates_modes(self):
        demo(self.root)
        self.report(write_pairs=True)
        pairs = self.root / "report/pairs.jsonl"
        with self.assertRaisesRegex(ValueError, "人工标注"):
            analyze(pairs, load_rules(), [90])
        items = [json.loads(line) for line in pairs.read_text().splitlines()]
        for item in items:
            item["duplicate"] = int(item["history"]["asset_id"] in ("A", "A2"))
        annotated = self.root / "labeled.jsonl"
        annotated.write_text("".join(json.dumps(item) + "\n" for item in items))
        report = analyze(annotated, load_rules(), [90, 97])
        self.assertEqual(report["modes"]["overall"]["baseline"]["tp"], 2)
        self.assertEqual(report["modes"]["visual_context"]["baseline"]["evaluated"], 1)
        self.assertEqual(report["modes"]["overall"]["sweep"][1]["fn"], 2)
        self.assertEqual(len(report["modes"]["overall"]["ablation"]), 8)

    def test_500_records_exhaustive_counts_match_known_vectors(self):
        data = [record(str(i), sim=.93 if i % 5 == 0 else .4, cid=str(i % 250)) for i in range(500)]
        write(self.h, data, size=73)
        write(self.q, [record("Q"), record("Q2", missing=("script",))])
        a, b = self.report(block_size=31, top_k=3)
        for item, mode in [(a, "overall"), (b, "visual_context")]:
            self.assertEqual(item["eligible_ids"], 500)
            self.assertEqual(item["metrics"][mode]["high_ids"], 100)
            self.assertEqual(item["metrics"][mode]["high_files"], 50)
            self.assertEqual(len(item["matches"][mode]), 3)

    def test_invalid_snapshot_versions_and_unmatched_query(self):
        write(self.h, [record("a")])
        write(self.q, [record("b")], revision="old")
        with self.assertRaisesRegex(ValueError, "understanding_version"):
            self.report()
        with self.assertRaisesRegex(ValueError, "指定"):
            evaluate(self.h, self.h, self.root / "out")
        with self.assertRaisesRegex(ValueError, "不存在"):
            evaluate(self.h, self.h, self.root / "out", selected=["missing"])
        self.assertFalse((self.root / "out").exists())
        path = self.h / "manifest.json"
        manifest = snapshot.read(path)
        del manifest["dims"]["solution"]
        snapshot.save(path, manifest)
        with self.assertRaisesRegex(ValueError, "不兼容"):
            snapshot.verify(self.h)

    def test_scope_album_breakdown_dedup_and_missing_denominators(self):
        write(self.q, [record("Q", scope_id="A", available_from=100)])
        write(self.h, [
            record("old", scope_id="A", cid="shared", sim=.98, available_from=10),
            record("old", scope_id="A", cid="shared", sim=.94, available_from=20, version="2"),
            record("near", scope_id="A", cid="shared", album_id="8", sim=.97, available_from=10),
            record("far", scope_id="A", album_id="8", sim=.1, available_from=15),
            record("silent", scope_id="A", album_id="8", missing=("script",), available_from=12),
            record("future", scope_id="A", album_id="8", available_from=100),
            record("unverified", scope_id="A", album_id="8"),
            record("private", scope_id="B", available_from=1),
            record("default", available_from=1),
            record("Q", scope_id="A", album_id="9", available_from=5),
        ], size=2)
        a, = self.report(block_size=1, top_k=1)
        b, = self.report("wide", block_size=512, top_k=8)
        self.assertEqual(a["scopes"], b["scopes"])
        whole, same, cross = [a["scopes"][k] for k in ("global", "same_album", "cross_album")]
        self.assertEqual([s["eligible_ids"] for s in (whole, same, cross)], [4, 1, 3])
        self.assertEqual([s["unknown_time_rows"] for s in (whole, same, cross)], [1, 0, 1])
        self.assertEqual(whole["metrics"], a["metrics"])
        m = whole["metrics"]["overall"]
        self.assertEqual((m["high_ids"], m["high_id_rate"], m["coverage_rate"]), (2, 2/3, 3/4))
        self.assertEqual((m["high_files"], m["evaluated_files"], m["high_file_rate"]), (1, 2, .5))
        self.assertEqual(same["metrics"]["overall"]["high_id_rate"], 1)
        self.assertEqual(cross["metrics"]["overall"]["high_id_rate"], .5)
        self.assertEqual(cross["metrics"]["visual"]["high_id_rate"], 2/3)
        self.assertIsNone(same["metrics"]["visual_context"]["high_id_rate"])
        with (self.root / "report/summary.csv").open(encoding="utf-8-sig") as src:
            row = next(csv.DictReader(src))
        self.assertEqual(float(row["cross_album_overall_high_id_rate"]), .5)
        self.assertEqual(row["same_album_visual_context_high_id_rate"], "")

    def test_selected_queries_never_compare_even_in_separate_blocks(self):
        write(self.h, [record("q1"), record("q2", album_id="8"), record("history", album_id="9"),
                       record("private", scope_id="private")])
        out = self.root / "result"
        evaluate(self.h, self.h, out, selected=["q1", "q2"], batch_size=1, block_size=1, write_pairs=True)
        pairs = [json.loads(line) for line in (out / "pairs.jsonl").read_text().splitlines()]
        self.assertEqual([r["history"]["asset_id"] for r in pairs], ["history", "history"])
        for line in (out / "details.jsonl").read_text().splitlines():
            item = json.loads(line)
            self.assertEqual(item["scopes"]["cross_album"]["eligible_ids"], 1)
            self.assertEqual(item["scopes"]["same_album"]["eligible_ids"], 0)
            self.assertIsNone(item["scopes"]["same_album"]["metrics"]["overall"]["coverage_rate"])
