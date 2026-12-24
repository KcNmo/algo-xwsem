"""COS、DMP 和 ZOS 配置。接受早期的扁平字段和 repair 风格的分桶配置。"""
import json
import math
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from .resources import ROOT


def _seconds(value):
    if isinstance(value, str):
        duration = re.fullmatch(r"(\d+(?:\.\d+)?)(ms|s)", value)
        if not duration:
            raise ValueError("存储超时应为秒数或带 ms、s 的正数")
        value = float(duration[1]) / (1000 if duration[2] == "ms" else 1)
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("存储超时必须为正数")
    return value


def origin(value):
    """完整来源精确匹配，禁止路径、签名、认证信息及重定向目标。"""
    try:
        if not isinstance(value, str) or re.search(r"[\s\\?#]", value):
            raise ValueError
        uri = urlsplit(value)
        if (uri.scheme not in ("http", "https") or not uri.hostname or uri.username is not None
                or uri.path not in ("", "/") or uri.port == 0):
            raise ValueError
        return f"{uri.scheme}://{uri.netloc.lower()}"
    except ValueError:
        raise ValueError("COS 来源或 ZOS 代理须为有效的 HTTP(S) 来源地址") from None


def _logical(bucket):
    return re.sub(r"-[0-9]+$", "", bucket)


def _zos(section, source, output):
    client = section.get("client", {})
    entries = section.get("buckets")
    if entries is None:
        # 旧配置仅有 DMP 逻辑桶，不推断原片已开放。
        entries = [section]
    if not isinstance(client, dict) or not isinstance(entries, list):
        raise ValueError("zos.client 应为对象，zos.buckets 应为数组")
    buckets = {}
    for item in entries:
        name = item.get("bucket") if isinstance(item, dict) else None
        if not isinstance(name, str) or not name or name in buckets:
            raise ValueError("ZOS 逻辑桶名称为空或重复")
        buckets[name] = item
    source["isPublic"] = buckets.get(_logical(source["bucket"]), {}).get("isPublic") is True
    name = os.getenv("XWSEM_ZOS_BUCKET") or section.get("bucket") or _logical(output["bucket"])
    bucket = buckets.get(name, {})
    retry = client.get("retry", section.get("retry", 1))
    if type(retry) is not int or retry < 0:
        raise ValueError("ZOS retry 必须是非负整数")
    return dict(bucket=name, configured=bool(bucket), devPrefix=bucket.get("devPrefix"),
                addr=os.getenv("XWSEM_ZOS_ADDR") or bucket.get("addr"),
                localProxy=os.getenv("XWSEM_ZOS_LOCAL_PROXY") or section.get("localProxy"),
                socket=os.getenv("XWSEM_ZOS_SOCKET") or section.get("socket", "/usr/local/var/run/zos.sock"),
                connect_timeout_s=_seconds(client.get("connectTimeout", section.get("connect_timeout_s", "500ms"))),
                timeout_s=_seconds(client.get("timeout", section.get("timeout_s", "360000ms"))), retry=retry)


def settings():
    override = os.getenv("XWSEM_STORAGE_CONFIG")
    path = Path(override) if override else ROOT / "configs/storage.json"
    if not override and not path.exists():
        path = ROOT / "configs/storage.example.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("存储配置必须为 JSON 对象")
    integrations = raw.get("integrations", raw)
    if not isinstance(integrations, dict) or not all(isinstance(v, dict) for v in
            (integrations.get("cos"), integrations.get("zos"), raw.get("output"))):
        raise ValueError("存储配置需要 cos、zos 和独立的 output 对象")
    source, output = integrations["cos"], raw["output"]
    for name, group in (("COS", source), ("OUTPUT", output)):
        for key in ("region", "bucket"):
            env = f"XWSEM_{name}_{key.upper()}"
            value = os.getenv(env) or group.get(key)
            if not isinstance(value, str) or not re.fullmatch("[a-z0-9-]+", value):
                raise ValueError(f"{env} 配置无效")
            group[key] = value
    source["timeout_s"] = _seconds(source.get("requestTimeoutSeconds", source.get("timeout_s", 30)))
    source["downloadMode"] = os.getenv("XWSEM_COS_DOWNLOAD_MODE") or source.get("downloadMode", "sdk")
    if source["downloadMode"] not in ("sdk", "public"):
        raise ValueError("cos.downloadMode 仅支持 sdk 或 public")
    origins = source.get("origins") or []
    if os.getenv("XWSEM_COS_ORIGINS"):
        origins = [x.strip() for x in os.environ["XWSEM_COS_ORIGINS"].split(",") if x.strip()]
    if not isinstance(origins, list):
        raise ValueError("cos.origins 应为来源数组")
    source["origin"] = f"https://{source['bucket']}.cos.{source['region']}.myqcloud.com"
    source["origins"] = [source["origin"], *(origin(value) for value in origins)]
    prefix = output.get("prefix", "xwsem")
    output["prefix"] = os.getenv("XWSEM_OUTPUT_PREFIX") or ("xwsem" if prefix == "xwsem/phase1" else prefix)
    output["readback"] = os.getenv("XWSEM_READBACK") or output.get("readback")
    if output["readback"] not in ("cos", "cos+zos"):
        raise ValueError("readback 仅支持 cos 或 cos+zos")
    if not isinstance(output["prefix"], str) or not all(
            re.fullmatch(r"[a-zA-Z0-9_.-]+", p) and p not in (".", "..") for p in output["prefix"].split("/")):
        raise ValueError("DMP 输出前缀无效")
    zos = _zos(integrations["zos"], source, output)
    return dict(cos=source, output=output, zos=zos)


def credentials(cfg, *, output=False):
    """返回一个完整凭证组。环境变量优先，禁止混用不同来源的密钥和令牌。"""
    for name in (("output", "cos") if output else ("cos",)):
        prefix = f"XWSEM_{name.upper()}_"
        values = [os.getenv(prefix + field) for field in ("SECRET_ID", "SECRET_KEY", "TOKEN")]
        if not any(values):
            values = [cfg[name].get(field) for field in ("secretId", "secretKey", "token")]
        if any(value is not None and not isinstance(value, str) for value in values):
            raise ValueError(f"{name} 凭证必须为字符串或 null")
        if any(values):
            sid, key, token = ((item or "").strip() for item in values)
            if not sid or not key:
                raise ValueError(f"请成组提供 {prefix}SECRET_ID 和 {prefix}SECRET_KEY 或 {name} 配置凭证")
            return sid, key, token or None
    return None


def zos_route(zos):
    """仅当前逻辑桶的 addr 能覆盖集群边车。连接失败时不自动换路由。"""
    if zos["addr"]:
        return "bucket.addr", origin(zos["addr"]), None
    if os.getenv("ZYB_CLUSTER_TYPE"):
        if not isinstance(zos["socket"], str) or not Path(zos["socket"]).is_absolute():
            raise ValueError("ZOS 边车需要绝对 socket 路径")
        return "sidecar", "http://zos", zos["socket"]
    if not zos["localProxy"]:
        raise ValueError("未指定 ZOS 代理，请设置 ZYB_CLUSTER_TYPE=docker 或 zos.localProxy")
    return "localProxy", origin(zos["localProxy"]), None
