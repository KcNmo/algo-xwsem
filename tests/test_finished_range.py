"""成片创建范围与同步窗口分开验证，所有数据来自 SQLite 和本地测试替身。"""
from contextlib import nullcontext
import json
import os
import unittest
from unittest.mock import patch

from tests import test_sync
from tests.test_csv_import import csv_bytes
from tools import batches, csv_import, export_snapshot, phase1_artifacts, uda
from xwsem import records, snapshot
from xwsem.features.reader import lines
from xwsem.features.sync import compact, initialize, restore_state
from xwsem.finished_range import FinishedRange
from xwsem.resources import ROOT


class RangeTest(unittest.TestCase):
    def test_manual_sql_and_default_config_have_same_inclusive_dates(self):
        config = export_snapshot.load_config(ROOT / "configs/defaults/export.json")
        dates = FinishedRange.from_config(config)
        self.assertEqual(dates.record(), dict(start_date="2026-12-09", end_date="2026-12-23"))
        self.assertEqual(dates.start_s, 1796745600)
        self.assertEqual(dates.end_s - dates.start_s, 15 * 86400)
        for t, expected in ((dates.start_s-1, False), (dates.start_s, True),
                            (dates.end_s-1, True), (dates.end_s, False)):
            self.assertEqual(dates.includes(dict(kind="finished", create_time=t)), expected)
        manual = (ROOT / "docs/xwsem-finished-snapshot-range.spark.sql").read_text().splitlines()
        for key, value in dates.record().items():
            self.assertIn(f"SET xwsem.{key}={value};", manual)

    def test_daily_sql_still_exports_all_dates(self):
        sql = (ROOT / "docs/xwsem-finished-snapshot-df.spark.sql").read_text()
        for value in export_snapshot.load_config(ROOT / "configs/defaults/export.json")["finished_time_range"].values():
            self.assertNotIn(value, sql)
        self.assertNotIn("start_date", sql)
        self.assertNotIn("end_date", sql)
        self.assertIn("snapshot_rows", sql)
        self.assertIn("snapshot_dt", sql)
        self.assertNotIn("derived_video_id", sql)

    def test_validation_and_open_ends(self):
        for invalid in [None, "2026", [], {"from": "2026-01-01"}, {"end_date": False},
                        {"start_date": "2026-02-29"}, {"start_date": "20261201"},
                        {"start_date": "2026-12-01", "end_date": "2026-11-30"}]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                FinishedRange.from_config(dict(finished_time_range=invalid))
        self.assertEqual(FinishedRange.from_config(dict(finished_time_range=dict(start_date=None, end_date=None))),
                         FinishedRange.from_config({}))
        dates = FinishedRange.from_config(dict(finished_time_range=dict(end_date="1970-01-01")))
        self.assertEqual(dates.end_s, 57600)
        self.assertTrue(dates.includes(dict(kind="finished", create_time=57599)))
        self.assertFalse(dates.includes(dict(kind="finished", create_time=57600)))
        self.assertTrue(dates.includes(dict(kind="segment")))
        for bad in [None, True, "1", 1.5]:
            with self.assertRaisesRegex(ValueError, "create_time"):
                dates.includes(dict(kind="finished", create_time=bad))


class RangeFlowTest(unittest.TestCase):
    def setUp(self):
        self.task = test_sync.DailyTest()
        self.addCleanup(self.task.doCleanups)
        self.task.setUp()
        self.job = self.task.job
        self.root = self.job.root
        self.db = self.task.db
        self.export = self.task.exporter.export
        config = self.root / "export.json"
        self.value = dict(start_date="2024-02-29", end_date="2024-02-29")
        snapshot.save(config, dict(export_snapshot.load_config(export_snapshot.CONFIG), finished_time_range=self.value))
        self.enterContext(patch.object(export_snapshot, "CONFIG", config))
        self.enterContext(patch.dict(os.environ, XWSEM_EXPORT_CONFIG=str(config), XWSEM_DATA_ROOT=str(self.root)))
        self.dates = FinishedRange.configured()
        start, end = self.dates.start_s, self.dates.end_s
        self.assertEqual(end - start, 86400)
        self.cutoff = end + 10
        self.db.executemany("UPDATE tblXwFinishedVideo SET create_time=?,update_time=? WHERE id=?",
                            [(t, t, i) for i, t in enumerate((start-1, start, end-1, end), 1)])

    def test_full_estimate_legacy_export_and_cutoff(self):
        opts = ["--all-albums", "--cutoff-s", self.cutoff, "--page-size", 1]
        estimate = self.export(*opts, "--dry-run")
        self.assertEqual(estimate["finished_time_range"], self.value)
        self.assertEqual(estimate["by_kind"]["finished"]["rows_expected"], 2)
        self.assertEqual(estimate["by_kind"]["segment"]["rows_expected"], 2)
        actual = self.export(*opts, "--output", self.task.full)
        self.assertEqual(actual["totals"], estimate["totals"])
        self.assertEqual([r["asset_id"] for r in lines(self.task.full)], ["102", "103", "41", "44"])
        earlier = self.export(*opts, "--cutoff-s", self.dates.end_s - 1, "--kind", "finished", "--dry-run")
        self.assertEqual(earlier["totals"]["rows_expected"], 1)
        self.assertNotIn("finished_time_range", self.export(*opts, "--kind", "segment", "--dry-run"))
        with (self.root / "legacy.jsonl").open("w") as dst:
            export_snapshot.export(self.task.exporter.cur, [7], self.cutoff, dst)
        self.assertEqual(list(lines(self.root / "legacy.jsonl")), list(lines(self.task.full)))

    def test_raw_plan_run_and_resume(self):
        self.job.write(*(dict(kind="finished", asset_id=str(i), album_id="7", version="1", file_pid=str(i),
                              create_time=t) for i, t in enumerate(
                                  [self.dates.start_s-1, self.dates.start_s, self.dates.end_s-1, self.dates.end_s])))
        report, opts = self.job.plan(self.job.raw, "base", None, dates=self.dates)
        self.assertEqual((report["total"], report["skipped_by_date"]), (2, 2))
        self.job.execute("limited", dates=self.dates, **opts)
        self.assertCountEqual(self.job.downloads, ["1", "2"])
        self.job.downloads.clear()
        self.job.execute("limited", dates=self.dates, **opts)
        other = FinishedRange(start=self.dates.start)
        with self.assertRaisesRegex(ValueError, "时间范围"):
            self.job.execute("limited", dates=other, **opts)
        self.job.write(dict(kind="finished", asset_id="1", album_id="7", version="1", create_time=0))
        with self.assertRaisesRegex(ValueError, "范围外"):
            self.job.execute("empty", dates=self.dates)
        self.assertFalse(self.job.downloads)

    def test_segment_only_library_ignores_finished_bounds(self):
        self.export("--all-albums", "--kind", "segment", "--output", self.task.full)
        work = self.job.execute("segments", path=self.task.full, dates=self.dates)
        state = initialize(self.task.lib, work, self.task.full.with_suffix(".summary.json"),
                           expected_dates=self.dates)
        self.assertEqual(state["rows"], 2)
        self.assertNotIn("finished_time_range", state)
        self.task.kind = "segment"
        updated = self.task.apply(self.task.export(reconcile=True), expected_dates=self.dates)
        self.assertEqual(updated["rows"], 2)
        self.assertNotIn("finished_time_range", updated)

    def init(self):
        self.task.kind = "finished"
        with patch.object(export_snapshot, "snapshot_cursor", return_value=nullcontext(self.task.exporter.cur)):
            path = batches.freeze(self.root, ["--all-albums", "--kind", "finished"], self.cutoff)
        phase1_artifacts.check()
        work = self.job.execute("first", path=path, dates=self.dates)
        state = initialize(self.task.lib, work, path.with_suffix(".summary.json"))
        self.assertEqual(state["finished_time_range"], self.value)
        self.assertCountEqual(self.job.downloads, ["B", "C"])
        self.job.downloads.clear()

    def test_late_audio_delete_new_album_reconcile_and_restore(self):
        self.init()
        self.db.execute("UPDATE tblXwFinishedVideo SET audio_update_time=?", (self.cutoff,))
        self.db.execute("UPDATE tblXwFinishedVideo SET deleted=1 WHERE id=3")
        self.db.execute("INSERT INTO tblXwAlbum VALUES (11,0)")
        self.db.executemany("INSERT INTO tblXwFinishedVideo(id,video_id,album_id,file_pid,create_time) "
                            "VALUES (?,?,11,'new',?)", [(5, 105, self.dates.start_s), (6, 106, 10)])
        delta = self.task.export(self.cutoff+1)
        self.assertEqual([(r["asset_id"], r["op"]) for r in lines(delta)],
                         [("102", "upsert"), ("103", "remove"), ("105", "upsert")])
        state = self.task.apply(delta, evaluate_changes=False)
        self.assertEqual(state["last_success_s"], self.cutoff+1)
        self.assertEqual(state["rows"], 2)
        self.assertEqual(self.job.downloads, ["new"])
        recon = self.task.export(self.cutoff+2, reconcile=True)
        self.assertEqual([r["asset_id"] for r in lines(recon)], ["102", "103", "105"])
        self.task.apply(recon, evaluate_changes=False)
        compact(self.task.lib, part_rows=1)
        self.task.state.unlink()
        self.assertEqual(restore_state(self.task.lib)["finished_time_range"], self.value)

    def test_mysql_reconcile_does_not_drop_csv_outside_query_range(self):
        self.init()
        path = self.root / "extra.csv"
        path.write_bytes(csv_bytes(dict(row_id="1", album_id="7", asset_id="101", version="3",
                                        file_pid="A.mp4", create_time=self.dates.start_s - 1,
                                        update_time=self.dates.start_s - 1)))
        result = uda.process(self.root, export_snapshot.load_config(export_snapshot.CONFIG), self.job.cfg,
                             csv_request=csv_import.request_for(local=path), source=self.job.source,
                             worker_class=self.job.start)
        self.assertEqual((result["rows"], result["last_success_s"]), (3, self.cutoff))
        self.assertEqual(result["finished_coverage"], [self.value])
        after = self.task.apply(self.task.export(self.cutoff + 1, reconcile=True), evaluate_changes=False)
        self.assertEqual((after["rows"], after["stats"]["removed"]), (3, 0))
        self.assertEqual(after["csv"], result["csv"])

    def test_reject_changed_range_before_export_retry_and_commit(self):
        self.init()
        before = self.task.state.read_bytes()
        with patch.object(export_snapshot, "snapshot_cursor", return_value=nullcontext(self.task.exporter.cur)):
            frozen = batches.delta(self.root, self.task.state, cutoff=self.cutoff+2)
        cfg = export_snapshot.load_config(export_snapshot.CONFIG)
        cfg["finished_time_range"]["end_date"] = None
        snapshot.save(export_snapshot.CONFIG, cfg)
        with self.assertRaisesRegex(ValueError, "时间范围"):
            phase1_artifacts.check()
        with self.assertRaisesRegex(ValueError, "时间范围"):
            self.task.export(self.cutoff+4, reconcile=True)
        with self.assertRaisesRegex(ValueError, "时间范围"):
            batches.delta(self.root, self.task.state, cutoff=self.cutoff+5)
        with self.assertRaisesRegex(ValueError, "时间范围"):
            self.task.apply(frozen, expected_dates=FinishedRange.configured())
        manual = self.root / "manual.jsonl"
        self.export("--all-albums", "--kind", "finished", "--start-s", self.cutoff, "--reconcile",
                    "--cutoff-s", self.cutoff+3, "--output", manual)
        with self.assertRaisesRegex(ValueError, "时间范围"):
            self.task.apply(manual)
        self.assertEqual(self.task.state.read_bytes(), before)
        self.assertFalse(self.job.downloads)

    def test_reject_out_of_range_upsert_with_consistent_hashes(self):
        self.init()
        self.db.execute("UPDATE tblXwFinishedVideo SET update_time=? WHERE id=2", (self.cutoff,))
        path = self.task.export(self.cutoff+1)
        row, = lines(path)
        path.write_text(json.dumps(dict(row, create_time=self.dates.end_s)) + "\n")
        meta = path.with_suffix(".summary.json")
        report = snapshot.read(meta)
        del report["summary_sha256"]
        report["sha256"] = records.sha(path)
        snapshot.save(meta, dict(report, summary_sha256=records.digest(report)))
        with self.assertRaisesRegex(ValueError, "范围外"):
            self.task.apply(path)
        self.assertFalse(self.job.downloads)
        self.assertEqual(snapshot.read(self.task.state)["last_success_s"], self.cutoff)
