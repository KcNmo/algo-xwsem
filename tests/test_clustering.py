"""模拟快照覆盖筛选、完整性、评分与报告。只装基础依赖时也检查近邻口径。"""
import csv
from datetime import datetime
from importlib.util import find_spec
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np

from tools.demo_business import sample, math
from tools.demo_snapshot import record, write
from xwsem.clustering import VIEWS
from xwsem.clustering.graph import neighbors, pair_scores
from xwsem.clustering.report import cluster
from xwsem.clustering.statistics import breakdown, summarize
from xwsem.evaluation.scoring import load_rules, score
from xwsem.layout import BEIJING
from xwsem.records import DIMS, sha

EXTRAS = all(find_spec(name) for name in ("faiss", "umap", "leidenalg"))


class GraphTest(unittest.TestCase):
    def setUp(self):
        rng = np.random.default_rng(149)
        self.data = {}
        for k, dim in DIMS.items():
            v = rng.uniform(size=(12, dim)).astype(np.float32)
            self.data[k] = v / np.linalg.norm(v, axis=1, keepdims=True)
        self.data["script"][0:3] = np.nan
        self.data["proof"][3] = np.nan
        self.rules = load_rules()
        self.rules["calibration"]["creative_idea"] = [[0, 0], [.8, .5], [1, 1]]

    def test_matches_existing_scores_and_excludes_self(self):
        raw = {k: v @ v.T for k, v in self.data.items()}
        values = score(raw, self.rules)[0]
        for view in VIEWS:
            valid, ids, scores, methods = neighbors(self.data, view, self.rules, 3, 5000)
            self.assertEqual(methods, ["exact"])
            self.assertEqual(sum(valid), 9 if view == "script" else 12)
            for i, row in enumerate(ids):
                for j, s in zip(row, scores[i]):
                    if j == -1:
                        self.assertFalse(np.isfinite(s))
                        continue
                    self.assertNotEqual(i, j)
                    if view == "overall":
                        self.assertEqual(i < 3, j < 3)
                    expected = values["visual_context" if view == "overall" and i < 3 else view][i, j]
                    self.assertAlmostEqual(s, expected, delta=.0001)
                    self.assertAlmostEqual(pair_scores(self.data, [i], [j], view, self.rules)[0], expected, delta=.0001)

    @unittest.skipUnless(EXTRAS, "需安装 cluster 可选依赖")
    def test_ann_reranks_using_same_scores(self):
        for view in ("overall", "creative", "visual"):
            exact = neighbors(self.data, view, self.rules, 4, 100)
            ann = neighbors(self.data, view, self.rules, 4, 0)
            self.assertEqual(ann[-1], ["hnsw"])
            np.testing.assert_array_equal(ann[1], exact[1])
            np.testing.assert_allclose(ann[2], exact[2], atol=.0001)

    def test_file_weighting_and_calendar(self):
        aliases = [dict(album="7", date="2026-12-01"), dict(album="8", date="2026-12-01")]
        f = dict(aliases=aliases, subjects=[], keywords=["同一主题"], setting=None, knowledge_points=[], missing=[])
        files = [f]*11 + [dict(f, aliases=[dict(album="7", date="2026-12-03")])]
        labels = np.array([1]*6+[2]*4+[0,2])
        rows, stats, matrix, _ = summarize(files, self.data, self.rules, "visual", labels, 42)
        self.assertEqual(rows[0]["files"], 6)
        self.assertEqual(rows[0]["assets"], 12)
        self.assertEqual(rows[0]["pairs"], 15)
        self.assertEqual(stats["top1"], .5)
        self.assertEqual(stats["effective"], 121/61)
        self.assertEqual(stats["outliers"], 1)
        self.assertEqual(matrix[0][0], 100)
        counts = breakdown(files, labels, 2)
        self.assertEqual(counts["date_counts"], [[6, 0, 0], [4, 0, 1]])
        self.assertEqual(counts["album_counts"], [[6, 6], [5, 4]])


@unittest.skipUnless(EXTRAS, "需安装 cluster 可选依赖")
class ReportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "snapshot"
        self.out = self.root / "report"

    def report(self, **kwargs):
        cluster(self.source, self.out, **kwargs)
        m = json.loads((self.out / "manifest.json").read_text())
        self.assertEqual(len(m["checksums"]), 5)
        for name, expected in m["checksums"].items():
            self.assertEqual(sha(self.out / name), expected)
        return m

    def members(self):
        with (self.out / "cluster_members.csv").open(encoding="utf-8-sig") as f:
            return list(csv.DictReader(f))

    def test_scope_time_aliases_and_education(self):
        day = int(datetime(2026, 12, 8, tzinfo=BEIJING).timestamp())
        entries = []
        for i in range(7):
            row, item = sample(0, str(i), math, .96, {}, cid="same" if i in (1, 2) else None)
            row.update(create_time=day + [-1, 0, 86399, 86400, 15, 10, 5][i], scope_id="B" if i == 6 else "A")
            if i == 4:
                row["revoked"] = True
            if i == 5:
                row["available_to"] = day
            entries.append((row, item))
        write(self.source, entries)
        with self.assertRaisesRegex(ValueError, "授权域"):
            cluster(self.source, self.out)
        with self.assertRaisesRegex(ValueError, "没有可用"):
            cluster(self.source, self.out, subject=["英语"])
        self.assertFalse(self.out.exists())
        path = self.root / "ids"
        path.write_text("0\n2\n3\n4\n5\n6\n")
        m = self.report(start_date="2026-12-08", end_date="2026-12-08", scope_id="A", album_id=["70"],
                        asset_id=["1"], asset_list=path, subject=["数学"], knowledge_point=["鸡兔同笼"],
                        education_stage=["小学"], views="overall")
        self.assertEqual((m["assets"], m["files"]), (2, 1))
        self.assertEqual([r["asset_id"] for r in self.members()], ["1", "2"])
        self.assertIsNone(json.loads((self.out / "coordinates.jsonl").read_text())["xy"])
        with self.assertRaises(FileExistsError):
            cluster(self.source, self.out)

    def test_missing_features_and_escaping(self):
        entries = [record(str(i), missing=("script",)) for i in range(4)]
        for _, item in entries:
            item["facts"]["fields"]["presentation"]["setting"] = "=bad</script><script>"
        write(self.source, entries)
        m = self.report(views="script,visual")
        stats = m["results"]["script"]["levels"]["medium"]
        self.assertEqual(stats["missing"], 4)
        self.assertEqual(stats["outliers"], 0)
        self.assertIsNone(stats["outlier_rate"])
        self.assertEqual([r["cluster_id"] for r in self.members()], ["-1"]*4+["1"]*4)
        self.assertNotIn("=bad</script>", (self.out / "cluster_report.html").read_text())
        self.assertIn("'=bad", (self.out / "cluster_summary.csv").read_text(encoding="utf-8-sig"))

    def test_sample_only_limits_html(self):
        write(self.source, [record(str(i), sim=.99 if i < 5 else 0) for i in range(10)])
        m = self.report(views="visual", html_limit=4, resolution="all", neighbors=3)
        self.assertTrue(m["simulation"])
        self.assertEqual(m["html_files"], 4)
        self.assertEqual(len(self.members()), 30)
        self.assertEqual(m["results"]["visual"]["levels"]["medium"]["clusters"], 2)
        html = (self.out / "cluster_report.html").read_text()
        payload = json.loads(html.split('id="data">')[1].split("</script>")[0])
        self.assertEqual(len(payload["files"]), 4)
        level = payload["views"]["visual"]["levels"]["medium"]
        self.assertEqual(level["album_counts"], [[5], [5]])
        self.assertEqual(level["dates"], [])
        self.assertEqual(len(level["labels"]), 4)
        coordinates = (self.out / "coordinates.jsonl").read_text().splitlines()
        self.assertEqual(len(coordinates), 10)
        self.assertTrue(all(np.isfinite(json.loads(line)["xy"]).all() for line in coordinates))

    def test_library_index_and_readonly(self):
        from tests.test_sync import DailyTest
        job = DailyTest()
        self.addCleanup(job.doCleanups)
        job.setUp()
        job.init()
        before = sha(job.state)
        info = cluster(job.lib, self.out, asset_id=["101", "102"], views="visual")
        self.assertEqual(info["assets"], 2)
        self.assertEqual(before, sha(job.state))
        self.assertFalse(job.job.downloads)

    def test_invalid_input_leaves_no_result(self):
        write(self.source, [record("unsafe")])
        with self.assertRaisesRegex(ValueError, "近邻"):
            cluster(self.source, self.out, neighbors=1)
        (self.source / "part-000000" / "video.npy").write_bytes(b"broken")
        with self.assertRaisesRegex(ValueError, "校验"):
            cluster(self.source, self.out)
        self.assertFalse(self.out.exists())
