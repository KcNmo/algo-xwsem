"""真实清单、索引和发布协议。COS、模型及原片读取使用内存替身。"""
from datetime import datetime
import json
import os
from unittest import TestCase
from unittest.mock import patch

from tests import test_export, test_features, test_storage, test_download_uda
from tools import export_snapshot, uda
from xwsem import cli, pipeline, snapshot
from xwsem.features.index import Library
from xwsem.features.release import pointer, verify_release
from xwsem.features.sync import compact, initialize, restore_state
from xwsem.finished_range import BEIJING, FinishedRange, coverage
from xwsem.records import encode
from xwsem.resources import ROOT


def video(n, day, **fields):
    created = int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=BEIJING).timestamp())
    return test_features.asset(n, **dict(dict(row_id=str(n), file_type="video", create_time=created,
            update_time=created, file_size=100, duration_ms=1500, file_md5="a"*32), **fields))


def partition(root, dt, rows):
    path = root / "exports" / f"dt={dt}" / "finished.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(encode(dict(r, snapshot_dt=dt, snapshot_rows=len(rows))) + "\n" for r in rows))
    return path


class UdaTest(TestCase):
    def setUp(self):
        self.job = test_features.FeatureTest()
        self.addCleanup(self.job.doCleanups)
        self.job.setUp()
        self.root = self.job.root
        self.lib = self.root / "library"
        self.state = self.root / "state/sync.json"
        self.cfg = dict(allowed_album_ids=[7], finished_time_range=dict(start_date="2026-11-24", end_date=None))
        self.dt = "20261220"
        self.items = [video(1, "2026-11-24"), video(2, "2026-11-23"), video(3, "2026-10-25"),
                      video(4, "2026-10-24"), video(5, "2026-09-01"), video(6, "2026-12-01", album_id="8")]
        self.path = partition(self.root, self.dt, self.items)

    def init(self):
        path = uda.bootstrap(self.root, self.cfg, self.dt)
        first = self.job.execute("first", path=path, dates=FinishedRange.from_config(self.cfg))
        state = initialize(self.lib, first, path.with_suffix(".summary.json"))
        self.assertEqual(self.job.downloads, ["1.mp4"])
        self.job.downloads.clear()
        self.job.calls.clear()
        return state

    def task(self, dt=None, **kw):
        return uda.process(self.root, self.cfg, self.job.cfg, dt=dt or self.dt, source=self.job.source,
                           worker_class=self.job.start, **kw)

    def backfill(self, **kw):
        return self.task(backfill=True, **kw)

    def test_daily_and_disjoint_ranges(self):
        base = self.init()
        first = self.backfill(start_date="2026-09-01", end_date="2026-09-30")
        self.assertEqual(first["last_success_s"], base["last_success_s"])
        self.assertEqual(len(coverage(first)), 2)
        self.assertEqual(first["rows"], 2)
        self.assertEqual(verify_release(self.lib, first)["previous_release"], pointer(base))
        report, _ = self.job.plan(self.lib, test_features.VL, None, dates=cli.input_dates(self.lib))
        self.assertEqual(report["total"], 2)
        after = self.backfill(days=30)
        self.assertEqual(coverage(after)[-1].record()["start_date"], "2026-10-25")
        self.assertEqual(after["rows"], 4)
        self.assertCountEqual(self.job.downloads, ["2.mp4","3.mp4","5.mp4"])
        self.job.downloads.clear()
        self.assertTrue(self.backfill(start_date="2026-10-25", end_date="2026-11-23")["replay"])
        self.assertEqual(after["batch_id"], snapshot.read(self.state)["batch_id"])
        current = self.items + [video(7, "2026-12-21")]
        current[1] = dict(current[1], version="2", file_pid="new.mp4")
        current[4] = dict(current[4], folder_id="999")
        partition(self.root, "20261221", current)
        result = self.task("20261221")
        self.assertEqual(result["rows"], 5)
        self.assertEqual(result["stats"]["metadata"], 1)
        self.assertCountEqual(self.job.downloads, ["new.mp4", "7.mp4"])
        self.assertNotIn("4", {k[-2] for k in Library(self.lib).index})
        self.assertTrue(self.task("20261221")["replay"])
        self.job.downloads.clear()
        final = self.task("20261221", reconcile=True)
        self.assertEqual(final["rows"], 5)
        self.assertFalse(self.job.downloads)
        self.assertEqual(coverage(final), coverage(after))
        self.assertEqual(final["uda"]["backfill_batches"], 2)
        self.assertGreater(final["last_success_s"], after["last_success_s"])

    def test_monthly_failure_resume_and_restore(self):
        first = self.init()
        self.job.content["3.mp4"] = None
        with self.assertRaises(RuntimeError):
            self.backfill(all_history=True)
        self.assertEqual(Library(self.lib).verify()["rows"], 2)
        self.assertEqual(snapshot.read(self.state)["uda"]["backfill_batches"], 1)
        with self.assertRaisesRegex(ValueError, "续跑"):
            self.task("20261221")
        self.job.content.clear()
        self.job.downloads.clear()
        result = self.backfill(all_history=True)
        self.assertNotIn("2.mp4", self.job.downloads)
        self.assertEqual(result["rows"], 5)
        self.assertEqual(coverage(result), [FinishedRange()])
        self.assertEqual(result["last_success_s"], first["last_success_s"])
        self.assertEqual(result["uda"]["backfill_batches"], 3)
        self.assertTrue(self.backfill(all_history=True)["replay"])
        compact(self.lib)
        self.state.unlink()
        state = restore_state(self.lib)
        self.assertEqual(state["uda"], result["uda"])
        self.assertEqual(coverage(state), [FinishedRange()])
        self.assertEqual(Library(self.lib).verify()["rows"], 5)

    def test_backfill_newer_partition_does_not_consume_daily_changes(self):
        first = self.init()
        tomorrow = "20261221"
        partition(self.root, tomorrow, [*self.items, video(7, "2026-12-21")])
        result = self.backfill(dt=tomorrow, days=30)
        self.assertEqual(result["rows"], 3)
        self.assertEqual(result["last_success_s"], first["last_success_s"])
        self.assertEqual(result["uda"]["daily_dt"], self.dt)
        self.assertEqual(self.task(tomorrow)["rows"], 4)
        self.assertEqual(self.job.downloads.count("7.mp4"), 1)

    def test_dry_run_reuse_and_publish(self):
        self.items[1]["file_pid"] = "1.mp4"
        partition(self.root, self.dt, self.items)
        base = self.init()
        result = self.backfill(days=30, dry_run=True)
        self.assertEqual((result["total"], result["new"], result["file_bytes"], result["duration_ms"]), (2,2,200,3000))
        self.assertFalse(self.job.downloads or self.job.calls)
        self.assertEqual(snapshot.read(self.state)["batch_id"], base["batch_id"])
        remote = test_storage.Bucket()
        with patch.dict(os.environ, XWSEM_STORAGE_CONFIG=str(ROOT / "tests/fixtures/storage.json"), XWSEM_READBACK="cos"), \
                patch("xwsem.snapshot.cos_client", return_value=remote):
            state = self.backfill(days=30, publish_prefix="xwsem")
        self.assertEqual(json.loads(remote.objects["xwsem/library/latest.json"]), pointer(state))
        self.assertEqual(sum(r == "vl" for r, _ in self.job.calls), 1)
        self.assertEqual(Library(self.lib).verify()["rows"], 3)
        report = self.backfill(start_date="2026-10-24", end_date="2026-11-23", dry_run=True)
        self.assertEqual(report["existing"], 2)
        self.assertEqual(report["pending"]["total"], 1)
        self.assertEqual(self.backfill(start_date="2026-10-24", end_date="2026-11-23")["rows"], 4)

    def test_same_day_changes_partial_stale_and_shrink(self):
        self.init()
        state = self.backfill(all_history=True)
        original = self.state.read_bytes()
        partition(self.root, self.dt, self.items[:-1])
        with self.assertRaisesRegex(ValueError, "同日"):
            self.task()
        partition(self.root, "20261219", self.items)
        with self.assertRaisesRegex(ValueError, "回退"):
            self.task("20261219")
        newer = "20261221"
        path = partition(self.root, newer, self.items)
        path.write_bytes(path.read_bytes().splitlines(keepends=True)[0])
        with self.assertRaisesRegex(ValueError, "不完整"):
            self.task(newer)
        partition(self.root, newer, [dict(self.items[0], version="0"), *self.items[1:]])
        with self.assertRaisesRegex(ValueError, "版本"):
            self.task(newer)
        partition(self.root, newer, self.items[1:])
        with self.assertRaisesRegex(ValueError, "缩量"):
            self.task(newer)
        self.assertEqual(self.state.read_bytes(), original)
        new = self.task(newer, allow_shrink=True)
        self.assertEqual(new["rows"], state["rows"]-1)
        self.assertEqual(new["stats"]["removed"], 1)
        self.assertEqual(verify_release(self.lib, new)["counts"], {"removed": 1})

    def test_fail_closed_and_lock(self):
        self.path.write_text(encode(self.items[0]) + "\n")
        with self.assertRaisesRegex(ValueError, "全量标记"):
            uda.bootstrap(self.root, self.cfg, self.dt)
        partition(self.root, self.dt, [*self.items, self.items[0]])
        with self.assertRaisesRegex(ValueError, "重复"):
            uda.bootstrap(self.root, self.cfg, self.dt)
        self.assertFalse(self.state.exists())
        partition(self.root, self.dt, self.items)
        self.init()
        with pipeline.locked(self.lib), self.assertRaises(BlockingIOError):
            self.backfill(days=1)
        for opts in [dict(days=0), dict(days=1, all_history=True), dict(start_date="2026-01-01"),
                     dict(start_date="2026-11-22", end_date="2026-11-21"),
                     dict(start_date="2026-11-22", end_date="2026-12-22")]:
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                self.backfill(**opts)
        self.cfg["allowed_album_ids"] = [8]
        with self.assertRaisesRegex(ValueError, "授权"):
            self.backfill(days=1)

    def test_sdk_download_and_reuse(self):
        bucket = test_download_uda.Bucket()
        dt = test_download_uda.DT
        for i, row in enumerate(self.items[:2], 1):
            bucket.files[f"part-{i:02d}.json.gz"] = test_download_uda.shard(**row, snapshot_dt=dt, snapshot_rows=2)
        with patch("tools.download_uda.source_config", return_value={"cos": {"bucket": test_download_uda.BUCKET}}), \
                patch("xwsem.storage.cos_client", return_value=bucket) as client:
            path = uda.bootstrap(self.root, self.cfg, dt)
            work = self.job.execute("first", path=path, dates=FinishedRange.from_config(self.cfg))
            initialize(self.lib, work, path.with_suffix(".summary.json"))
            self.assertEqual(self.backfill(dt=dt, days=1)["rows"], 2)
            client.assert_called_once()

    def test_mysql_library_switch_without_rebuild(self):
        fixture = test_export.ExportTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        cfg = self.root / "export.json"
        snapshot.save(cfg, dict(export_snapshot.load_config(export_snapshot.CONFIG), **self.cfg))
        r = self.items[0]
        fixture.db.execute("DELETE FROM tblXwFinishedVideo")
        fixture.db.execute("INSERT INTO tblXwFinishedVideo(id,video_id,version,create_time,update_time,file_pid,file_md5)"
                           " VALUES(1,1,1,?,?,?,?)", (r["create_time"], r["update_time"], r["file_pid"], r["file_md5"]))
        path = self.root / "mysql.jsonl"
        fixture.export("--kind", "finished", "--all-albums", "--cutoff-s", r["create_time"]+10,
                       "--output", path, "--config", cfg)
        work = self.job.execute("mysql", path=path, dates=FinishedRange.from_config(self.cfg))
        base = initialize(self.lib, work, path.with_suffix(".summary.json"))
        self.job.downloads.clear()
        state = self.task()
        self.assertEqual(state["initial_batch"], base["batch_id"])
        self.assertFalse(self.job.downloads)
        self.assertEqual(self.backfill(days=1)["rows"], 2)
        with self.assertRaisesRegex(ValueError, "UDA"):
            fixture.export("--kind", "finished", "--all-albums", "--state", self.state,
                           "--config", cfg, "--reconcile", "--dry-run")
