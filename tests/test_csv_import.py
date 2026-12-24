"""本地 CSV、签名源桶、推理及发布使用相同正式索引。只构造临时数据。"""
import csv
import io
import json
import os
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from tests import test_storage, test_sync, test_uda
from tools import csv_import, uda
from xwsem import snapshot
from xwsem.features.index import Library
from xwsem.features.sync import compact, restore_state
from xwsem.finished_range import coverage
from xwsem.resources import ROOT


def csv_bytes(*rows):
    text = io.StringIO(newline="")
    writer = csv.DictWriter(text, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return text.getvalue().encode("utf-8-sig")


class Source:
    prefix = "xwsem/manual/2026-10-01_2026-10-31/dt=20261220/"
    bucket = "zyb-toufang-1253445850"

    def __init__(self, **files):
        self.files = {self.prefix + name: data for name, data in files.items()}
        self.read = []
        self.etag = "fixed"

    def list_objects(self, Bucket, Prefix, Marker, MaxKeys):
        assert (Bucket, Prefix) == (self.bucket, self.prefix)
        keys = sorted(k for k in self.files if k > Marker)
        return dict(IsTruncated=len(keys) > 2, Contents=[
            dict(Key=k, ETag=self.etag, Size=len(self.files[k]), LastModified="test") for k in keys[:2]])

    def head_object(self, Bucket, Key):
        assert Bucket == self.bucket
        return {"Content-Length": str(len(self.files[Key])), "ETag": self.etag}

    def get_object(self, Bucket, Key, IfMatch):
        assert (Bucket, IfMatch) == (self.bucket, self.etag)
        self.read.append(Key)
        return dict(Body=SimpleNamespace(get_raw_stream=lambda: io.BytesIO(self.files[Key])))


class CsvFirstTest(TestCase):
    def setUp(self):
        self.f = f = test_uda.UdaTest()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.path = f.root / "首次导入.csv"
        self.path.write_bytes(csv_bytes(f.items[0], f.items[2], f.items[2], f.items[-1]))
        self.enterContext(patch.dict(os.environ, XWSEM_STORAGE_CONFIG=str(ROOT / "tests/fixtures/storage.json"),
                                     XWSEM_READBACK="cos"))

    def submit(self, request=None, **kwargs):
        f = self.f
        return uda.process(f.root, f.cfg, f.job.cfg, csv_request=request or csv_import.request_for(local=self.path),
                           source=f.job.source, worker_class=f.job.start, **kwargs)

    def test_first_import_preview_restore_and_uda_adoption(self):
        f = self.f
        preview = self.submit(dry_run=True)
        self.assertEqual((preview["new"], preview["duplicates"], preview["unauthorized"]), (2, 1, 1))
        self.assertFalse(f.state.exists() or (f.lib / "latest.json").exists() or (f.root / "imports").exists())
        self.assertFalse(f.job.downloads or f.job.calls)
        first = self.submit()
        self.assertEqual((first["rows"], first["last_success_s"], coverage(first)), (2, 0, []))
        self.assertNotIn("uda", first)
        self.assertNotIn("mysql", first)
        self.assertEqual(first["csv"]["import_batches"], 1)
        self.assertCountEqual(f.job.downloads, ["1.mp4", "3.mp4"])
        self.assertTrue(self.submit()["replay"])
        self.assertEqual(compact(f.lib)["last_success_s"], 0)
        f.state.unlink()
        with self.assertRaisesRegex(ValueError, "restore-state"):
            self.submit()
        self.assertEqual(restore_state(f.lib)["csv"], first["csv"])
        f.job.downloads.clear()
        f.job.calls.clear()
        test_uda.partition(f.root, f.dt, [*f.items, test_uda.video(8, "2026-11-24")])
        result = f.task()
        self.assertEqual((result["rows"], result["uda"]["daily_dt"]), (3, f.dt))
        self.assertEqual(result["csv"], first["csv"])
        self.assertEqual(f.job.downloads, ["8.mp4"])
        self.assertEqual(coverage(result)[0].record(), f.cfg["finished_time_range"])
        self.assertEqual(Library(f.lib).verify()["rows"], 3)

    def test_empty_authorized_input_and_first_interruption(self):
        f = self.f
        self.path.write_bytes(csv_bytes(f.items[-1]))
        self.assertEqual(self.submit(dry_run=True)["unauthorized"], 1)
        with self.assertRaisesRegex(ValueError, "授权"):
            self.submit()
        self.assertFalse(f.state.exists() or (f.lib / "latest.json").exists())
        self.path.write_bytes(csv_bytes(f.items[0], f.items[2]))
        f.job.content["3.mp4"] = None
        with self.assertRaises(RuntimeError):
            self.submit()
        self.assertFalse(f.state.exists() or (f.lib / "latest.json").exists())
        self.path.unlink()
        with self.assertRaisesRegex(ValueError, "待续跑"):
            uda.bootstrap(f.root, f.cfg, f.dt)
        with self.assertRaisesRegex(ValueError, "待续跑"):
            self.submit(csv_import.request_for(key="another.csv"))
        self.assertEqual(self.submit(dry_run=True)["new"], 2)
        f.job.content.clear()
        f.job.calls.clear()
        self.assertEqual(self.submit()["rows"], 2)
        self.assertEqual(sum(role == "vl" for role, _ in f.job.calls), 1)
        self.assertFalse((f.root / "state/uda-pending.json").exists())

    def test_first_from_cos_then_publish_and_backfill(self):
        f = self.f
        bucket = Source(**{"_SUCCESS": b"", "part-00.csv": csv_bytes(dict(f.items[2], snapshot_dt=f.dt))})
        remote = test_storage.Bucket()
        with patch("xwsem.storage.cos_client", return_value=bucket), patch("xwsem.snapshot.cos_client", return_value=remote):
            preview = self.submit(csv_import.request_for(key=Source.prefix + "part-00.csv"), dry_run=True)
            self.assertEqual(preview["new"], 1)
            result = self.submit(csv_import.request_for(prefix=Source.prefix), publish_prefix="xwsem")
        self.assertEqual(json.loads(remote.objects["xwsem/library/latest.json"])["index_id"], result["index_id"])
        self.assertIn("dt=" + f.dt, result["release"])
        self.assertEqual(result["last_success_s"], 0)
        self.assertEqual(f.backfill(days=30, dry_run=True)["pending"]["total"], 1)
        filled = f.backfill(days=30)
        self.assertEqual((filled["rows"], filled["last_success_s"]), (2, 0))
        self.assertEqual(f.task()["rows"], 3)


class CsvMySQLTest(TestCase):
    def setUp(self):
        self.f = f = test_sync.DailyTest()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.kind = "finished"
        f.db.execute("UPDATE tblXwFinishedVideo SET file_pid='A.mp4' WHERE id=1")
        self.row = dict(row_id="1", asset_id="101", version="3", album_id="7", create_time=50,
                        update_time=60, file_pid="A.mp4", file_md5="a" * 32, file_size=100, duration_ms=1500)

    def submit(self, row):
        f = self.f
        path = f.root / "data.csv"
        path.write_bytes(csv_bytes(row))
        return uda.process(f.root, {}, f.job.cfg, csv_request=csv_import.request_for(local=path),
                           source=f.job.source, worker_class=f.job.start)

    def test_csv_then_mysql_full_scan_reuses_features(self):
        f = self.f
        first = self.submit(self.row)
        self.assertEqual(first["last_success_s"], 0)
        self.assertNotIn("uda", first)
        f.job.downloads.clear()
        delta = f.export()
        info = snapshot.read(delta.with_suffix(".summary.json"))
        self.assertEqual(info["start_s"], 0)
        self.assertTrue(all(p["params"]["full_scan"] for p in info["partitions"]))
        daily = f.apply(delta)
        self.assertEqual((daily["last_success_s"], daily["rows"]), (200, 4))
        self.assertNotIn("uda", daily)
        self.assertCountEqual(f.job.downloads, ["B", "C", "D"])
        self.assertEqual(f.apply(f.export(300))["csv"], first["csv"])

    def test_mysql_then_csv_preserves_daily_checkpoint_and_new_album(self):
        f = self.f
        first = f.init()
        f.db.executescript("""
            INSERT INTO tblXwAlbum VALUES(12,0);
            INSERT INTO tblXwFinishedVideo(id,video_id,album_id,file_pid,file_md5)
                VALUES(5,105,12,'E.mp4','aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'),(6,106,12,'F','');
        """)
        # 另一台内网机按上次传回的状态导出，5090 在接收前完成了 CSV 导入。
        exported = f.export()
        imported = self.submit(dict(self.row, row_id="5", asset_id="105", album_id="12", file_pid="E.mp4"))
        self.assertEqual(imported["last_success_s"], first["last_success_s"])
        self.assertNotIn("uda", imported)
        self.assertEqual(imported["rows"], 5)
        self.assertEqual(f.export(name="after").read_bytes(), exported.read_bytes())
        f.job.downloads.clear()
        daily = f.apply(exported)
        self.assertEqual((daily["last_success_s"], daily["rows"]), (200, 6))
        self.assertEqual(f.job.downloads, ["F"])
        self.assertEqual(f.apply(f.export(300, reconcile=True))["rows"], 6)


class ImportTest(TestCase):
    def setUp(self):
        self.fixture = f = test_uda.UdaTest()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.job, self.items = f.job, f.items
        self.before = f.init()
        self.csv = f.root / "清单 1.csv"
        self.local = csv_import.request_for(local=self.csv)
        self.enterContext(patch.dict(os.environ, XWSEM_STORAGE_CONFIG=str(ROOT / "tests/fixtures/storage.json"),
                                     XWSEM_READBACK="cos"))

    def submit(self, request=None, **kwargs):
        f = self.fixture
        return uda.process(f.root, f.cfg, self.job.cfg, csv_request=request or self.local,
                           source=self.job.source, worker_class=self.job.start, **kwargs)

    def test_sql_contract(self):
        sql = (ROOT / "docs/xwsem-finished-snapshot-range.spark.sql").read_text()
        self.assertIn("SET spark.sql.session.timeZone=Asia/Shanghai", sql)
        self.assertIn("create_time >= UNIX_TIMESTAMP(start_day", sql)
        self.assertIn("create_time < UNIX_TIMESTAMP(DATE_ADD(TO_DATE(end_day), 1))", sql)
        self.assertIn("end_day IS NULL OR", sql)
        self.assertIn("USING CSV", sql)
        self.assertIn("escape '\"'", sql)
        self.assertIn("cosn://" + Source.bucket + "/xwsem/manual/", sql)
        self.assertNotIn("xwsem/exports/", sql)
        self.assertNotIn("snapshot_rows", sql)
        for name in csv_import.COLUMNS - {"snapshot_dt"}:
            self.assertIn("'" + name + "',", sql)

    def test_preview_repeat_and_reuse_existing_file(self):
        row = dict(self.items[1], file_pid="1.mp4")
        self.csv.write_bytes(csv_bytes(self.items[0], row, row, self.items[-1]))
        estimate = self.submit(dry_run=True)
        self.assertEqual([estimate[k] for k in ("total", "duplicates", "unauthorized", "reuse", "check_media",
                                                "new", "changed", "file_bytes")], [4,1,1,1,1,1,0,100])
        self.assertFalse(self.job.downloads or self.job.calls or (self.job.root / "imports").exists())
        state = self.submit()
        self.assertEqual(state["last_success_s"], self.before["last_success_s"])
        self.assertEqual(state["uda"]["daily_dt"], self.before["uda"]["daily_dt"])
        self.assertEqual(state["uda"]["source"], self.before["uda"]["source"])
        self.assertEqual(coverage(state), coverage(self.before))
        self.assertEqual(state["rows"], 2)
        self.assertEqual(self.job.downloads, ["1.mp4"])
        self.assertFalse(self.job.calls)
        self.job.downloads.clear()
        self.assertTrue(self.submit()["replay"])
        self.assertFalse(self.job.downloads or self.job.calls)
        self.assertEqual(snapshot.read(self.fixture.state)["release_id"], state["release_id"])
        library = Library(self.fixture.lib)
        self.assertEqual(len(library.by_feature), 1)
        self.assertEqual(library.verify()["rows"], 2)

    def test_daily_updates_individual_ids_then_backfill_same_day(self):
        f = self.fixture
        manual = dict(self.items[2], snapshot_dt="20261221")
        self.csv.write_bytes(csv_bytes(manual))
        state = self.submit()
        self.assertEqual(state["uda"]["daily_dt"], "20261220")
        self.assertEqual(state["uda"]["import_dt"], "20261221")
        with self.assertRaisesRegex(ValueError, "早于手动"):
            f.task(reconcile=True)
        compact(f.lib)
        f.state.unlink()
        self.assertEqual(restore_state(f.lib)["uda"], state["uda"])
        self.job.downloads.clear()
        same_day = test_uda.video(8, "2026-10-25")
        rows = [*self.items, same_day, test_uda.video(7, "2026-12-21")]
        rows[2] = dict(rows[2], file_pid="replaced.mp4", version="2")
        test_uda.partition(f.root, "20261221", rows)
        updated = f.task("20261221")
        self.assertEqual(updated["rows"], 3)
        self.assertCountEqual(self.job.downloads, ["replaced.mp4", "7.mp4"])
        self.assertEqual(f.task("20261221", reconcile=True)["rows"], 3)
        self.job.downloads.clear()
        target = dict(dt="20261221", start_date="2026-10-25", end_date="2026-10-25")
        estimate = f.backfill(**target, dry_run=True)
        self.assertEqual((estimate["total"], estimate["pending"]["total"]), (2, 1))
        result = f.backfill(**target)
        self.assertEqual(result["rows"], 4)
        self.assertEqual(self.job.downloads, ["8.mp4"])
        self.assertEqual(f.task("20261221", reconcile=True)["rows"], 4)
        self.assertEqual(self.job.downloads, ["8.mp4"])

    def test_full_snapshot_removes_imported_row_only_when_authoritative(self):
        f = self.fixture
        self.csv.write_bytes(csv_bytes(self.items[2]))
        self.submit()
        self.csv.write_bytes(csv_bytes(self.items[3]))
        self.assertEqual(self.submit()["rows"], 3)
        test_uda.partition(f.root, "20261221", [r for r in self.items if r != self.items[2]])
        self.assertEqual(f.task("20261221", allow_shrink=True)["rows"], 2)
        self.assertEqual({k[3] for k in Library(f.lib).index}, {"1","4"})

    def test_metadata_only_and_reject_version_rollback(self):
        row = dict(self.items[0], version="2", folder_id="99")
        self.csv.write_bytes(csv_bytes(row))
        self.assertEqual(self.submit(dry_run=True)["reuse"], 1)
        state = self.submit()
        self.assertEqual(state["stats"]["metadata"], 1)
        self.assertFalse(self.job.calls or self.job.downloads)
        new = dict(row, version="3", file_pid="new.mp4", file_md5="e" * 32)
        self.csv.write_bytes(csv_bytes(new))
        state = self.submit()
        self.assertEqual(state["stats"]["updated"], 1)
        self.assertEqual(self.job.downloads, ["new.mp4"])
        for bad in (row, dict(new, update_time=row["update_time"]-1), dict(new, file_pid="other.mp4"),
                    dict(new, album_id="7", asset_id="9"), dict(new, row_id="77"),
                    dict(new, snapshot_dt="20261219", version="4")):
            self.csv.write_bytes(csv_bytes(bad))
            with self.assertRaises(ValueError):
                self.submit()
            self.assertEqual(snapshot.read(self.fixture.state)["batch_id"], state["batch_id"])

    def test_recover_frozen_batch_after_model_failure(self):
        f = self.fixture
        self.csv.write_bytes(csv_bytes(self.items[1], self.items[2]))
        self.job.content["3.mp4"] = None
        with self.assertRaises(RuntimeError):
            self.submit()
        self.assertEqual(snapshot.read(f.state)["batch_id"], self.before["batch_id"])
        self.assertTrue((f.root / "state/uda-pending.json").exists())
        with self.assertRaisesRegex(ValueError, "待续跑"):
            f.task()
        with self.assertRaisesRegex(ValueError, "待续跑"):
            self.submit(csv_import.request_for(key="a.csv"))
        self.csv.unlink()
        self.assertEqual(self.submit(dry_run=True)["new"], 2)
        self.job.content.clear()
        self.job.calls.clear()
        self.assertEqual(self.submit()["rows"], 3)
        self.assertEqual(sum(role == "vl" for role, _ in self.job.calls), 1)
        self.assertFalse((f.root / "state/uda-pending.json").exists())

    def test_source_single_csv_multiple_parts_and_publish(self):
        remote = test_storage.Bucket()
        script = '[\n{"text":"你好,同学","start_time":0,"end_time":1}]'
        first = dict(self.items[1], asr_status=1, asr_result=script, asset_id="956012340000000001")
        second = dict(self.items[2], asr_status=0, asr_result="")
        bucket = Source(**{"_SUCCESS": b"", "part-00.csv": csv_bytes(first),
                           "part-01.csv": csv_bytes(first, second), "_temporary/part-bad.csv": b"bad"})
        key = Source.prefix + "part-00.csv"
        with patch("xwsem.storage.cos_client", return_value=bucket), patch("xwsem.snapshot.cos_client", return_value=remote):
            one = self.submit(csv_import.request_for(key=key), dry_run=True)
            self.assertEqual(one["total"], 1)
            self.assertEqual(bucket.read, [key])
            result = self.submit(csv_import.request_for(prefix=Source.prefix), publish_prefix="xwsem")
        self.assertEqual(result["rows"], 3)
        self.assertEqual(result["uda"]["last_import"]["duplicates"], 1)
        self.assertEqual(json.loads(remote.objects["xwsem/library/latest.json"])["index_id"], result["index_id"])
        batch = self.job.root / "imports" / (result["batch_id"] + ".jsonl")
        record = json.loads(batch.read_text().splitlines()[0])
        self.assertEqual(record["asr_result"], script)
        self.assertEqual(record["asset_id"], first["asset_id"])
        self.assertFalse(any("imports/" in key or key.endswith(".csv") for key in remote.objects))

    def test_bad_input_and_permission(self):
        f = self.fixture
        row = self.items[2]
        for raw in (b"", b"asset_id,album_id\r\n1,2\r\n", csv_bytes(row) + b'"incomplete',
                    csv_bytes(row, dict(row, version="3")), csv_bytes(row, dict(row, row_id="42")),
                    csv_bytes(dict(row, asset_id="9.56e17")), csv_bytes(dict(row, file_pid="../test.mp4")),
                    csv_bytes(dict(row, kind="segment")), csv_bytes(dict(row, op="remove")),
                    csv_bytes(dict(row, create_time=1790784000000)), csv_bytes(dict(row, deleted="1")),
                    csv_bytes(dict(row, file_pid="https://example.org/a.mp4"))):
            self.csv.write_bytes(raw)
            with self.assertRaises(ValueError):
                self.submit()
        self.csv.write_bytes(csv_bytes(row))
        self.assertEqual(self.submit(dry_run=True)["total"], 1)
        f.cfg["allowed_album_ids"] = [8]
        with self.assertRaisesRegex(ValueError, "授权"):
            self.submit()
        self.assertFalse(self.job.downloads or self.job.calls)
        self.assertEqual(snapshot.read(f.state)["batch_id"], self.before["batch_id"])

    def test_fail_closed_on_cos_error_or_changed_directory(self):
        request = csv_import.request_for(prefix=Source.prefix)
        bucket = Source(**{"part-00.csv": csv_bytes(self.items[2])})
        with patch("xwsem.storage.cos_client", return_value=bucket):
            with self.assertRaisesRegex(ValueError, "_SUCCESS"):
                self.submit(request)
            bucket.files[Source.prefix + "_SUCCESS"] = b""
            get = bucket.get_object
            def change(**kw):
                result = get(**kw)
                bucket.etag = "changed"
                return result
            with patch.object(bucket, "get_object", side_effect=change):
                with self.assertRaisesRegex(ValueError, "发生变化"):
                    self.submit(request)
            with patch.object(bucket, "get_object", side_effect=RuntimeError("secret_signed_url")):
                with self.assertRaisesRegex(ValueError, "下载 CSV") as error:
                    self.submit(request)
                self.assertNotIn("secret_signed_url", str(error.exception))
            with patch.dict(os.environ, XWSEM_COS_BUCKET="zyb-toufang-dmp-1253445850"):
                with self.assertRaisesRegex(ValueError, "非 DMP"):
                    self.submit(request)
        self.assertFalse(self.job.downloads or self.job.calls)
