"""手动成片 CSV 只补充清单内的记录。独立于每日完整快照和日期覆盖进度。"""
from collections import Counter
import csv
from datetime import datetime
import json
from pathlib import Path
import re
import sqlite3

from xwsem import storage
from xwsem.features.index import active_key
from xwsem.features.planner import unchanged_feature
from xwsem.finished_range import BEIJING, DAY, FinishedRange, coverage, csv_progress
from xwsem.media import object_key
from xwsem.records import digest, encode, sha, validate_row

from . import download_uda
from .uda_manifest import check_day, check_version, selection

REQUIRED = {"row_id", "asset_id", "album_id", "version", "create_time", "update_time", "file_pid"}
NUMBERS = {"create_time", "update_time", "source", "asr_status", "file_size", "duration_ms"}
COLUMNS = REQUIRED | NUMBERS | {"kind", "file_type", "file_md5", "folder_id", "source_ref_id", "asr_result",
                                "snapshot_dt"}


def request_for(local=None, key=None, prefix=None):
    if sum(bool(v) for v in (local, key, prefix)) != 1:
        raise ValueError("import 只接受一个 --input、--cos-key 或 --cos-prefix")
    if local:
        value = str(Path(local).expanduser().absolute())
    elif prefix:
        value = object_key(prefix.removesuffix("/")) + "/"
    else:
        value = object_key(key)
    if not prefix and not value.lower().endswith(".csv"):
        raise ValueError("请指定 .csv 素材清单")
    return dict(command="import", source="local" if local else "prefix" if prefix else "key", path=value)


def materialize(request, temp):
    """签名读源桶，目录要求成功标记和稳定清单。绝不从 URL 取凭证或改写输出桶。"""
    source, path = request["source"], request["path"]
    if source == "local":
        local = Path(path)
        before = local.stat()
        yield local
        after = local.stat()
        if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
            raise ValueError("读取期间本地 CSV 清单发生变化，请重新导入")
        return
    cfg = download_uda.source_config()
    bucket = cfg["cos"]["bucket"]
    if bucket == cfg.get("output", {}).get("bucket") or bucket == "zyb-toufang-dmp-1253445850":
        raise ValueError("CSV 清单须使用非 DMP 的 COS 源桶")
    try:
        client = storage.cos_client(cfg=cfg)

        def inventory():
            if source == "prefix":
                return download_uda.inventory(client, bucket, path, csv_files=True)
            headers = {k.lower(): v for k, v in client.head_object(Bucket=bucket, Key=path).items()}
            return {path: (int(headers["content-length"]), headers["etag"], headers.get("last-modified"))}

        files = inventory()
        for key, (size, etag, _) in sorted(files.items()):
            if source == "prefix" and key == path + "_SUCCESS":
                continue
            target = temp / "part.csv"
            with target.open("wb") as dst:
                for chunk in storage.cos_chunks(client, dict(Bucket=bucket, Key=key, IfMatch=etag)):
                    dst.write(chunk)
                if not size or dst.tell() != size:
                    raise storage.VerificationError("CSV 文件为空或下载长度不符")
            yield target
        if inventory() != files:
            raise storage.VerificationError("下载期间 CSV 清单发生变化，请重新导入")
    except storage.VerificationError:
        raise
    except Exception as exc:
        raise ValueError(f"下载 CSV 失败，请检查源桶、路径和 SDK 读取权限（{type(exc).__name__}）") from None


def read_csv(path):
    csv.field_size_limit(16 * 1024 * 1024)
    with path.open(encoding="utf-8-sig", newline="") as src:
        reader = csv.DictReader(src, strict=True)
        fields = reader.fieldnames or []
        names = set(fields)
        if (len(fields) != len(names) or not REQUIRED <= names <= COLUMNS
                or ("asr_result" in names) != ("asr_status" in names)):
            raise ValueError("CSV 表头缺失、重复或未知，请使用手动任务的成片字段，ASR 两列须同时提供")
        for raw in reader:
            n = reader.line_num
            if None in raw or None in raw.values():
                raise ValueError(f"CSV 第 {n} 行列数不符")
            day = raw.pop("snapshot_dt", None)
            if day == "":
                raise ValueError(f"CSV 第 {n} 行缺少快照业务日")
            row = dict({"kind": "finished", "file_type": "video"}, **raw)
            for k in NUMBERS.intersection(names):
                if row[k] == "" and k not in REQUIRED:
                    row[k] = None
                elif re.fullmatch("[0-9]{1,19}", row[k]):
                    row[k] = int(row[k])
                else:
                    raise ValueError(f"CSV 第 {n} 行 {k} 不是有效整数")
            if (row["kind"] != "finished" or row["file_type"] != "video"
                    or any(not re.fullmatch("[1-9][0-9]*", row[k]) for k in ("row_id", "asset_id", "album_id"))
                    or not re.fullmatch("0|[1-9][0-9]*", row["version"])
                    or not 0 < row["create_time"] < 10**11 or row["update_time"] >= 10**11
                    or not row["file_pid"].lower().endswith((".mp4", ".mov"))
                    or row["file_pid"] != row["file_pid"].strip()):
                raise ValueError(f"CSV 第 {n} 行成片 ID、类型、版本、时间或原片路径无效")
            object_key(row["file_pid"])
            yield validate_row(row, n), day


def collect(db, request, temp, allowed, stats):
    """临时索引限制内存用量。相同行去重，冲突时拒绝导入。"""
    db.execute("CREATE TABLE input(id TEXT PRIMARY KEY, album TEXT, asset TEXT, payload TEXT,"
               " UNIQUE(album,asset))")
    now = int(datetime.now(BEIJING).timestamp())
    dt = None
    cutoff = now + 1
    headers = None
    for path in materialize(request, temp):
        for row, day in read_csv(path):
            if not stats["total"]:
                dt, headers = day, set(row)
                if dt:
                    cutoff = int((check_day(dt) + DAY).timestamp())
            if dt != day or row.keys() != headers:
                raise ValueError("CSV 分片业务日或表头不一致")
            if row["create_time"] >= cutoff or row["update_time"] > now:
                raise ValueError("CSV 成片时间超出快照范围")
            stats["total"] += 1
            if allowed is not None and row["album_id"] not in allowed:
                stats["unauthorized"] += 1
                continue
            payload = encode(row)
            try:
                db.execute("INSERT INTO input VALUES (?,?,?,?)",
                           (row["row_id"], row["album_id"], row["asset_id"], payload))
            except sqlite3.IntegrityError:
                match = db.execute("SELECT payload FROM input WHERE id=?", (row["row_id"],)).fetchone()
                if not match or match[0] != payload:
                    raise ValueError("CSV 同一行号或成片 ID 存在冲突，停止导入") from None
                stats["duplicates"] += 1
    if not stats["total"]:
        raise ValueError("CSV 没有素材记录")
    return dt


def prepare(db, request, temp, old, cfg):
    """只生成已授权、非重复的 upsert。预估和正式执行共用判断。"""
    previous = old.state if old else dict(selection=selection(cfg), albums=[], batch_id=None,
                                          last_success_s=0, **FinishedRange.from_config(cfg).fields())
    allowed = None if previous["selection"] == "all" else set(previous["selection"])
    stats = Counter(total=0, duplicates=0, unauthorized=0, new=0, changed=0, unchanged=0,
                    reuse=0, check_media=0, file_bytes=0, unknown_size=0)
    try:
        dt = collect(db, request, temp, allowed, stats)
    except (csv.Error, UnicodeDecodeError) as exc:
        raise ValueError("CSV 编码或转义无效，请使用 UTF-8 和双引号转义") from exc
    imports = csv_progress(previous)
    min_dt = max(previous.get("uda", {}).get("source", {}).get("dt", ""), imports.get("import_dt", ""))
    ranges = coverage(previous) if old else []
    active = {k[:-1]: row for k, (_, row) in old.index.items() if k[1] == "finished"} if old else {}
    physical = {str(row["row_id"]): key for key, row in active.items()}
    counts = Counter()
    payload = temp / "import.jsonl"
    start = previous["last_success_s"]
    newest_s = 0
    with payload.open("w", encoding="utf-8") as dst:
        for (value,) in db.execute("SELECT payload FROM input ORDER BY id"):
            row = json.loads(value)
            key = active_key(row)
            prior = active.get(key)
            if ((prior and str(prior["row_id"]) != row["row_id"]) or physical.get(row["row_id"], key) != key):
                raise ValueError("CSV 行号与业务 ID 冲突，跨专辑变更请使用全量分区更新")
            if prior:
                check_version(row, prior)
                if prior["create_time"] != row["create_time"]:
                    raise ValueError("CSV 成片创建时间与库中记录不一致")
                if (prior["version"] == row["version"] and prior.get("update_time") == row["update_time"]
                        and (prior["file_pid"] != row["file_pid"]
                             or any(prior.get(k) and row.get(k) and str(prior[k]).lower() != str(row[k]).lower()
                                    for k in ("file_md5", "file_size")))):
                    raise ValueError("CSV 同版本同更新时间的原片信息冲突，请核对上游")
                if "asr_status" not in row and prior.get("asr_status") == 1:
                    raise ValueError("更新已有转写的成片须提供 ASR 两列")
                for field in ("folder_id", "source", "source_ref_id"):
                    if field in prior:
                        row.setdefault(field, prior[field])
            row["uda_record_sha"] = digest(row)
            if prior and prior.get("uda_record_sha") == row["uda_record_sha"]:
                stats["unchanged"] += 1
                stats["reuse"] += 1
                continue
            if dt and dt < min_dt:
                raise ValueError("CSV 快照早于已使用的分区，请用较新业务日导出相同创建日期范围")
            newest_s = max(newest_s, row["create_time"], row["update_time"])
            stats["changed" if prior else "new"] += 1
            if prior and unchanged_feature(old.manifest, prior, row):
                stats["reuse"] += 1
            else:
                stats["check_media"] += 1
                stats["file_bytes"] += row.get("file_size") or 0
                stats["unknown_size"] += int(not row.get("file_size"))
            if not any(r.includes(row) for r in ranges):
                row["csv_import"] = True
            counts[row["album_id"]] += 1
            dst.write(encode(dict(row, op="upsert", change_s=0)) + "\n")
    estimate = dict(stats, size_gib=round(stats["file_bytes"] / 2**30, 3), snapshot_dt=dt)
    progress = dict(import_batches=imports.get("import_batches", 0) + 1, last_import=estimate)
    # 手工整理的 CSV 可能省略业务日。不能用早于新素材的快照判定其已删除。
    progress["import_dt"] = max(min_dt, dt or datetime.fromtimestamp(newest_s, BEIJING).strftime("%Y%m%d"))
    albums = sorted(set(previous["albums"]) | counts.keys())
    parts = [dict(album_id=a, kind="finished", rows_written=counts[a], rows_expected=counts[a]) for a in albums]
    # 摘要需要有效的截止秒，发布时单独保留原每日同步进度。
    cutoff = int((check_day(dt) + DAY).timestamp()) if dt else newest_s + 1
    info = dict(mode="incremental" if old else "export", operation="import", kind="finished", cutoff_s=cutoff,
                selection=previous["selection"], albums=albums, partitions=parts,
                totals=dict(rows_expected=counts.total()), file=payload.name, sha256=sha(payload),
                rows_written=counts.total(), previous_batch=previous["batch_id"], since_s=0,
                start_s=start, csv=progress, finished_coverage=[r.record() for r in ranges],
                **FinishedRange.from_config(previous).fields())
    return payload, info
