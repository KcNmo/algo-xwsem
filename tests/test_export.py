from contextlib import contextmanager, redirect_stderr
from io import StringIO
import json
import importlib.util
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from tools import export_snapshot as exporter
from tools.reject_coverage import summarize
from xwsem.records import inspect, sha


# 实际执行每条查询，测试库只适配 PyMySQL 的命名占位符与字典游标。
class LocalCursor:
    def __init__(self, db):
        self.cur = db.cursor()
        self.statements = []

    def execute(self, sql, params=()):
        self.statements.append(sql)
        self.cur.execute(re.sub(r"%\((\w+)\)s", r":\1", sql), params)

    def fetchall(self):
        return [dict(row) for row in self.cur.fetchall()]

    def fetchone(self):
        return dict(self.cur.fetchone())


class ExportTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(exporter, "CONFIG", exporter.ROOT / "tests/fixtures/export.json"))
        self.enterContext(patch.dict(os.environ, XWSEM_EXPORT_CONFIG=str(exporter.CONFIG)))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        schema = """id INTEGER PRIMARY KEY, album_id INTEGER DEFAULT 7, folder_id INTEGER DEFAULT 0,
            version INTEGER DEFAULT 3, source INTEGER DEFAULT 1, source_ref_id TEXT DEFAULT '',
            create_time INTEGER DEFAULT 50, update_time INTEGER DEFAULT 60, deleted INTEGER DEFAULT 0,
            file_type TEXT DEFAULT 'video', file_pid TEXT DEFAULT 'a.mp4', file_md5 TEXT DEFAULT '',
            file_size INTEGER DEFAULT 100, duration INTEGER DEFAULT 1500, asr_status INTEGER DEFAULT 0,
            asr_result TEXT"""
        self.db.executescript(f"""
            CREATE TABLE tblXwAlbum(id INTEGER PRIMARY KEY, deleted INTEGER);
            INSERT INTO tblXwAlbum VALUES (7,0),(8,1),(9,0),(10,0);
            CREATE TABLE tblXwFinishedVideo({schema},video_id INTEGER UNIQUE,
                audio_file_pid TEXT, audio_source_md5 TEXT, audio_status INTEGER);
            CREATE TABLE tblXwSegment({schema},segment_id INTEGER UNIQUE,segment_type INTEGER);
            INSERT INTO tblXwFinishedVideo(id,video_id,asr_status,asr_result)
                VALUES (1,9007199254740993,1,'[{{"start_time":0,"end_time":1,"text":"语音"}}]');
            INSERT INTO tblXwFinishedVideo(id,video_id,album_id,deleted,file_type,create_time,file_pid)
                VALUES (5,500,7,0,'',99,''),(6,600,7,0,'video',100,'future'),
                   (7,700,7,1,'video',9,'deleted'),(8,800,8,0,'video',8,'gone'),
                   (11,1100,7,0,'image',12,'img'),(12,1200,9,0,'video',33,'v');
            INSERT INTO tblXwSegment(id,segment_id,file_type,segment_type)
                VALUES (1,41,NULL,4),(2,42,'',2),(3,43,'audio',0),(4,44,'video',0);
            CREATE TABLE tblXwVideoAdReviewRecord(
                id INTEGER PRIMARY KEY, video_id INTEGER DEFAULT 500, push_record_id INTEGER DEFAULT 77,
                channel TEXT DEFAULT 'gdt', third_material_id TEXT DEFAULT '00001', ad_id TEXT DEFAULT '02',
                result INTEGER, comment TEXT, reviewed_at INTEGER DEFAULT 88,
                create_time INTEGER DEFAULT 70, update_time INTEGER DEFAULT 89, deleted INTEGER DEFAULT 0);
            INSERT INTO tblXwVideoAdReviewRecord(id,result,comment) VALUES
                (1,1,NULL),(3,2,''),(8,3,'拒审原因'),(9,0,'');
            INSERT INTO tblXwVideoAdReviewRecord(id,result,video_id,reviewed_at,deleted,update_time) VALUES
                (10,3,500,100,0,88),(11,3,500,20,1,21),(12,3,700,20,0,21),
                (13,3,500,20,0,100),(14,3,800,20,0,88),(15,3,88888,20,0,88),
                (16,3,1200,0,0,87);
        """)
        self.cur = LocalCursor(self.db)

    def export(self, *flags, review=False):
        @contextmanager
        def cursor(_):
            yield self.cur
        with patch.object(exporter, "snapshot_cursor", cursor), redirect_stderr(StringIO()):
            args = exporter.arguments(["--cutoff-s", "100", *map(str, flags)], review)
            return exporter.run(args, review=review)

    def test_real_sql_all_albums_counts_match_inspect_and_summary(self):
        out = self.base / "sub/history.jsonl"
        dry = self.export("--all-albums", "--dry-run")
        self.assertFalse(out.parent.exists())
        self.assertEqual(dry["totals"]["rows_expected"], 5)
        self.assertEqual(dry["totals"]["file_bytes"], 500)
        self.assertEqual(dry["totals"]["duration_ms"], 7500)
        self.assertEqual(dry["totals"]["asr_candidate_pct"], 20)
        self.assertEqual(dry["totals"]["duration_hours"], round(7500 / 3600000, 4))
        self.assertEqual(dry["totals"]["asr_needs_check"], 4)
        result = self.export("--all-albums", "--output", out, "--page-size", 1)
        self.assertEqual(dry["totals"], result["totals"])
        self.assertEqual(result["album_count"], 3)
        rows = [json.loads(s) for s in out.read_text().splitlines()]
        self.assertEqual([r["asset_id"] for r in rows], ["9007199254740993", "500", "41", "44", "1200"])
        self.assertEqual(inspect(out), dict(total=5, finished=3, segment=2, duration_ms=7500,
                                          asr_candidates=1, missing_key=1, missing_md5=5))
        summary = json.loads(out.with_suffix(".summary.json").read_text())
        self.assertEqual(summary["sha256"], sha(out))
        self.assertEqual(summary["rows_written"], sum(p["rows_written"] for p in summary["partitions"]))
        self.assertTrue(all(r["version"] == "3" and r["folder_id"] == "0" for r in rows))
        self.assertEqual(summary["partitions"][0]["rows_written"], 2)

    def test_old_explicit_album_selection_and_single_table_check(self):
        self.db.execute("DROP TABLE tblXwSegment")
        self.assertTrue(self.export("--kind", "finished", "--check-db")["read_only_snapshot"])
        result = self.export("--albums", 7, "--kind", "finished", "--output", self.base / "a.jsonl")
        self.assertEqual(result["rows_written"], 2)
        self.assertFalse(any("tblXwSegment" in q for q in self.cur.statements))
        with self.assertRaises(sqlite3.OperationalError):
            self.export("--check-db")
        with self.assertRaisesRegex(ValueError, "已删除"):
            self.export("--albums", 8, "--dry-run")

    def test_segment_only_configuration_and_allowlist(self):
        self.db.execute("DROP TABLE tblXwFinishedVideo")
        path = self.base / "config.json"
        cfg = dict(exporter.load_config(exporter.CONFIG), allowed_album_ids=["7"], default_kind="segment")
        path.write_text(json.dumps(cfg))
        summary = self.base / "estimate.json"
        stats = self.export("--all-albums", "--config", path, "--dry-run", "--summary", summary)
        self.assertEqual(stats["album_count"], 1)
        self.assertEqual(stats["totals"]["rows_expected"], 2)
        self.assertTrue(summary.exists())
        with self.assertRaisesRegex(ValueError, "授权"):
            self.export("--albums", 9, "--config", path, "--dry-run")
        cfg["allowed_album_ids"] = []
        path.write_text(json.dumps(cfg))
        with self.assertRaises(ValueError):
            self.export("--all-albums", "--config", path, "--dry-run")

    def test_review_actual_results_cutoff_and_unconfirmed_version(self):
        out = self.base / "review_history.jsonl"
        self.assertEqual(self.export("--check-db", review=True)["checked"], ["review"])
        r = self.export("--all-albums", "--page-size", 2, "--output", out, review=True)
        self.assertEqual(r["totals"], dict(rows_expected=5, pending=1, approved=1, rejected=2, unknown=1,
                                           missing_reason=1, missing_review_time=1))
        self.assertEqual(r["by_channel"]["gdt"]["approved"], 1)
        rows = [json.loads(s) for s in out.read_text().splitlines()]
        self.assertEqual([row["row_id"] for row in rows], ["1", "3", "8", "9", "16"])
        self.assertEqual(rows[2]["comment"], "拒审原因")
        self.assertEqual(rows[2]["third_material_id"], "00001")
        self.assertEqual(rows[2]["current_version"], "3")
        self.assertTrue(all(row["version_match"] == "unknown" and "version" not in row for row in rows))
        with out.open() as src:
            coverage = aggregate(src, seed=False)
        self.assertEqual(coverage["rows"], 2)
        self.assertEqual(coverage["missing_reason"], 1)
        self.assertEqual(coverage["time"]["missing_or_invalid"], 1)

    def test_incomplete_and_no_overwrite(self):
        out = self.base / "a.jsonl"
        with patch.object(self.cur, "fetchall", side_effect=[[{"id": 7}], []]):
            with self.assertRaisesRegex(RuntimeError, "对账失败"):
                self.export("--albums", 7, "--kind", "finished", "--output", out)
        self.assertFalse(out.exists())
        self.assertTrue((self.base / "a.jsonl.incomplete").exists())
        self.assertFalse(out.with_suffix(".summary.json").exists())
        with self.assertRaises(SystemExit):
            self.export("--albums", 7, "--output", out)
        prior = self.base / "prior.jsonl"
        prior.write_text("old")
        with self.assertRaises(SystemExit):
            self.export("--all-albums", "--output", prior)
        self.assertEqual(prior.read_text(), "old")

    def test_arguments_and_required_configuration(self):
        for opts in ([], ["--all-albums","--albums","7"], ["--albums","7","--page-size","0"],
                     ["--check-db","--dry-run"], ["--all-albums","--dry-run","--output","a"]):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                exporter.arguments(opts, False)
        with self.assertRaisesRegex(ValueError, "重复"):
            self.export("--albums", 7, 7, "--dry-run")
        with patch.object(exporter.time, "time", return_value=999):
            self.assertEqual(exporter.arguments(["--all-albums","--dry-run"], False).cutoff_s, 999)

    def test_password_only_environment_with_default_config(self):
        cfg = exporter.load_config(exporter.CONFIG)
        with patch.dict(os.environ, {"XWSEM_DB_PASSWORD": "from-env"}, clear=True):
            params = exporter.connection_args(cfg)
        for name in ("host", "port", "user"):
            self.assertEqual(params[name], cfg["db"][name])
        self.assertEqual(params["database"], cfg["db"]["name"])
        self.assertEqual(params["password"], "from-env")

    def test_config_password_fallback_and_environment_overrides(self):
        cfg = exporter.load_config(exporter.CONFIG)
        cfg["db"] = dict(host="localhost", port=3307, user="reader", name="test", password=" file secret ")
        path = self.base / "export.local.json"
        path.write_text(json.dumps(cfg))
        cfg = exporter.load_config(path)
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(exporter.connection_args(cfg)["password"], " file secret ")
            os.environ["XWSEM_DB_PASSWORD"] = ""
            self.assertEqual(exporter.connection_args(cfg)["password"], " file secret ")
            os.environ.update(XWSEM_DB_PASSWORD="override", XWSEM_DB_PORT="3308", XWSEM_DB_HOST="replica")
            params = exporter.connection_args(cfg)
        self.assertEqual((params["host"], params["port"], params["password"]), ("replica", 3308, "override"))
        self.assertEqual(params["database"], "test")
        self.assertEqual(cfg["db"]["password"], " file secret ")

    def test_missing_password_invalid_port_and_legacy_config(self):
        cfg = exporter.load_config(exporter.CONFIG)
        cfg["db"]["password"] = ""
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "XWSEM_DB_PASSWORD.*db.password"):
                exporter.connection_args(cfg)
            cfg["db"]["password"] = "do-not-print"
            for port in (True, 0, 65536, "bad", 1.5):
                cfg["db"]["port"] = port
                with self.assertRaisesRegex(ValueError, "端口") as err:
                    exporter.connection_args(cfg)
                self.assertNotIn("do-not-print", str(err.exception))
            del cfg["db"]
            path = self.base / "old.json"
            path.write_text(json.dumps(cfg))
            os.environ.update(XWSEM_DB_HOST="old", XWSEM_DB_NAME="db", XWSEM_DB_USER="reader",
                              XWSEM_DB_PASSWORD="from-env")
            params = exporter.connection_args(exporter.load_config(path))
        self.assertEqual((params["host"], params["port"], params["database"]), ("old", 3306, "db"))

    def test_driver_transaction_and_cleanup(self):
        cfg = exporter.load_config(exporter.CONFIG)
        driver = MagicMock()
        driver.MySQLError = OSError
        with patch.dict(os.environ, {"XWSEM_DB_"+k:"fake" for k in exporter.DB_KEYS}, clear=True), \
                patch.dict("sys.modules", pymysql=driver):
            with self.assertRaisesRegex(ValueError, "test rollback"):
                with exporter.snapshot_cursor(cfg) as cur:
                    self.assertEqual([c.args[0] for c in cur.execute.call_args_list], [
                        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ",
                        "START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY"])
                    raise ValueError("test rollback")
            driver.connect.return_value.__enter__.return_value.rollback.assert_called_once()
            self.assertEqual(driver.connect.call_args.kwargs["port"], 3306)
            driver.connect.side_effect = OSError(1045,"sensitive exception")
            with self.assertRaisesRegex(RuntimeError, "1045") as exc:
                with exporter.snapshot_cursor(cfg):
                    self.fail()
            self.assertNotIn("sensitive", str(exc.exception))

    @unittest.skipUnless(importlib.util.find_spec("pymysql"), "需要 export 依赖组")
    def test_pymysql_binds_all_templates_without_connecting(self):
        import pymysql
        with pymysql.connect(defer_connect=True).cursor() as cursor:
            for kind in ("finished", "segment", "review"):
                for query in exporter.statements(kind):
                    sql = cursor.mogrify(query, dict(album_id=7, cutoff_s=100, after_id=0, max_id=99, page_size=10,
                                                     finished_start_s=50, finished_end_s=None))
                    self.assertNotIn("%(", sql)
                    self.assertNotIn(":album_id", sql)
                    self.db.execute(sql).fetchall()


def aggregate(src, seed=True):
    def classify(text, channel):
        return SimpleNamespace(category_codes=("A", "B") if channel == "media" else ("UNKNOWN",))

    return summarize(src, seed=seed, classify=classify, name=lambda k:k, version="test")


class CoverageTest(unittest.TestCase):
    header = "source_type,source_id,channel,video_id,review_reject_reason,time,dt\n"

    def test_multilabel_counts_dates_and_identity(self):
        body = ('ORIGINAL,12,media,100,"quoted,\nreason",2026-09-24 00:00:00,20261213\n'
                'REPAIRED,12,other,100,unknown,2026-10-13 06:12:00,20261213\n'
                'REPAIRED,13,media,0,,bad,20261213\n')
        r = aggregate(StringIO(self.header + body))
        self.assertEqual(r["distinct_video_ids"], 1)
        self.assertEqual(r["primary"], {"A":1,"UNKNOWN":2})
        self.assertEqual(r["labels"]["B"], 1)
        self.assertEqual(r["multiple_labels"], 1)
        self.assertEqual(r["time"]["months"], {"2026-09":1,"2026-10":1})
        self.assertEqual(r["time"]["missing_or_invalid"], 1)
        self.assertNotIn("quoted", json.dumps(r))

    def test_mixed_partitions_duplicates_and_missing_columns(self):
        line = "ORIGINAL,12,media,100,x,,20261213\n"
        for text in (self.header + line*2, self.header + line + line.replace("13\n","14\n"), "wrong\n"):
            with self.assertRaises(ValueError):
                aggregate(StringIO(text))
