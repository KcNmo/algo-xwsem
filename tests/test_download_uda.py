"""UDA 成片清单的 COS 交接，只使用内存对象。"""
import gzip
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools import download_uda
from xwsem.records import rows
from xwsem.resources import ROOT


BUCKET = "zyb-toufang-1253445850"
DT = "20261223"
PREFIX = f"xwsem/exports/dt={DT}/"
ROW = dict(kind="finished", album_id="1", asset_id="956012340000000001", version="2",
           file_pid="video/样例.MP4", file_type="video", asr_result='换行\n制表\t"原文"')


def shard(**fields):
    return gzip.compress((json.dumps({**ROW, **fields}, ensure_ascii=False) + "\n").encode())


class Bucket:
    def __init__(self):
        self.files = {"_SUCCESS": b"", "part-01.json.gz": shard(), "_temporary/part-03.json.gz": b"bad",
                      "part-02.json.gz": shard(asset_id="2", asr_result=None)}
        self.got = []
        self.generation = "1"

    def list_objects(self, Bucket, Prefix, Marker, MaxKeys):
        if (Bucket, Prefix) != (BUCKET, PREFIX):
            raise AssertionError("读取了其他桶或日期")
        keys = sorted(name for name in self.files if Prefix + name > Marker)
        page = [dict(Key=Prefix + name, Size=str(len(self.files[name])),
                     ETag='"tag"', LastModified=self.generation) for name in keys[:2]]
        return dict(Contents=page, IsTruncated=str(len(keys) > 2).lower())

    def get_object(self, Bucket, Key, IfMatch):
        if Bucket != BUCKET or IfMatch != '"tag"':
            raise AssertionError("未按清单版本读取源桶")
        name = Key.removeprefix(PREFIX)
        self.got.append(name)
        return dict(Body=SimpleNamespace(get_raw_stream=lambda: io.BytesIO(self.files[name])))


class DownloadTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dest = self.root / "finished.jsonl"
        self.client = Bucket()

    def test_sql_matches_sdk_and_default_path(self):
        sql = (ROOT / "docs/xwsem-finished-snapshot-df.spark.sql").read_text()
        self.assertIn(f"INSERT OVERWRITE DIRECTORY 'cosn://{BUCKET}/{PREFIX}'", sql.replace("{@date}", DT))
        with patch.dict(os.environ, XWSEM_DATA_ROOT=str(self.root)):
            path, count = download_uda.download(self.client, BUCKET, DT)
        self.assertEqual(path, self.root / "exports" / f"dt={DT}" / "finished.jsonl")
        self.assertEqual(count, 2)
        self.assertEqual(self.client.got, ["part-01.json.gz", "part-02.json.gz"])
        self.assertEqual(list(rows(path)), [ROW, dict(ROW, asset_id="2", asr_result=None)])
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        with self.assertRaises(FileExistsError):
            download_uda.download(self.client, BUCKET, DT, path)

    def test_invalid_date_and_unfinished_partition(self):
        for dt in ["20260229", "2026123", "../other"]:
            with self.assertRaises(ValueError):
                download_uda.download(self.client, BUCKET, dt, self.dest)
        for files in [{"_SUCCESS": b""}, {"part-01.json.gz": shard()}]:
            self.client.files = files
            with self.assertRaises(ValueError):
                download_uda.download(self.client, BUCKET, DT, self.dest)
        self.assertFalse(self.client.got)
        self.assertFalse(self.dest.exists())

    def test_sdk_only_host_and_explicit_config(self):
        with (patch.dict(os.environ, clear=True),
              patch.object(download_uda.storage, "settings", side_effect=FileNotFoundError)):
            cfg = download_uda.source_config()
            self.assertEqual(cfg["cos"]["bucket"], BUCKET)
            self.assertEqual(cfg["cos"]["region"], "ap-beijing")
            os.environ["XWSEM_STORAGE_CONFIG"] = "missing.json"
            with self.assertRaises(FileNotFoundError):
                download_uda.source_config()

    def test_bad_data_leaves_no_partial_file(self):
        for payload in (shard()[:-5], shard(kind="segment"), shard(file_pid="/../bad.mp4"), gzip.compress(b"")):
            self.client.files = {"_SUCCESS": b"", "part-01.json.gz": payload}
            with self.assertRaises((ValueError, EOFError, OSError)):
                download_uda.download(self.client, BUCKET, DT, self.dest)
            self.assertEqual(list(self.root.iterdir()), [])

    def test_overwrite_during_download(self):
        get = self.client.get_object

        def change(**kwargs):
            self.client.generation = "2"
            return get(**kwargs)

        with patch.object(self.client, "get_object", side_effect=change):
            with self.assertRaisesRegex(ValueError, "发生变化"):
                download_uda.download(self.client, BUCKET, DT, self.dest)
        self.assertEqual(list(self.root.iterdir()), [])
