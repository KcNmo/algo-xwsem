"""单条原片读取检查，与合成对象的 DMP 写入和回读检查相互独立。"""
import argparse
from datetime import datetime, timezone
from pathlib import Path
import re
import tempfile
import uuid

import numpy as np

from xwsem import media, snapshot, storage
from xwsem.finished_range import FinishedRange
from xwsem.records import DIMS, encode, rows
from xwsem.resources import ROOT
from xwsem.layout import data_root


def check_source(query_id="", local_media=None, manifest=None):
    dates = FinishedRange.configured()
    if manifest is None:
        from tools.phase1_artifacts import initial
        manifest = initial()
    if not manifest.is_file():
        raise ValueError("请先导出或上传素材清单")
    row = next((r for r in rows(manifest) if r["kind"] == "finished" and dates.includes(r) and r.get("file_pid")
                and (not query_id or r["asset_id"] == query_id)), None)
    if row is None:
        raise ValueError("清单里没有匹配的成片或缺少 file_pid")
    cfg = snapshot.read(ROOT / "configs/inference.json")
    mode = "local" if local_media else storage.settings()["cos"]["downloadMode"]
    print(f"验收原片 {row['asset_id']}，读取方式 {mode}", flush=True)
    with tempfile.TemporaryDirectory() as directory:
        try:
            source = media.Media(local_media, cfg["max_file_bytes"])
            digest, size = source.fetch(row, Path(directory) / "video")
        except Exception as exc:
            # SDK 错误可能包含签名或完整 URL。
            if isinstance(exc, ValueError) and re.fullmatch(
                    r"size_limit|size_mismatch|md5_mismatch|invalid_object_key|invalid_media_url|"
                    r"media_origin_not_allowed|public_cos_http_[0-9]{3}", str(exc)):
                raise
            status = getattr(exc, "get_status_code", lambda: "")()
            if not re.fullmatch("[0-9]{3}", str(status)):
                status = ""
            raise ValueError(f"原片下载失败，{type(exc).__name__} {status}") from None
    if row.get("content_id") and row["content_id"] != digest:
        raise ValueError("content_mismatch")
    result = dict(ok=True, mode=mode, asset_id=row["asset_id"], bytes=size, sha256=digest,
                  asr_in_manifest=bool(row.get("asr_result")))
    print(encode(result))
    return result


def credential_status(output):
    """仅给 Shell 返回状态，密钥不通过标准输出转交。"""
    cfg = storage.settings()
    if not output and cfg["cos"]["downloadMode"] == "public":
        if not cfg["cos"]["isPublic"]:
            raise ValueError("原片桶未明确配置 isPublic=true")
        return "public"
    return "ready" if storage.credentials(cfg, output=output) else "missing"


def run(root=None):
    root = root or data_root() / "tmp/storage-check"
    cfg = storage.settings()
    dest = cfg["output"]
    nonce = uuid.uuid4().hex
    folder = root / nonce
    folder.mkdir(parents=True)
    result = dict(ok=False, started_at=datetime.now(timezone.utc).isoformat(), bucket=dest["bucket"],
                  region=dest["region"], readback=dest["readback"], objects=[])
    report = folder / "result.json"
    print(f"存储验收结果 {report}", flush=True)
    try:
        if dest["readback"] == "cos+zos":
            route, address, socket = storage.zos_route(cfg["zos"])
            result.update(zos_bucket=cfg["zos"]["bucket"], proxySource=route,
                          transport="unix" if socket else "http", proxyAddress=address, socket=socket)
            print(f"ZOS 路由 {route}，目标 {socket or address}", flush=True)
        client = storage.cos_client(output=True, cfg=cfg)
        (folder / "facts.jsonl").write_text(encode(dict(probe=nonce, text="素材向量存储验收")) + "\n")
        vector = np.random.default_rng().standard_normal((1, DIMS["video"])).astype(np.float16)
        np.save(folder / "video.npy", vector, allow_pickle=False)
        for name in ("facts.jsonl", "video.npy"):
            key = f"{dest['prefix']}/_checks/{nonce}/{name}"
            item = {}
            result["objects"].append(item)
            storage.upload_checked(client, cfg, folder / name, key, item)
            print(encode(item), flush=True)
        result["ok"] = True
    except (OSError, ValueError, ImportError) as exc:
        result["error"] = str(exc)
        raise
    finally:
        snapshot.save(report, result)
    print(f"验收通过，{dest['readback']} 两个对象的字节数和 SHA-256 均一致。")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", default="output",
                        choices=("source", "output", "source-credentials", "output-credentials"))
    parser.add_argument("--query-id", default="")
    parser.add_argument("--local-media", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "source":
            check_source(args.query_id, args.local_media)
        elif args.action == "output":
            run()
        else:
            print(credential_status(args.action == "output-credentials"))
    except (OSError, ValueError, ImportError) as exc:
        raise SystemExit(f"验收未通过 · {exc}") from None
