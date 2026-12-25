"""从发布入口消费正式文件，覆盖同日多批、漏批补发、迁移、断点和结构契约。"""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from tests import test_storage, test_sync
from tools import batches, phase1_artifacts
from xwsem import snapshot
from xwsem.features.index import Library
from xwsem.evaluation.publish import lookup, publish_report
from xwsem.features.reader import lines
from xwsem.features.release import pointer, verify_release
from xwsem.features.sync import compact, migrate_library, publish_current, restore_state
from xwsem.layout import partition
from xwsem.records import encode, sha
from xwsem.resources import ROOT


def key(row):
    return tuple(row[k] for k in ("scope_id", "kind", "album_id", "asset_id"))


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        self.job = test_sync.DailyTest()
        self.job.setUp()
        self.addCleanup(self.job.doCleanups)
        self.root, self.lib = self.job.root, self.job.lib
        self.remote = test_storage.Bucket()
        self.enterContext(patch.dict(os.environ, XWSEM_STORAGE_CONFIG=str(ROOT / "tests/fixtures/storage.json"),
                                     XWSEM_READBACK="cos"))
        self.enterContext(patch("xwsem.snapshot.cos_client", return_value=self.remote))

    def test_consumer_replay_schema_and_compaction(self):
        base = self.job.init()
        self.assertEqual(self.job.state, self.root / "state/sync.json")
        self.assertFalse((self.lib / "full").exists())
        self.assertFalse((self.lib / "daily").exists())
        self.assertFalse(list(self.lib.rglob("failures.jsonl")))
        self.assertEqual(len(list(self.lib.glob("features/base/*/*/video.npy"))), 1)
        self.assertIn("schemas/understanding_v2.json", verify_release(self.lib, base)["schemas"])
        self.assertIn("schemas/facts_v2.json", verify_release(self.lib, base)["schemas"])
        registry = Registry().with_resources((p.name, Resource.from_contents(snapshot.read(p)))
                                             for p in (self.lib / "schemas").glob("*.json"))

        def check(name, row):
            version = 2 if name == "facts" else 1
            schema = snapshot.read(self.lib / f"schemas/{name}_v{version}.json")
            Draft202012Validator.check_schema(schema)
            Draft202012Validator(schema, registry=registry).validate(row)

        consumer = {}
        def replay(state, previous):
            self.assertEqual(snapshot.read(self.lib / "latest.json"), pointer(state))
            r = verify_release(self.lib, state)
            check("release", r)
            self.assertEqual(r["previous_release"], pointer(previous) if previous else None)
            for row in lines(self.lib / r["changes"]):
                check("changes", row)
                op = row.pop("op")
                row.pop("change")
                if op == "upsert":
                    consumer[key(row)] = row
                else:
                    self.assertNotIn("file_pid", row)
                    consumer.pop(key(row))
            actual = {}
            for row in lines(self.lib / r["catalog"]):
                check("catalog", row)
                actual[key(row)] = row
                part = self.lib / "features/base" / r["feature_version"] / row["part_id"]
                facts = list(lines(part / "facts.jsonl"))[row["pos"]]
                self.assertEqual(facts["feature_id"], row["feature_id"])
                check("facts", facts)
                check("metadata", next(lines(part / "metadata.jsonl")))
            self.assertEqual(consumer, actual)
            return r

        self.assertEqual(replay(base, None)["counts"], {"added": 4})
        self.job.db.executescript("""
            UPDATE tblXwFinishedVideo SET folder_id=8,update_time=130 WHERE id=1;
            UPDATE tblXwFinishedVideo SET file_pid='replacement',update_time=115 WHERE id=2;
            UPDATE tblXwFinishedVideo SET album_id=9,update_time=120 WHERE id=3;
            DELETE FROM tblXwFinishedVideo WHERE id=4;
        """)
        new = self.job.apply(self.job.export(reconcile=True), evaluate_changes=False)
        self.assertNotIn("reports", new)
        self.assertEqual(replay(new, base)["counts"], {"metadata": 1, "added": 1, "removed": 2, "updated": 1})
        empty = self.job.apply(self.job.export(300, overlap=300))
        self.assertEqual(replay(empty, new)["counts"], {})
        merged = compact(self.lib, part_rows=2)
        self.assertEqual(merged["batch_id"], empty["batch_id"])
        self.assertEqual(replay(merged, empty)["counts"], {"relocated": 3})
        self.assertEqual(len(list(self.lib.glob("changes/dt=19700101/*.jsonl"))), 4)
        self.job.db.execute("UPDATE tblXwAlbum SET deleted=1")
        gone = self.job.apply(self.job.export(400))
        self.assertEqual(replay(gone, merged)["counts"], {"removed": 3})
        self.assertFalse(consumer)

    def test_backfill_remote_chain_and_restore(self):
        self.job.init(publish_prefix="xwsem")
        mid = self.job.apply(self.job.export())
        self.job.db.execute("UPDATE tblXwFinishedVideo SET deleted=1,update_time=250 WHERE id=1")
        last = self.job.apply(self.job.export(300), publish_prefix="xwsem")
        remote = self.remote.objects
        self.assertIn("xwsem/library/" + mid["release"], remote)
        self.assertEqual(json.loads(remote["xwsem/library/latest.json"]), pointer(last))
        restored = self.root / "restored/library"
        for name, data in remote.items():
            path = restored / Path(name).relative_to("xwsem/library")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.assertEqual(Library(restored).verify()["rows"], 3)
        self.assertEqual(restore_state(restored)["last_success_s"], 300)
        self.assertEqual(Library(restored).verify()["rows"], 3)
        stale = remote["xwsem/library/latest.json"]
        remote["xwsem/library/latest.json"] = stale.replace(last["release_id"].encode(), b"a"*64)
        with self.assertRaisesRegex(ValueError, "拒绝覆盖"):
            publish_current(self.lib, "xwsem")

    def test_head_written_then_connection_lost(self):
        base = self.job.init(publish_prefix="xwsem")
        path = self.job.export()
        upload = self.remote.put_object
        def interrupted(**kw):
            upload(**kw)
            if kw["Key"].endswith("latest.json"):
                raise OSError("disconnected")
        with patch.object(self.remote, "put_object", side_effect=interrupted), self.assertRaises(OSError):
            self.job.apply(path, publish_prefix="xwsem")
        self.assertEqual(snapshot.read(self.lib / "latest.json"), pointer(base))
        saved = json.loads(self.remote.objects["xwsem/library/latest.json"])
        self.assertEqual(pointer(self.job.apply(path, publish_prefix="xwsem")), saved)

    def test_pointer_ahead_of_local_progress(self):
        self.job.init()
        previous = self.job.state.read_bytes()
        new = self.job.apply(self.job.export())
        self.job.state.write_bytes(previous)
        with self.assertRaisesRegex(ValueError, "restore-state"):
            Library(self.lib)
        self.assertEqual(restore_state(self.lib)["release_id"], new["release_id"])
        self.assertEqual(Library(self.lib).verify()["rows"], 4)

    def test_report_publish_is_explicit_and_separate(self):
        first = self.job.init()
        with patch.dict(os.environ, XWSEM_DATA_ROOT=str(self.root)):
            phase1_artifacts.report("101")
            self.assertFalse(self.remote.objects)
            phase1_artifacts.report("101", "1")
        one = lookup(asset_id="101")
        batch = lookup(batch_id=one["batch_id"])
        self.assertEqual(batch["report_id"], one["report_id"])
        self.assertEqual(one["items"][0]["query"]["asset_id"], "101")
        self.assertIn("xwsem/reports/" + batch["manifest"], self.remote.objects)
        self.assertEqual(len(batch["checksums"]), 4)
        self.assertNotIn("xwsem/reports/latest.json", self.remote.objects)
        self.assertEqual(snapshot.read(self.lib / "latest.json"), pointer(first))

    def test_legacy_migration_without_media(self):
        initial = self.job.init()
        source = self.root / "old"
        stamp = sha(self.job.work / "snapshot/manifest.json")
        relative = f"full/{stamp}/snapshot"
        shutil.copytree(self.job.work / "snapshot", source / relative)
        lib = Library(self.lib)
        old_rows = [dict(row, _part=relative + "/part-000000") for _, row in lib.index.values()]
        folder = source / "index/staging"
        folder.mkdir(parents=True)
        path = folder / "current.jsonl"
        path.write_text("".join(encode(row) + "\n" for row in old_rows))
        progress = dict(lib.manifest["progress"])
        del progress["initial_batch"]
        manifest = dict(lib.manifest, progress=progress, index_format=1,
                        index_sha=sha(path), sources={relative: stamp})
        snapshot.save(folder / "manifest.json", manifest)
        index = sha(folder / "manifest.json")
        folder.rename(folder.with_name(index))
        (source / "state").mkdir()
        snapshot.save(source / "state/sync.json", dict(progress, index_id=index))
        dest = self.root / "fresh/library"
        result = migrate_library(source, dest, part_rows=2)
        self.assertEqual(result["batch_id"], initial["batch_id"])
        self.assertEqual(result["last_success_s"], initial["last_success_s"])
        self.assertEqual(Library(source).verify()["rows"], 4)
        migrated = Library(dest)
        self.assertEqual(migrated.verify()["rows"], 4)
        self.assertEqual(migrated.by_feature, lib.by_feature)
        self.assertFalse(self.job.job.downloads)
        self.assertFalse(self.job.job.calls)

    def test_cutoff_and_retry_across_midnight(self):
        self.assertEqual(partition(57599), "dt=19700101")
        self.assertEqual(partition(57600), "dt=19700102")
        self.job.init()
        with patch("tools.export_snapshot.snapshot_cursor", return_value=nullcontext(self.job.exporter.cur)):
            path = batches.delta(self.root, self.job.state, cutoff=57599)
        self.assertEqual(path.parent.name, "dt=19700101")
        self.assertEqual(path, batches.delta(self.root, self.job.state, cutoff=57605))
        state = self.job.apply(path)
        self.assertEqual(path.stem, state["batch_id"])
        self.assertIn("dt=19700101", state["release"])
        (self.lib / verify_release(self.lib, state)["changes"]).write_text("corrupt")
        with self.assertRaisesRegex(ValueError, "变更清单"):
            Library(self.lib).verify()

    def test_report_republish_after_failure_and_stale_pointer(self):
        self.job.init(publish_prefix="xwsem")
        self.job.db.execute("UPDATE tblXwFinishedVideo SET file_pid='new',update_time=150 WHERE id=1")
        first_path = self.job.export()
        self.remote.corrupt = "/business_summary.csv"
        with self.assertRaisesRegex(RuntimeError, "特征库已提交"):
            self.job.apply(first_path, publish_prefix="xwsem")
        first = snapshot.read(self.job.state)
        self.assertEqual(first["last_success_s"], 200)
        self.assertEqual(Library(self.lib).verify()["rows"], 4)
        self.assertFalse(any(k.startswith("xwsem/reports/") and k.endswith("latest.json")
                             for k in self.remote.objects))
        self.remote.corrupt = None
        self.job.job.calls.clear()
        folder = Path(first["reports"]) / "history"
        posted = publish_report(folder)
        self.assertEqual(lookup()["batch_id"], first["batch_id"])
        self.assertEqual(lookup(asset_id="101")["report_id"], posted["report_id"])
        self.assertEqual(lookup(batch_id=first["batch_id"])["batch_stats"]["total"], 1)
        self.assertEqual(publish_report(folder)["report_id"], posted["report_id"])
        self.assertFalse(self.job.job.calls)
        self.job.db.execute("UPDATE tblXwFinishedVideo SET file_pid='third',update_time=250 WHERE id=1")
        next_batch = self.job.apply(self.job.export(300), publish_prefix="xwsem")
        latest = lookup()
        self.assertEqual(latest["batch_id"], next_batch["batch_id"])
        self.assertEqual(latest["previous_release"], posted["release"])
        publish_report(folder)
        self.assertEqual(lookup(), latest)
        self.assertEqual(lookup(asset_id="101")["batch_id"], next_batch["batch_id"])
        self.assertEqual(lookup(batch_id=first["batch_id"])["report_id"], posted["report_id"])
        self.assertEqual(json.loads(self.remote.objects["xwsem/library/latest.json"]), pointer(next_batch))

    def test_scoped_asset_keys_and_batch_query_exclusions(self):
        from xwsem.evaluation.publish import asset_key
        from xwsem.evaluation.report import evaluate
        self.job.init()
        self.assertNotEqual(asset_key("101"), asset_key("101", "scopeA"))
        self.assertNotIn("../", asset_key("../path", "scope/a"))
        out = self.root / "queries"
        evaluate(self.lib, self.lib, out, selected=["101", "102"], write_pairs=True, batch_size=1)
        receipt = publish_report(out)
        rows = list(lines(out / "details.jsonl"))
        for aid in ("101", "102"):
            item, = lookup(asset_id=aid, detail=True)["items"]
            self.assertEqual(item["ranges"]["global"]["evaluated_ids"], 2)
            self.assertEqual(item["query"]["asset_id"], aid)
            self.assertEqual(item["detail"], rows[item["line"] - 1])
            detail = item["detail"]
            self.assertEqual(item["general"]["summary"], detail["query_fields"]["general"]["summary"])
            self.assertEqual(item["education"]["subjects"], ["数学"])
            self.assertEqual(item["education_labels"], detail["education_labels"])
            ref = (detail["matches"]["same_file"] or detail["matches"][detail["primary_mode"]])[0]
            self.assertEqual(item["reference"]["history"], ref["history"])
            self.assertEqual(item["reference"]["general"], ref["fields"]["general"])
            self.assertEqual(item["reference"]["education"], ref["fields"]["education"])
            self.assertEqual(item["reference"]["education_comparison"]["subjects"]["status"], "same")
            self.assertNotIn("detail", lookup(asset_id=aid)["items"][0])
        self.remote.corrupt = "/details.jsonl"
        with self.assertRaisesRegex(ValueError, "摘要校验失败"):
            lookup(asset_id="102", detail=True)
        self.remote.corrupt = None
        with self.assertRaisesRegex(ValueError, "未找到"):
            lookup(asset_id="101", scope_id="scopeA")
        self.remote.objects["xwsem/reports/" + asset_key("101", "scopeA")] = self.remote.objects[
            "xwsem/reports/" + asset_key("101")]
        with self.assertRaisesRegex(ValueError, "授权域不符"):
            lookup(asset_id="101", scope_id="scopeA", detail=True)
        self.assertFalse(any(key.endswith("pairs.jsonl") for key in self.remote.objects))
        stored = json.loads(self.remote.objects["xwsem/reports/" + receipt["manifest"]])
        self.assertEqual(stored["education_version"], 1)
        for name in ("summary.csv", "business_summary.csv", "business_report.html"):
            obj = "xwsem/reports/" + receipt["manifest"].removesuffix("manifest.json") + name
            self.assertEqual(self.remote.objects[obj], (out / name).read_bytes())
            self.assertIn(item["general"]["summary"].encode(), self.remote.objects[obj])
        self.assertNotIn("pairs.jsonl", stored["checksums"])
        self.assertEqual(stored["dtype"], "float16")
        self.assertEqual(sum(stored["dims"].values()), 1536)
        (out / "details.jsonl").write_text("invalid")
        with self.assertRaisesRegex(ValueError, "校验失败"):
            publish_report(out)
