"""DMP 私有上传、双通道回读和水位提交。所有对象均在内存中。"""
from contextlib import nullcontext, redirect_stdout
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests import test_sync
from tools import storage_check
from xwsem import media, snapshot, storage
from xwsem.features.sync import publish_current
from xwsem.resources import ROOT


class Exists(Exception):
    def get_error_code(self):
        return "FileAlreadyExists"


class Missing(Exception):
    def get_error_code(self):
        return "NoSuchKey"


class Bucket:
    def __init__(self):
        self.objects = {}
        self.corrupt = None

    def put_object(self, Bucket, Key, Body, **options):
        if (Bucket != "zyb-toufang-dmp-1253445850" or options.get("ACL") != "private"
                or not options.get("EnableMD5") or (options.get("ForbidOverwrite") != "true" and not Key.endswith("/latest.json"))):
            raise AssertionError("非预期的上传参数")
        if Key in self.objects and "/reports/" in Key and options.get("ForbidOverwrite") != "true":
            assert options["IfMatch"] == hashlib.sha256(self.objects[Key]).hexdigest()
        if Key in self.objects and options.get("ForbidOverwrite") == "true":
            raise Exists()
        self.objects[Key] = Body.read()

    def get_object(self, Bucket, Key, Range=None):
        if Key not in self.objects:
            raise Missing()
        payload = self.objects[Key]
        if Range:
            start, end = map(int, Range.removeprefix("bytes=").split("-"))
            payload = payload[start:end + 1]
        if self.corrupt and Key.endswith(self.corrupt):
            payload = b"!" + payload[1:]
        return {"Body": SimpleNamespace(get_raw_stream=lambda: io.BytesIO(payload)),
                "ETag": hashlib.sha256(payload).hexdigest()}


class StorageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.remote = Bucket()
        self.enterContext(patch.dict(os.environ, {
            "ZYB_CLUSTER_TYPE": "docker",
            "XWSEM_STORAGE_CONFIG": str(ROOT / "tests/fixtures/storage.json"),
            "XWSEM_EXPORT_CONFIG": str(ROOT / "tests/fixtures/export.json"),
        }, clear=True))
        self.enterContext(redirect_stdout(io.StringIO()))

    def local_config(self):
        path = self.root / "storage.local.json"
        os.environ["XWSEM_STORAGE_CONFIG"] = str(path)
        return path, snapshot.read(ROOT / "tests/fixtures/storage.json")

    def test_repair_fields_and_credential_precedence(self):
        path, cfg = self.local_config()
        cfg["cos"].update(secretId="reader", secretKey="source-secret", token="reader-token")
        cfg["output"].update(secretId="out", secretKey="writer-secret")
        snapshot.save(path, dict(integrations=dict(cos=cfg["cos"], zos=cfg["zos"]), output=cfg["output"]))
        loaded = storage.settings()
        self.assertEqual(storage.credentials(loaded), ("reader", "source-secret", "reader-token"))
        self.assertEqual(storage.credentials(loaded, output=True), ("out", "writer-secret", None))
        with patch.dict(os.environ, XWSEM_COS_SECRET_ID="other"):
            with self.assertRaisesRegex(ValueError, "SECRET_KEY"):
                storage.credentials(loaded)
        with patch.dict(os.environ, XWSEM_COS_SECRET_ID="other", XWSEM_COS_SECRET_KEY="new"):
            self.assertEqual(storage.credentials(loaded), ("other", "new", None))
            self.assertEqual(storage.credentials(loaded, output=True), ("out", "writer-secret", None))
        self.assertEqual(loaded["cos"]["timeout_s"], 30)
        self.assertEqual(storage_check.credential_status(False), "ready")
        self.assertEqual(storage_check.credential_status(True), "ready")

    def test_legacy_config_and_limits(self):
        path, cfg = self.local_config()
        cfg["cos"] = dict(region="ap-beijing", bucket="video-1234", timeout_s=60)
        cfg["zos"] = dict(bucket="zyb-toufang-dmp", socket="/tmp/test.sock", retry=2,
                          connect_timeout_s=.2, timeout_s=300, devPrefix="empty")
        snapshot.save(path, cfg)
        loaded = storage.settings()
        self.assertEqual(loaded["cos"]["timeout_s"], 60)
        self.assertEqual(loaded["cos"]["downloadMode"], "sdk")
        self.assertEqual(loaded["zos"]["connect_timeout_s"], .2)
        self.assertEqual(storage.zos_route(loaded["zos"]), ("sidecar", "http://zos", "/tmp/test.sock"))
        with patch.dict(os.environ, XWSEM_COS_DOWNLOAD_MODE="public"):
            with self.assertRaisesRegex(ValueError, "isPublic"):
                storage_check.credential_status(False)
        cfg["zos"]["timeout_s"] = -1
        snapshot.save(path, cfg)
        with self.assertRaises(ValueError):
            storage.settings()

    def test_source_error_suppresses_sdk_detail(self):
        path = self.root / "history.jsonl"
        snapshot.save(path, dict(kind="finished", album_id="2", version=1, asset_id="7", file_pid="test"))
        with patch("xwsem.media.cos_client", side_effect=ValueError("secret-query-string")):
            with self.assertRaisesRegex(ValueError, "原片下载失败") as ctx:
                storage_check.check_source(manifest=path)
        self.assertNotIn("secret-query-string", str(ctx.exception))

    def test_per_bucket_zos_routing(self):
        path, cfg = self.local_config()
        zos = cfg["zos"]
        zos["localProxy"] = "https://local.example"
        zos["buckets"][0]["addr"] = "https://video.example"
        snapshot.save(path, cfg)
        route = storage.settings()["zos"]
        self.assertEqual(storage.zos_route(route)[0], "sidecar")
        self.assertEqual((route["timeout_s"], route["connect_timeout_s"]), (360, .5))
        with patch.dict(os.environ, ZYB_CLUSTER_TYPE=""):
            self.assertEqual(storage.zos_route(route), ("localProxy", "https://local.example", None))
        zos["buckets"][1]["addr"] = "http://dmp.example:9000"
        snapshot.save(path, cfg)
        self.assertEqual(storage.zos_route(storage.settings()["zos"]),
                         ("bucket.addr", "http://dmp.example:9000", None))
        with patch.dict(os.environ, XWSEM_ZOS_ADDR="http://user:pass@wrong.example"):
            with self.assertRaises(ValueError):
                storage.validate_output(storage.settings())
        zos["buckets"].append(zos["buckets"][1])
        snapshot.save(path, cfg)
        with self.assertRaisesRegex(ValueError, "重复"):
            storage.settings()

    @unittest.skipUnless(importlib.util.find_spec("httpx"), "需要 cos 依赖组")
    def test_public_key_download_without_credentials(self):
        import httpx
        os.environ["XWSEM_COS_DOWNLOAD_MODE"] = "public"
        cfg = storage.settings()["cos"]
        self.assertEqual(storage_check.credential_status(False), "public")
        self.assertEqual(storage_check.credential_status(True), "missing")
        self.assertEqual(media.public_url(cfg, "dir/1 2.mp4"), cfg["origin"] + "/dir/1%202.mp4")
        for locator in ("https://other.invalid/a.mp4", cfg["origin"] + "/foo?token=secret",
                        cfg["origin"] + "/%2E%2E/asset", "a/../b", "a#secret"):
            with self.assertRaises(ValueError):
                media.public_url(cfg, locator)
        manifest = self.root / "history.jsonl"
        snapshot.save(manifest, dict(kind="finished", album_id="2", version=1, asset_id="7",
                                     file_pid="a.mp4", file_size=3, file_md5="900150983cd24fb0d6963f7d28e17f72"))
        response = httpx.Response(200, stream=httpx.ByteStream(b"abc"))
        with patch("xwsem.media.cos_client", side_effect=AssertionError), \
                patch("httpx.stream", return_value=nullcontext(response)) as request:
            self.assertTrue(storage_check.check_source("7", manifest=manifest)["ok"])
            self.assertEqual(request.call_args.args, ("GET", cfg["origin"] + "/a.mp4"))
            self.assertFalse(request.call_args.kwargs["follow_redirects"])
            self.assertFalse(request.call_args.kwargs["trust_env"])
        for status in (302, 403):
            with patch("httpx.stream", return_value=nullcontext(httpx.Response(status))):
                with self.assertRaisesRegex(ValueError, str(status)):
                    storage_check.check_source(manifest=manifest)
        bad = httpx.Response(200, stream=httpx.ByteStream(b"xyz"))
        with patch("httpx.stream", return_value=nullcontext(bad)):
            with self.assertRaisesRegex(ValueError, "md5_mismatch"):
                storage_check.check_source(manifest=manifest)

    def test_credentials_and_distinct_bucket(self):
        env = dict(XWSEM_COS_SECRET_ID="source", XWSEM_COS_SECRET_KEY="s", XWSEM_COS_TOKEN="src-only",
                   XWSEM_OUTPUT_SECRET_ID="dest", XWSEM_OUTPUT_SECRET_KEY="d", XWSEM_OUTPUT_REGION="ap-test")
        sdk = SimpleNamespace(CosConfig=lambda **kw: kw, CosS3Client=lambda cfg: cfg)
        with patch.dict(os.environ, env), patch.dict("sys.modules", qcloud_cos=sdk):
            self.assertEqual(storage.cos_client()["Token"], "src-only")
            cfg = storage.cos_client(output=True)
            self.assertEqual((cfg["SecretId"], cfg["Token"], cfg["Region"]), ("dest", None, "ap-test"))
            del os.environ["XWSEM_OUTPUT_SECRET_KEY"]
            with self.assertRaisesRegex(ValueError, "OUTPUT_SECRET_KEY"):
                storage.cos_client(output=True)
            os.environ["XWSEM_OUTPUT_BUCKET"] = storage.settings()["cos"]["bucket"]
            with self.assertRaisesRegex(ValueError, "原片桶"):
                storage.cos_client(output=True)

    @unittest.skipUnless(importlib.util.find_spec("qcloud_cos"), "需要 cos 依赖组")
    def test_cos_sdk_headers_and_stream_without_network(self):
        os.environ.update(XWSEM_OUTPUT_SECRET_ID="example", XWSEM_OUTPUT_SECRET_KEY="fake",
                          XWSEM_READBACK="cos")
        client = storage.cos_client(output=True)
        path = self.root / "facts.jsonl"
        path.write_bytes(b'{"probe":true}\n')
        stored = {}

        def send_request(method, url, headers, **kw):
            if method == "PUT":
                self.assertEqual(headers["x-cos-acl"], "private")
                if url.endswith("latest.json"):
                    self.assertEqual(headers["If-Match"], '"prior"')
                    self.assertEqual(headers["Cache-Control"], "no-cache")
                    self.assertNotIn("x-cos-forbid-overwrite", headers)
                else:
                    self.assertEqual(headers["x-cos-forbid-overwrite"], "true")
                self.assertTrue(headers["Content-MD5"])
                stored[url] = kw["data"].read()
            else:
                self.assertEqual(method, "GET")
            content = stored[url]
            return SimpleNamespace(headers={"Content-Length": str(len(content))}, raw=io.BytesIO(content))

        with patch.object(client, "send_request", side_effect=send_request):
            result = storage.upload_checked(client, storage.settings(), path, "xwsem/probe/facts.jsonl")
            storage.upload_checked(client, storage.settings(), path, "xwsem/library/latest.json",
                                   advance=True, etag='"prior"')
            with self.assertRaisesRegex(ValueError, "仅可更新"):
                storage.upload_checked(client, storage.settings(), path, "xwsem/probe/facts.jsonl", advance=True)
        self.assertEqual(result["cos"], "verified")
        self.assertEqual(list(stored.values()), [path.read_bytes(), path.read_bytes()])

    @unittest.skipUnless(importlib.util.find_spec("httpx"), "需要 cos 依赖组")
    def test_probe_cos_and_zos_download_and_business_error(self):
        import httpx
        requests = []
        status = 200

        def route(request):
            requests.append(request)
            key = request.url.params["object"]
            return httpx.Response(status, content=self.remote.objects[key])

        with patch("xwsem.storage.cos_client", return_value=self.remote), \
                patch.object(Path, "is_socket", return_value=True), \
                patch("httpx.HTTPTransport", side_effect=lambda **kw: httpx.MockTransport(route)) as transport:
            result = storage_check.run(self.root)
            self.assertTrue(result["ok"])
            self.assertEqual(transport.call_args.kwargs["uds"], "/usr/local/var/run/zos.sock")
            self.assertEqual(len(requests), 2)
            for request, entry in zip(requests, result["objects"], strict=True):
                self.assertEqual(request.method, "POST")
                self.assertEqual(request.url.path, "/zos-proxy/bucket/method")
                self.assertEqual(dict(request.url.params), {"bucket": "zyb-toufang-dmp", "method": "download",
                                 "object": entry["key"], "devPrefix": "empty"})
                self.assertEqual((entry["cos"], entry["zos"]), ("verified", "verified"))
            status = 244
            with self.assertRaisesRegex(OSError, "ZOS HTTP 244"):
                storage_check.run(self.root / "failed")
            failed = snapshot.read(next((self.root / "failed").glob("*/result.json")))
            self.assertFalse(failed["ok"])
            self.assertEqual(failed["objects"][0]["cos"], "verified")

    def test_collision_corrupt_download_and_redaction(self):
        os.environ["XWSEM_READBACK"] = "cos"
        cfg = storage.settings()
        path = self.root / "facts.jsonl"
        path.write_bytes(b"abc")
        put = lambda: storage.upload_checked(self.remote, cfg, path, "xwsem/facts.jsonl")
        self.assertEqual(put()["put"], "uploaded")
        self.assertEqual(put()["put"], "existing")
        path.write_bytes(b"xyz")
        with self.assertRaisesRegex(OSError, "SHA-256"):
            put()
        self.assertEqual(self.remote.objects["xwsem/facts.jsonl"], b"abc")
        with patch.object(self.remote, "get_object", side_effect=ValueError("SensitiveRequest")):
            with self.assertRaisesRegex(OSError, "COS GET") as ctx:
                put()
            self.assertNotIn("SensitiveRequest", str(ctx.exception))

    def test_archive_and_daily_commit_require_verified_download(self):
        job = test_sync.DailyTest()
        self.addCleanup(job.doCleanups)
        job.setUp()
        job.init()
        old = job.state.read_bytes()
        with patch("xwsem.snapshot.cos_client", return_value=self.remote), \
                patch("xwsem.storage.zos_chunks", side_effect=lambda cfg, key: iter_stream(self.remote.objects[key])):
            self.remote.corrupt = "video.npy"
            with self.assertRaisesRegex(OSError, "COS GET"):
                publish_current(job.lib, "xwsem/base")
            self.assertEqual(job.state.read_bytes(), old)
            self.assertFalse(any(k.endswith("latest.json") for k in self.remote.objects))
            self.remote.corrupt = None
            result = publish_current(job.lib, "xwsem/base")
            self.assertEqual(result["archive_readback"], "cos+zos")
            self.assertTrue(any(k.endswith("facts.jsonl") for k in self.remote.objects))
            self.assertTrue(list(self.remote.objects)[-1].endswith("latest.json"))
            change = job.export()
            with patch("xwsem.storage.zos_chunks", side_effect=lambda *_: iter_stream(b"wrong")):
                with self.assertRaisesRegex(OSError, "ZOS download"):
                    job.apply(change, publish_prefix="xwsem/base")
            self.assertEqual(snapshot.read(job.state)["last_success_s"], 100)
            self.assertEqual(job.apply(change, publish_prefix="xwsem/base")["last_success_s"], 200)
            # 已在本地提交的同一批次补加 --publish 时也必须确实归档。
            local = job.export(end=300)
            self.assertNotIn("archive", job.apply(local))
            published = job.apply(local, publish_prefix="xwsem/base")
            self.assertTrue(published["replay"])
            self.assertEqual(published["archive_readback"], "cos+zos")
            self.assertEqual(published["last_success_s"], 300)


def iter_stream(data):
    yield data
