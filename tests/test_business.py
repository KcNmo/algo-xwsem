import csv
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from tools.demo_business import demo as business_demo
from tools.demo_snapshot import demo, record, write
from xwsem import snapshot
from xwsem.evaluation.business.decision import LEVELS, ACTIONS
from xwsem.evaluation.business.report import load_config, regenerate
from xwsem.evaluation.report import evaluate
from xwsem.evaluation.scoring import load_rules
from xwsem.records import sha


def payload(folder):
    html = (folder / "business_report.html").read_text(encoding="utf-8")
    data = html.split('id="payload">', 1)[1].split("</script>", 1)[0]
    return json.loads(data)


def csv_rows(folder):
    with (folder / "business_summary.csv").open(encoding="utf-8-sig", newline="") as src:
        return list(csv.DictReader(src))


class BusinessReportTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "test"
        self.h, self.q, self.out = [self.root / name for name in ("history", "queries", "report")]

    def run_report(self, **kwargs):
        evaluate(self.h, self.q, self.out, **kwargs)
        return payload(self.out)["items"]

    @unittest.skipUnless(shutil.which("node"), "安装 Node 后检查内嵌脚本语法")
    def test_generated_script_parses_offline(self):
        demo(self.root)
        self.run_report()
        html = (self.out / "business_report.html").read_text(encoding="utf-8")
        script = html.split("<script>", 1)[1].split("</script>", 1)[0]
        checked = subprocess.run(["node", "--check"], input=script, text=True, capture_output=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_simulated_batch_grades_actions_and_counts(self):
        business_demo(self.root)
        report = payload(self.out)
        self.assertTrue(report["settings"]["simulation"])
        self.assertTrue(report["settings"]["experimental"])
        items = report["items"]
        self.assertEqual(len(items), 14)
        self.assertEqual({r["level"] for r in items}, set(LEVELS))
        self.assertEqual({r["action"] for r in items}, set(ACTIONS))
        rows = csv_rows(self.out)
        self.assertEqual(len(rows), len(items))
        for row, item in zip(rows, items, strict=True):
            self.assertEqual(row["素材ID"], item["asset"])
            self.assertEqual(row["重复程度"], item["grade"])
            self.assertEqual(row["测试建议"], item["advice"])
            self.assertEqual(row["业务总结"], item["summary"])
            self.assertIn("模拟数据", row["数据说明"])
            self.assertNotIn("相似度分数", row)
            self.assertNotIn("cosine", item)
            self.assertNotIn("scores", item)
        self.assertEqual(items[0]["action"], "special")
        self.assertEqual(items[1]["action"], "variant")
        self.assertIn("同脚本重拍", items[1]["types"])
        self.assertIn("同教学方法不同案例", items[2]["types"])
        self.assertEqual(items[8]["types"], ["同案例不同讲解"])
        self.assertEqual(items[9]["types"], ["同卖点不同创意", "同知识点不同创意"])
        self.assertIn("跨学科创意复用", items[10]["types"])
        self.assertIn("同痛点不同解决方案", items[13]["types"])
        self.assertEqual(rows[8]["教育重复类型（供复核）"], "同案例不同讲解")
        self.assertEqual(rows[2]["教学方法对比"], "部分重合")
        self.assertEqual(rows[2]["知识点对比"], "不同")
        self.assertEqual(rows[10]["对照学科"], "数学")
        self.assertEqual(rows[12]["对照模型摘要"], "—")
        self.assertIn("公交车", rows[12]["模型摘要"])
        self.assertEqual(items[10]["action"], "review")
        self.assertEqual(items[10]["mode"], "画面与内容")
        self.assertEqual(items[12]["eligible"], 0)
        self.assertIsNone(items[12]["reference"])
        self.assertIsNone(items[6]["hits"])
        self.assertEqual(items[2]["hits"], 0)
        self.assertEqual(rows[6]["相似历史素材数"], "—")
        manifest = snapshot.read(self.out / "manifest.json")
        self.assertEqual(manifest["business"]["levels"], dict(high=3, exact=1, low=3, partial=5, unknown=2))
        self.assertEqual(manifest["batch_stats"], dict(total=14, evaluated=12, repeated=4,
                         coverage_rate=12/14, repeated_rate=4/14, evaluated_repeated_rate=4/12))
        self.assertEqual(sum(manifest["business"]["actions"].values()), len(items))
        for name in ("business_report.html", "business_summary.csv", "summary.csv", "details.jsonl"):
            self.assertEqual(sha(self.out / name), manifest["checksums"][name])

    def test_same_reference_and_aliased_file_count_independent_of_top_k(self):
        demo(self.root)
        item, = self.run_report(top_k=1, block_size=1)
        self.assertEqual((item["eligible"], item["evaluated"], item["hits"], item["files"]), (5, 4, 2, 1))
        self.assertEqual((item["hit_rate"], item["file_rate"]), (.5, 1/3))
        self.assertEqual(item["breakdown"][:3], [[2, 4, .5], [1, 3, 1/3], [1, 1, 1.]])
        row, = csv_rows(self.out)
        self.assertEqual(row["全库综合命中数"], "2")
        self.assertEqual(row["专辑内综合可比数"], "3")
        self.assertEqual(float(row["跨专辑综合命中比例"]), 1.)
        self.assertEqual(row["跨专辑画面与内容命中比例"], "—")
        self.assertEqual(item["reference"], "A")  # C has a higher visual score but no speech.
        self.assertIsNone(item["model_summary"])
        self.assertIsNone(item["ref_model_summary"])
        self.assertEqual({r["status"] for r in item["education_rows"]}, {"unknown"})
        self.assertIn("免费领取", item["summary"])
        self.assertIn("9.9元", item["summary"])
        self.assertIn("缺少可用口播", "".join(item["notes"]))
        out = self.root / "larger"
        evaluate(self.h, self.q, out, top_k=8, block_size=256)
        self.assertEqual(payload(self.out), payload(out))

    def test_same_file_takes_priority_even_with_insufficient_features(self):
        write(self.q, [record("q", cid="shared")])
        write(self.h, [record("a", cid="shared", missing=("script", "hook", "pain", "benefit",
                                                         "presentation", "solution", "story", "proof")),
                       record("z", sim=.99)])
        row, = self.run_report()
        self.assertEqual((row["level"], row["action"], row["reference"]), ("exact", "skip", "a"))
        self.assertEqual(row["basis"], "同一文件")
        self.assertEqual((row["hits"], row["files"]), (1, 1))
        self.assertEqual((row["evaluated"], row["hit_rate"]), (2, .5))

    def test_missing_speech_separate_and_uncertain_low_needs_review(self):
        write(self.q, [record("q"), record("q", version="2", missing=("script",))])
        write(self.h, [record("silent", sim=.98, missing=("script",)), record("different", sim=.32)])
        full, visual = self.run_report()
        self.assertEqual((full["level"], full["action"], full["hits"]), ("low", "review", 0))
        self.assertEqual(visual["action"], "review")
        self.assertEqual(visual["level"], "high")
        self.assertNotIn("口播", visual["overlap"] + visual["change"])
        self.assertEqual(next(r["status"] for r in visual["rows"] if r["key"] == "script"), "unknown")
        self.assertNotEqual(full["version"], visual["version"])

    def test_missing_reference_missing_time_and_unavailable_offer(self):
        write(self.q, [record("q", available_from=10), record("other", album_id="8", scope_id="private")])
        old = record("h", sim=.94, available_from=8)
        old[1]["facts"]["fields"]["conversion"]["offer"] = None
        write(self.h, [old, record("late"), record("other-h", album_id="8", missing=("script",))])
        main, no_ref = self.run_report()
        self.assertIn("版本时间", "".join(main["notes"]))
        self.assertNotIn("优惠", main["change"])
        self.assertEqual(main["action"], "revise")
        self.assertEqual(no_ref["level"], "unknown")
        self.assertIsNone(no_ref["files"])
        self.assertEqual(no_ref["rows"], [])

    def test_custom_thresholds_and_calibration_apply_to_business(self):
        demo(self.root)
        rules = load_rules()
        rules["thresholds"]["overall"] = 99
        rules["calibration"]["proof"] = [[0, 0], [1, .2]]
        snapshot.save(self.root / "custom.json", rules)
        item, = self.run_report(rules_path=self.root / "custom.json")
        self.assertEqual((item["level"], item["hits"]), ("partial", 0))
        self.assertEqual(next(r["status"] for r in item["rows"] if r["key"] == "proof"), "different")

    def test_regenerate_customized_from_verified_details_only(self):
        demo(self.root)
        self.run_report()
        prior = sha(self.out / "manifest.json")
        cfg = load_config()
        cfg.update(title="测试批次", page_size=1)
        cfg["actions"]["special"] = "单变量验证"
        path = self.root / "cfg.json"
        snapshot.save(path, cfg)
        out = self.root / "business"
        regenerate(self.out, out, path)
        self.assertEqual(payload(out)["settings"]["title"], "测试批次")
        self.assertEqual(csv_rows(out)[0]["测试建议"], "单变量验证")
        self.assertEqual(prior, sha(self.out / "manifest.json"))
        with self.assertRaises(FileExistsError):
            regenerate(self.out, out)
        cfg["page_size"] = 0
        snapshot.save(path, cfg)
        with self.assertRaisesRegex(ValueError, "行数"):
            regenerate(self.out, self.root / "failed", path)
        (self.out / "details.jsonl").write_text("{}")
        with self.assertRaisesRegex(ValueError, "校验"):
            regenerate(self.out, self.root / "failed")
        self.assertFalse((self.root / "failed").exists())

    def test_untrusted_text_kept_as_data_in_html_and_spreadsheet(self):
        text = "</script><h1>内容</h1> & 中文"
        q = record("  =1+2")
        q[1]["facts"]["fields"]["creative"]["creative_idea"] = text
        write(self.q, [q])
        write(self.h, [record("@old")])
        item, = self.run_report()
        self.assertEqual(item["subject"], text)
        self.assertNotIn(text, (self.out / "business_report.html").read_text())
        row, = csv_rows(self.out)
        self.assertEqual(row["素材ID"], "'  =1+2")
        self.assertEqual(row["对照素材ID"], "'@old")
