"""COS 原片读取和 DMP 私有对象写入。正式归档与验收使用同一条回读路径。"""
import hashlib
import os
from pathlib import Path
import re

from .storage_config import credentials, settings, zos_route

CHUNK = 1024 * 1024


class VerificationError(ValueError):
    """仅包含可打印的校验错误，不透传客户端异常正文。"""


def validate_output(cfg):
    dest, zos = cfg["output"], cfg["zos"]
    if dest["bucket"] == cfg["cos"]["bucket"]:
        raise ValueError("原片桶不能作为 DMP 输出桶")
    if dest["readback"] == "cos+zos":
        if not zos["configured"] or not re.fullmatch(re.escape(zos["bucket"]) + r"-[0-9]+", dest["bucket"]):
            raise ValueError("DMP 物理桶与 ZOS 逻辑桶不匹配")
        zos_route(zos)


def cos_client(*, output=False, cfg=None):
    from qcloud_cos import CosConfig, CosS3Client
    cfg = cfg or settings()
    if output:
        validate_output(cfg)
    group = credentials(cfg, output=output)
    if not group:
        raise ValueError("请配置 DMP 写入凭证" if output else "请配置原片 COS 读取凭证")
    sid, secret, token = group
    return CosS3Client(CosConfig(
        Region=cfg["output" if output else "cos"]["region"], SecretId=sid, SecretKey=secret,
        Token=token, Scheme="https", Timeout=cfg["cos"]["timeout_s"]))


def zos_chunks(cfg, key):
    """对齐 algo-xwrepair 的分桶路由与 download 协议。"""
    zos = cfg["zos"]
    _, address, socket = zos_route(zos)
    if socket and not Path(socket).is_socket():
        raise VerificationError(f"未找到 ZOS 边车套接字 {socket}，请检查边车及共享挂载")
    import httpx
    params = {"bucket": zos["bucket"], "method": "download", "object": key}
    if os.getenv("RUN_ENV") not in ("prod", "tips") and zos.get("devPrefix"):
        params["devPrefix"] = zos["devPrefix"]
    timeout = httpx.Timeout(zos["timeout_s"], connect=zos["connect_timeout_s"])
    transport = httpx.HTTPTransport(uds=socket, retries=zos["retry"], trust_env=False)
    with httpx.Client(transport=transport, timeout=timeout, trust_env=False) as client:
        with client.stream("POST", address + "/zos-proxy/bucket/method", params=params, follow_redirects=False,
                           headers={"Content-Type": "application/x-www-form-urlencoded"}, content=b"") as response:
            if response.status_code != 200:
                raise VerificationError(f"ZOS HTTP {response.status_code}，请检查桶映射、devPrefix 和读取权限")
            yield from response.iter_bytes(CHUNK)


def cos_chunks(client, params):
    with client.get_object(**params)["Body"].get_raw_stream() as stream:
        yield from iter(lambda: stream.read(CHUNK), b"")


def compare(chunks, size, digest):
    count, actual = 0, hashlib.sha256()
    try:
        for chunk in chunks:
            count += len(chunk)
            if count > size:
                raise VerificationError("回读长度超过本地文件")
            actual.update(chunk)
    finally:
        chunks.close()
    if count != size or actual.hexdigest() != digest:
        raise VerificationError("回读字节数或 SHA-256 不一致")


def upload_checked(client, cfg, path, key, receipt=None, *, advance=False, etag=None):
    """除发布指针外均禁止覆盖。重试也必须下载核验。"""
    pointer = key.endswith("/library/latest.json") or re.search(
        r"/reports/(?:(?:assets/(?:scopes/[\w~-]+/)?|by-batch/)[\w~-]+/)?latest\.json$", key)
    if advance and not pointer:
        raise ValueError("仅可更新素材库或报告发布指针")
    validate_output(cfg)
    dest = cfg["output"]
    params = {"Bucket": dest["bucket"], "Key": key}
    result = {} if receipt is None else receipt
    with path.open("rb") as src:
        size = os.fstat(src.fileno()).st_size
        digest = hashlib.file_digest(src, "sha256").hexdigest()
        src.seek(0)
        result.update(key=key, bytes=size, sha256=digest)
        stage = "COS PUT"
        try:
            try:
                options = {} if advance else {"ForbidOverwrite": "true"}
                if pointer:
                    options["CacheControl"] = "no-cache"
                    if advance and etag:
                        options["IfMatch"] = etag
                client.put_object(**params, Body=src, ACL="private", EnableMD5=True, **options)
                result["put"] = "uploaded"
            except Exception as exc:
                if getattr(exc, "get_error_code", lambda: "")() not in ("FileAlreadyExists", "PreconditionFailed"):
                    raise
                result["put"] = "existing"
            stage = "COS GET"
            compare(cos_chunks(client, params), size, digest)
            result["cos"] = "verified"
            if dest["readback"] == "cos+zos":
                stage = "ZOS download"
                compare(zos_chunks(cfg, key), size, digest)
                result["zos"] = "verified"
        except Exception as exc:
            # 不把 SDK 的请求头、签名 URL 或代理响应正文写入异常和验收文件。
            code = getattr(exc, "get_error_code", lambda: "")()
            detail = code if isinstance(code, str) and re.fullmatch("[A-Za-z0-9_]+", code) else type(exc).__name__
            if isinstance(exc, VerificationError):
                detail = str(exc)
            raise OSError(f"{stage} 失败，{key}，{detail}") from None
    return result
