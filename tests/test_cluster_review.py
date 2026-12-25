"""近重复分组、逐日回看、配置、演示清单和独立 DMP 发布。"""
import csv
from datetime import date, datetime
import io
import json
import math
import os
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests.test_clustering import EXTRAS
from tests.test_storage import Bucket
from tools import album_demo
from tools.demo_snapshot import record, write
from xwsem.clustering.config import configure
from xwsem.clustering.graph import neighbors
from xwsem.clustering.publish import publish
from xwsem.clustering.report import cluster
from xwsem.clustering.review import review
from xwsem.clustering.selection import filters, select
from xwsem.evaluation.scoring import load_rules
from xwsem.evaluation.similarity import Snapshot
from xwsem.layout import BEIJING
from xwsem.resources import ROOT


def clip(aid, day, angle=0, text="", **kwargs):
    when = int(datetime(2026, 12, day, tzinfo=BEIJING).timestamp())
    row, item = record(str(aid), create_time=when, sim=math.cos(math.radians(angle)), **kwargs)
    if text:
        item["facts"]["script"] = text
    return row, item


class ReviewTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "snapshot"
        self.out = self.root / "report"
        self.rules = load_rules()
        self.config = self.root / "clustering.json"

    def run_review(self, *entries):
        write(self.source, entries)
        records = []
        criteria = filters(None, None, None, (), (), None, (), (), ())
        select(Snapshot.load(self.source), criteria, self.root, records=records, max_records=10)
        self.out.mkdir()
        config = configure(None, self.rules, "all")[2]
        return review(self.out, records, self.rules, config)

    def test_pair_survives_without_transitive_merge(self):
        # AB、BC 均为 94 分，AC 仅 77 分。C 命中昨天的 B，但不能加入 A 的组。
        result = self.run_review(clip(3, 11, 40), clip(1, 9), clip(2, 10, 20))
        self.assertEqual([r["group"] for r in result["assets"]], [1, 1, None])
        self.assertEqual([r["hits"] for r in result["days"]], [0, 1, 1])
        self.assertEqual(result["summary"]["grouped"], 2)
        self.assertEqual([r["reference"] for r in result["pairs"] if r["history"]], [0, 1])

    def test_same_day_only_in_groups_and_aliases(self):
        result = self.run_review(clip(1, 9), clip(2, 11, 90), clip(3, 11, 90),
                                 clip(4, 12, 90, cid="2", album_id="8"))
        self.assertEqual(result["summary"]["exact"], 1)
        self.assertEqual(result["summary"]["grouped"], 3)
        self.assertEqual([d["total"] for d in result["days"]], [1, 0, 2, 1])
        self.assertEqual([d["hits"] for d in result["days"]], [0, 0, 0, 1])
        self.assertIsNone(result["days"][0]["rate"])
        self.assertEqual(result["summary"]["rate"], 1/3)
        for p in result["pairs"]:
            if p["history"]:
                self.assertLess(result["assets"][p["reference"]]["date"], result["assets"][p["query"]]["date"])

    def test_no_script_missing_and_unknown(self):
        result = self.run_review(clip(1, 9, missing=["script"]), clip(2, 10),
                                 clip(3, 11, missing=["script"]))
        self.assertEqual(result["summary"]["groups"], 0)
        self.assertEqual(result["summary"]["unknown"], 1)
        self.assertEqual(result["summary"]["high"], 1)
        self.assertEqual(result["summary"]["evaluated"], 1)

    def test_transcript_probes_do_not_decide(self):
        prefix = "先看看一道函数题" * 5
        result = self.run_review(clip(1, 9, text=prefix), clip(2, 10, 90, text=prefix+"。"),
                                 clip(3, 10, 90, text=prefix+"换一种方法"))
        d = result["days"][1]
        self.assertEqual((d["asr_same"], d["asr_opening"], d["hits"]), (1, 1, 0))

    def test_config_overrides_and_custom_coverage(self):
        spec = dict(schema_version=1, defaults=dict(neighbors=8),
                    views={"intro": dict(label="开场与痛点", channels={"hook": .4, "pain": .6},
                                         min_score=81, resolutions={"medium": .75})})
        self.config.write_text(json.dumps(spec))
        profiles, _, _ = configure(self.config, self.rules, "overall,intro", neighbors=3)
        self.assertEqual(profiles["intro"]["neighbors"], 3)
        self.assertEqual(profiles["overall"]["min_score"], 70)
        self.assertEqual(profiles["intro"]["resolutions"]["medium"], .75)
        write(self.source, [clip(1, 9, missing=["hook"]), clip(2, 10), clip(3, 11)])
        _, data, _ = select(Snapshot.load(self.source), filters(None, None, None, (), (), None, (), (), ()), self.root)
        valid, ids, _, _ = neighbors(data, "intro", dict(self.rules, cluster_views=profiles), 3, 5000)
        self.assertEqual(valid.tolist(), [False, True, True])
        self.assertEqual(ids[1, 0], 2)
        for bad in [{"overall": {"channels": {"pain": 1}}}, {"hook": {"min_size": 1}},
                    {"extra": {"label": "无效", "channels": {"unknown": 1}}}]:
            self.config.write_text(json.dumps(dict(schema_version=1, views=bad)))
            with self.assertRaises(ValueError):
                configure(self.config, self.rules, "extended")

    def test_filter_boundaries_and_bom(self):
        path = self.root / "finished.csv"
        with path.open("w", encoding="utf-8-sig", newline="") as dst:
            writer = csv.writer(dst)
            writer.writerow(["album_id", "asset_id", "create_time", "file_pid", "asr_result"])
            for i, (album, day) in enumerate([("384", 8), ("384", 9), ("99", 10), ("384", 23), ("384", 24)]):
                writer.writerow([album, str(900000000000000001 + i), clip(i, day)[0]["create_time"],
                                 "test.mp4", '多行,\n"引号"'])
        args = SimpleNamespace(album_id="384", start_date=date(2026,12,9), end_date=date(2026,12,23))
        out = io.StringIO()
        result = album_demo.select_csv(path, args, out)
        self.assertEqual((result["total"], result["baseline"]), (2, 1))
        out.seek(0)
        self.assertEqual([r["asset_id"] for r in csv.DictReader(out)],
                         ["900000000000000002", "900000000000000004"])

    @unittest.skipUnless(EXTRAS, "需安装 cluster 可选依赖")
    def test_report_quality_and_immutable_publication(self):
        write(self.source, [clip(1, 9), clip(2, 10, 15), clip(3, 11, 30), clip(4, 12, 45)])
        cluster(self.source, self.out, views="overall,hook", review=True, exact_limit=0, min_size=2, html_limit=1)
        m = json.loads((self.out / "manifest.json").read_text())
        self.assertEqual(m["review"]["total"], 4)
        self.assertEqual(m["results"]["hook"]["ann"]["recall_at_k"], 1)
        self.assertIn("stability_ari", m["results"]["overall"]["levels"]["medium"])
        self.assertIn("threshold_ari", m["results"]["overall"]["levels"]["medium"])
        detail = json.loads((self.out / "clusters.jsonl").read_text().splitlines()[0])
        self.assertLessEqual(detail["p10"], detail["mean"])
        self.assertLessEqual(detail["high_rate"], 1)
        remote = Bucket()
        (self.out / "unrelated.mp4").write_text("private")
        with patch.dict(os.environ, XWSEM_READBACK="cos", XWSEM_OUTPUT_PREFIX="xwsem/demo/album384",
                        XWSEM_STORAGE_CONFIG=str(ROOT / "tests/fixtures/storage.json")), \
                patch("xwsem.snapshot.cos_client", return_value=remote):
            receipt = publish(self.out)
            self.assertEqual(receipt, publish(self.out))
            self.assertEqual(receipt["verified"], 9)
            self.assertTrue(all(k.startswith("xwsem/demo/album384/clusters/") for k in remote.objects))
            self.assertTrue(list(remote.objects)[-1].endswith("manifest.json"))
            remote.corrupt = "review_pairs.csv"
            with self.assertRaises(OSError):
                publish(self.out)
            (self.out / "review_pairs.csv").write_text("changed")
            with self.assertRaisesRegex(ValueError, "校验"):
                publish(self.out)

    @unittest.skipUnless(EXTRAS, "需安装 cluster 可选依赖")
    def test_csv_first_library_review(self):
        from tests.test_csv_import import CsvFirstTest
        fixture = CsvFirstTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.submit()
        result = cluster(fixture.f.lib, self.out, views="extended", review=True)
        self.assertEqual(result["review"]["total"], 2)
        self.assertEqual(result["review"]["baseline"], 1)
        self.assertEqual(len(result["views"]), 12)
        def fetch(row, target):
            target.write_bytes(b"test")
            return row["content_id"], 4
        with patch.dict(os.environ, XWSEM_DATA_ROOT=str(fixture.f.root)), patch("xwsem.media.Media") as media:
            media.return_value.fetch.side_effect = fetch
            album_demo.previews(self.out, 1)
        videos = {p.stem for p in (self.out.parent / "previews").glob("*.mp4")}
        with (self.out / "review_pairs.csv").open(encoding="utf-8-sig") as src:
            pair = next(csv.DictReader(src))
        self.assertEqual(videos, {pair["content_id"], pair["reference_content_id"]})

    def test_launcher_isolated_and_offline(self):
        args = SimpleNamespace(album_id="384", start_date=date(2026, 12, 9), end_date=date(2026, 12, 23),
                               input=self.root / "finished.csv", views="extended", resolution="all",
                               report_only=False, local_only=False, dry_run=False, rules=None,
                               preview_pairs=0, cluster_config=None)
        (self.root / "weights").mkdir()
        t = clip(1, 10)[0]["create_time"]
        args.input.write_text(f"album_id,asset_id,create_time,file_pid\n384,111,{t},one.mp4\n99,222,{t},two.mp4\n")
        calls = []
        def launch(cmd, **kwargs):
            calls.append(cmd)
            if cmd[1] == "cluster":
                folder = Path(cmd[cmd.index("--output")+1])
                folder.mkdir()
                (folder / "manifest.json").write_text('{"assets":1,"review":{"baseline":1}}')
            return SimpleNamespace(returncode=0)
        with patch.dict(os.environ, XWSEM_DATA_ROOT=str(self.root), XWSEM_OUTPUT_PREFIX="private",
                        XWSEM_STORAGE_CONFIG=str(ROOT / "tests/fixtures/storage.json"),
                        XWSEM_EXPORT_CONFIG=str(ROOT / "tests/fixtures/export.json")), \
                patch("tools.album_demo.subprocess.run", side_effect=launch):
            album_demo.run(args)
            self.assertIn("--offline-models", calls[0])
            self.assertIn("--local-only", calls[0])
            self.assertNotIn("222", Path(calls[0][3]).read_text())
            self.assertEqual(calls[-1][1], "cluster-publish")
            self.assertEqual(os.environ["XWSEM_READBACK"], "cos")
            self.assertTrue(os.environ["XWSEM_OUTPUT_PREFIX"].startswith("private/demo/album384/"))
            self.assertFalse((self.root / "library").exists())
