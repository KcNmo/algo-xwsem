"""SQLite 只用来执行导出 SQL，素材库及增量任务均使用正式文件格式。"""
from contextlib import nullcontext, redirect_stderr
from types import SimpleNamespace
import io
import json
import sys
import unittest
from unittest.mock import patch

from tests import test_export, test_features
from tools import daily_sync
from xwsem import cli, snapshot
from xwsem.evaluation.report import evaluate
from xwsem.features.index import Library
from xwsem.layout import state_path
from xwsem.features.reader import FeatureReader, lines
from xwsem.features.sync import compact, initialize, sync


class DailyTest(unittest.TestCase):
    def setUp(self):
        self.exporter = test_export.ExportTest()
        self.addCleanup(self.exporter.doCleanups)
        self.exporter.setUp()
        self.job = test_features.FeatureTest()
        self.addCleanup(self.job.doCleanups)
        self.job.setUp()
        self.db = self.exporter.db
        self.db.executescript("""
            ALTER TABLE tblXwFinishedVideo ADD COLUMN audio_update_time INTEGER DEFAULT 0;
            DELETE FROM tblXwFinishedVideo;
            INSERT INTO tblXwFinishedVideo(id,video_id,file_pid)
                VALUES(1,101,'A'),(2,102,'B'),(3,103,'C'),(4,104,'D');
            UPDATE tblXwFinishedVideo SET file_md5='aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa';
        """)
        self.root = self.job.root
        self.lib = self.root / "library"
        self.state = state_path(self.lib)
        self.full = self.root / "full.jsonl"

    def init(self, kind="finished", **kwargs):
        self.kind = kind
        self.exporter.export("--all-albums", "--kind", kind, "--output", self.full)
        self.work = self.job.execute("first", path=self.full)
        result = initialize(self.lib, self.work, self.full.with_suffix(".summary.json"), **kwargs)
        self.job.downloads.clear()
        self.job.calls.clear()
        return result

    def export(self, end=200, *, overlap=0, reconcile=False, name=None, state=True):
        output = self.root / f"{name or end}.jsonl"
        self.exporter.export("--all-albums", "--kind", self.kind, "--output", output,
                             "--reconcile" if reconcile else "--incremental", "--cutoff-s", end,
                             "--overlap-s", overlap, "--page-size", 1,
                             *(("--state", self.state) if state else ("--start-s", 100)))
        return output

    def apply(self, path, **kw):
        return sync(self.lib, path, self.job.cfg, source=self.job.source, worker_class=self.job.start, **kw)

    def test_window_pagination_tombstones_and_audio(self):
        self.init("all")
        self.db.executescript("""
            UPDATE tblXwFinishedVideo SET update_time=100 WHERE id=1;
            UPDATE tblXwFinishedVideo SET audio_update_time=100 WHERE id=2;
            UPDATE tblXwFinishedVideo SET deleted=1,update_time=100 WHERE id=3;
            UPDATE tblXwFinishedVideo SET update_time=200 WHERE id=4;
            UPDATE tblXwSegment SET file_type='image',update_time=101 WHERE id=4;
            UPDATE tblXwSegment SET update_time=99 WHERE id=1;
        """)
        out = self.export()
        records_ = list(lines(out))
        self.assertEqual([(r["asset_id"], r["op"]) for r in records_],
                         [("101", "upsert"), ("102", "upsert"), ("103", "remove"), ("44", "remove")])
        self.assertNotIn("file_pid", records_[2])
        self.assertEqual(snapshot.read(self.state)["last_success_s"], 100)
        self.assertEqual(self.apply(out)["stats"]["removed"], 2)
        self.assertEqual(self.job.downloads, [])
        self.assertEqual([r["asset_id"] for r in lines(self.export(300))], ["104"])

    def test_mixed_history_reports_and_compaction(self):
        baseline = self.init()
        old = Library(self.lib)
        self.db.executescript("""
            UPDATE tblXwFinishedVideo SET folder_id=5,version=2,update_time=111 WHERE id=1;
            UPDATE tblXwFinishedVideo SET file_pid='B2',version=2,update_time=112 WHERE id=2;
            UPDATE tblXwFinishedVideo SET deleted=1,update_time=113 WHERE id=3;
            INSERT INTO tblXwFinishedVideo(id,video_id,file_pid,create_time,update_time)
                VALUES(5,105,'A',120,120),(6,106,'F',120,120);
        """)
        out = self.export()
        result = self.apply(out)
        self.assertNotEqual(baseline["index_id"], result["index_id"])
        self.assertEqual(result["rows"], 5)
        self.assertEqual(result["stats"]["metadata"], 1)
        self.assertEqual(result["stats"]["added"], 2)
        self.assertEqual(result["stats"]["updated"], 1)
        self.assertEqual(result["stats"]["removed"], 1)
        self.assertEqual(result["stats"]["queries"], 3)
        self.assertCountEqual(self.job.downloads, ["B2", "A", "F"])
        self.assertEqual(sum(role == "vl" for role, _ in self.job.calls), 2)
        history = list(lines(self.lib / result["reports"] / "history/details.jsonl"))
        self.assertEqual(len(history), 3)
        self.assertTrue(all(r["eligible_ids"] == 2 for r in history))
        match = next(r for r in history if r["query"]["asset_id"] == "105")
        self.assertEqual(match["metrics"]["same_file"]["high_ids"], 1)
        self.assertEqual(match["matches"]["same_file"][0]["history"]["version"], "2")
        self.assertFalse((self.lib / result["reports"] / "within").exists())
        self.assertTrue(self.apply(out)["replay"])
        self.assertEqual(len(self.job.downloads), 3)
        self.assertEqual(old.verify()["rows"], 4)
        reader = FeatureReader({"base": self.lib})
        self.assertEqual(reader.get(7, 101, 3)["base"]["status"], "missing")
        self.assertEqual(reader.get(7, 101, 2)["base"]["status"], "ready")
        self.assertEqual(reader.get(7, 103, 3)["base"]["status"], "missing")
        newer = Library(self.lib)
        self.assertEqual(newer.verify()["sources"], 2)
        self.assertEqual(newer.row(("", "finished", "7", "101", "2"))["folder_id"], "5")
        evaluate(self.lib, self.lib, self.root / "eval", selected=["105"])
        self.assertEqual(snapshot.read(self.root / "eval/details.jsonl")["eligible_ids"], 4)
        compact(self.lib, part_rows=2)
        optimized = Library(self.lib)
        self.assertEqual(optimized.verify()["sources"], 1)
        self.assertEqual(optimized.state["last_success_s"], 200)
        self.assertEqual(set(optimized.index), set(newer.index))
        for key in newer.index:
            self.assertEqual(newer.result(key)["feature_id"], optimized.result(key)["feature_id"])
        self.assertTrue(self.apply(out)["replay"])
        self.assertEqual(len(self.job.downloads), 3)
        self.job.execute("addon", test_features.VL, self.lib)

    def test_empty_overlap_and_remove_all(self):
        self.init()
        empty = self.export()
        self.assertEqual(empty.read_bytes(), b"")
        with patch("xwsem.pipeline.describe", side_effect=AssertionError):
            self.assertEqual(self.apply(empty)["rows"], 4)
        self.db.execute("UPDATE tblXwFinishedVideo SET folder_id=8,update_time=195 WHERE id=1")
        result = self.apply(self.export(300, overlap=10))
        self.assertEqual(result["stats"]["metadata"], 1)
        self.assertEqual(self.job.downloads, [])
        self.db.execute("UPDATE tblXwAlbum SET deleted=1")
        result = self.apply(self.export(400))
        self.assertEqual(result["rows"], 0)
        self.assertEqual(Library(self.lib).verify()["rows"], 0)
        self.db.execute("UPDATE tblXwAlbum SET deleted=0 WHERE id=7")
        result = self.apply(self.export(500))
        self.assertEqual(result["rows"], 4)
        self.assertEqual(result["stats"]["queries"], 4)
        self.assertTrue(all(r["eligible_ids"] == 0 for r in lines(self.lib / result["reports"] / "history/details.jsonl")))

    def test_reconcile_move_hard_delete_and_missing_md5(self):
        self.init()
        self.db.executescript("""
            UPDATE tblXwFinishedVideo SET album_id=9,update_time=120 WHERE id=1;
            DELETE FROM tblXwFinishedVideo WHERE id=2;
            UPDATE tblXwFinishedVideo SET file_md5='' WHERE id=3;
        """)
        self.assertEqual(self.apply(self.export())["rows"], 4)
        self.assertNotIn(("", "finished", "7", "101", "3"), Library(self.lib).index)
        self.job.downloads.clear()
        r = self.apply(self.export(300, reconcile=True))
        self.assertEqual(r["rows"], 3)
        self.assertEqual(self.job.downloads, ["C"])
        self.assertEqual(r["stats"]["verified_same"], 1)
        self.assertNotIn("reports", r)
        self.job.downloads.clear()
        self.apply(self.export(400, reconcile=True), recheck=True)
        self.assertCountEqual(self.job.downloads, ["A", "C", "D"])

    def test_changed_asr_only(self):
        def text(word):
            return json.dumps([dict(start_time=0, end_time=1, text=word)])
        self.db.execute("UPDATE tblXwFinishedVideo SET asr_result=?,asr_status=1", (text("前"),))
        with patch("xwsem.media.probe", return_value={"seconds": 2, "audio": True}):
            self.init()
            self.db.execute("UPDATE tblXwFinishedVideo SET asr_result=?,update_time=101 WHERE id=1", (text("后"),))
            self.db.execute("UPDATE tblXwFinishedVideo SET update_time=101 WHERE id=2")
            self.apply(self.export())
        self.assertEqual(self.job.downloads, ["A"])
        self.assertEqual(self.job.calls[0], ("vl", [dict(start_time=0., end_time=1., text="后")]))

    def test_timestamp_only_change_invalidates_asr_cache(self):
        def timing(start):
            return json.dumps([dict(start_time=start, end_time=1, text="同样的口播")])
        self.db.execute("UPDATE tblXwFinishedVideo SET asr_result=?,asr_status=1", (timing(0),))
        with patch("xwsem.media.probe", return_value={"seconds": 2, "audio": True}):
            self.init()
            self.db.execute("UPDATE tblXwFinishedVideo SET asr_result=?,update_time=101 WHERE id=1", (timing(.2),))
            self.db.execute("UPDATE tblXwFinishedVideo SET asr_result=?,update_time=101 WHERE id=2", (timing(0.),))
            result = self.apply(self.export())
        self.assertEqual(result["stats"]["queries"], 1)
        self.assertEqual(self.job.downloads, ["A"])
        self.assertEqual(self.job.calls[0][1][0]["start_time"], .2)
        self.assertEqual(self.job.calls[1][1]["script"], "同样的口播")

    def test_failures_do_not_commit_and_retry(self):
        initial = self.init()
        self.db.execute("UPDATE tblXwFinishedVideo SET file_pid='missing',update_time=150 WHERE id=2")
        out = self.export()
        self.job.content["missing"] = None
        with self.assertRaises(RuntimeError):
            self.apply(out)
        self.assertEqual(snapshot.read(self.state)["index_id"], initial["index_id"])
        self.job.content.clear()
        with patch("xwsem.evaluation.report.evaluate", side_effect=RuntimeError("report")), self.assertRaises(RuntimeError):
            self.apply(out)
        self.assertEqual(snapshot.read(self.state)["last_success_s"], 100)
        self.job.downloads.clear()
        self.assertEqual(self.apply(out)["last_success_s"], 200)
        self.assertFalse(self.job.downloads)

    def test_incompatible_scope_input_and_version(self):
        self.init()
        with self.assertRaisesRegex(ValueError, "范围"):
            self.exporter.export("--albums", 7, "--incremental", "--kind", "finished", "--state", self.state,
                                 "--cutoff-s", 300, "--dry-run")
        self.db.execute("UPDATE tblXwFinishedVideo SET file_pid='modified',update_time=110 WHERE id=1")
        out = self.export()
        other = self.export(250)
        prior = self.state.read_bytes()
        self.job.cfg["frame_limit"]["vl"] -= 2
        with self.assertRaisesRegex(ValueError, "版本"):
            self.apply(out)
        self.assertEqual(prior, self.state.read_bytes())
        self.job.cfg["frame_limit"]["vl"] += 2
        self.apply(out)
        with self.assertRaisesRegex(ValueError, "前序"):
            self.apply(other)
        other.write_text("bad")
        with self.assertRaisesRegex(ValueError, "不匹配"):
            self.apply(other)
        path = Library(self.lib).path.parent / "current.jsonl"
        path.write_text("")
        with self.assertRaisesRegex(ValueError, "校验"):
            Library(self.lib)

    def test_cos_commit_order(self):
        objects = {}
        class Missing(Exception):
            def get_error_code(self):
                return "NoSuchKey"

        class Remote:
            def put_object(self, Key, Body, **kw):
                objects[Key] = Body.read()

            def get_object(self, Key, **kw):
                if Key not in objects:
                    raise Missing()
                return {"Body": SimpleNamespace(get_raw_stream=lambda: io.BytesIO(objects[Key]))}

        remote = Remote()
        with patch("xwsem.snapshot.cos_client", return_value=remote), \
                patch.dict("os.environ", XWSEM_OUTPUT_BUCKET="fake", XWSEM_READBACK="cos"):
            self.init(publish_prefix="test")
            self.assertTrue(list(objects)[-1].endswith("latest.json"))
            prior = set(objects)
            out = self.export()
            with patch.object(remote, "put_object", side_effect=OSError), self.assertRaises(OSError):
                self.apply(out, publish_prefix="test")
            self.assertEqual(snapshot.read(self.state)["last_success_s"], 100)
            state = self.apply(out, publish_prefix="test")
            self.assertEqual(len(set(objects) - prior), 4)
            self.assertEqual(json.loads(objects["test/library/latest.json"])["index_id"], state["index_id"])

    def test_cli_metadata_only(self):
        self.init()
        self.db.execute("UPDATE tblXwFinishedVideo SET folder_id=3,version=2,update_time=130 WHERE id=4")
        out = self.export()
        for command in (["sync", "--input", str(out)], ["verify-library"], ["compact"]):
            with patch.object(sys, "argv", ["xwsem", *command, "--library", str(self.lib)]):
                cli.main()
        self.assertEqual(Library(self.lib).state["last_success_s"], 200)

    def test_scheduler_freezes_pending_export(self):
        self.init()
        self.db.execute("UPDATE tblXwFinishedVideo SET folder_id=33,update_time=150 WHERE id=1")
        argv = ["--library", str(self.lib), "--cutoff-s", "200", "--overlap-s", "0"]
        with patch("tools.export_snapshot.snapshot_cursor", return_value=nullcontext(self.exporter.cur)), \
                patch.object(daily_sync, "sync", side_effect=OSError), redirect_stderr(io.StringIO()), \
                self.assertRaises(OSError):
            daily_sync.main(argv)
        self.assertEqual(snapshot.read(self.state)["last_success_s"], 100)
        with patch("tools.export_snapshot.snapshot_cursor", side_effect=AssertionError):
            daily_sync.main(argv)
        self.assertEqual(snapshot.read(self.state)["last_success_s"], 200)
        self.assertEqual(Library(self.lib).row(("", "finished", "7", "101", "3"))["folder_id"], "33")

    def test_large_existing_library_only_downloads_new(self):
        self.db.executemany("""INSERT INTO tblXwFinishedVideo(id,video_id,file_pid,file_md5)
                             VALUES(?,?,?,?)""", ((i, 10000+i, "A", "a"*32) for i in range(5, 1001)))
        self.init()
        self.db.executemany("""INSERT INTO tblXwFinishedVideo(id,video_id,file_pid,create_time,update_time)
                             VALUES(?,?,?,110,110)""", ((i, 10000+i, str(i)) for i in range(1001, 1011)))
        updated = self.apply(self.export())
        self.assertEqual(updated["rows"], 1010)
        self.assertEqual(updated["stats"]["checked_media"], 10)
        self.assertCountEqual(self.job.downloads, [str(i) for i in range(1001, 1011)])
        self.assertEqual(len(self.job.calls), 20)
        self.assertEqual(Library(self.lib).verify()["rows"], 1010)

    def test_summary_and_state_tamper_rejected(self):
        self.init()
        out = self.export()
        digest_path = out.with_suffix(".summary.json")
        report = snapshot.read(digest_path)
        snapshot.save(digest_path, dict(report, mode="reconcile"))
        with self.assertRaisesRegex(ValueError, "摘要校验"):
            self.apply(out)
        state = snapshot.read(self.state)
        self.assertEqual(state["last_success_s"], 100)
        snapshot.save(self.state, dict(state, last_success_s=999))
        with self.assertRaisesRegex(ValueError, "校验"):
            Library(self.lib)

    def test_manual_interval_and_exclusive_lock(self):
        from xwsem.pipeline import locked
        self.init()
        out = self.export(state=False)
        with locked(self.lib), self.assertRaises(BlockingIOError):
            self.apply(out)
        self.assertEqual(self.apply(out)["last_success_s"], 200)
        with self.assertRaisesRegex(ValueError, "衔接"):
            self.apply(self.export(end=300, state=False))

    def test_replacement_without_new_version_and_new_album(self):
        self.init()
        self.db.execute("UPDATE tblXwFinishedVideo SET file_md5=?,update_time=120 WHERE id=1", ("f"*32,))
        self.job.content["A"] = "changedbytes"
        self.db.execute("INSERT INTO tblXwAlbum VALUES(11,0)")
        self.db.execute("INSERT INTO tblXwFinishedVideo(id,video_id,file_pid,album_id) VALUES(99,200,'old',11)")
        result = self.apply(self.export())
        self.assertEqual(result["stats"]["added"], 1)
        self.assertEqual(result["stats"]["updated"], 1)
        self.assertCountEqual(self.job.downloads, ["A", "old"])
        self.assertEqual(result["rows"], 5)

    def test_broken_source_and_old_summary(self):
        self.exporter.export("--all-albums", "--kind", "finished", "--output", self.full)
        work = self.job.execute("first", path=self.full)
        info = self.full.with_suffix(".summary.json")
        report = snapshot.read(info)
        del report["albums"], report["selection"]
        snapshot.save(info, report)
        data = work / "snapshot/part-000000/video.npy"
        original = data.read_bytes()
        data.write_bytes(b"broken")
        with self.assertRaisesRegex(ValueError, "校验"):
            initialize(self.lib, work, info)
        self.assertFalse(self.state.exists())
        data.write_bytes(original)
        state = initialize(self.lib, work, info)
        self.assertEqual(set(state["selection"]), {"7", "9", "10"})
        self.assertEqual(Library(self.lib).verify()["rows"], 4)

    def test_real_driver_binds_delta_templates(self):
        try:
            import pymysql
        except ImportError:
            self.skipTest("需要 PyMySQL")
        with pymysql.connect(defer_connect=True).cursor() as cur:
            for step in (6, 7):
                sql = test_export.exporter.sql_step(step)
                bound = cur.mogrify(sql, dict(album_id=7, cutoff_s=100, since_s=0, full_scan=0,
                                              after_s=-1, after_id=0, page_size=2, finished_start_s=None,
                                              finished_end_s=100))
                self.assertNotIn("%(", bound)
                self.assertEqual(len(self.db.execute(bound).fetchall()), 2)
