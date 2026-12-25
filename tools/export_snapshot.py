"""只读导出授权专辑的全量清单或每日变化，检查连接、估算规模。"""
import argparse
from collections import Counter
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

from xwsem.finished_range import FinishedRange, export_config_path, mysql_checkpoint

ROOT = Path(__file__).resolve().parents[1]
CONFIG = export_config_path()
SQL = ROOT / "docs/history-manifest.sql"
DB_KEYS = ("HOST", "NAME", "USER", "PASSWORD")
ASSET_KINDS = ("finished", "segment")
REVIEW_RESULT = {1: "pending", 2: "approved", 3: "rejected"}
# 与清单完全相同的筛选条件，预估不把转写和视频路径传给客户端。
MEDIA_STATS = """
    COALESCE(SUM(CASE WHEN duration_ms>0 THEN duration_ms ELSE 0 END),0) AS duration_ms,
    COALESCE(SUM(CASE WHEN file_size>0 THEN file_size ELSE 0 END),0) AS file_bytes,
    COUNT(CASE WHEN COALESCE(duration_ms,0)<=0 THEN 1 END) AS missing_duration,
    COUNT(CASE WHEN COALESCE(file_size,0)<=0 THEN 1 END) AS missing_size,
    COUNT(CASE WHEN TRIM(COALESCE(file_pid,''))='' THEN 1 END) AS missing_key,
    COUNT(CASE WHEN TRIM(COALESCE(file_md5,''))='' THEN 1 END) AS missing_md5,
    COUNT(CASE WHEN asr_status=1 AND TRIM(COALESCE(asr_result,'')) NOT IN ('','[]','null')
               THEN 1 END) AS asr_candidates
"""
REVIEW_STATS = """
    COUNT(CASE WHEN result=1 THEN 1 END) AS pending,
    COUNT(CASE WHEN result=2 THEN 1 END) AS approved,
    COUNT(CASE WHEN result=3 THEN 1 END) AS rejected,
    COUNT(CASE WHEN result=3 AND TRIM(COALESCE(comment,''))='' THEN 1 END) AS missing_reason,
    COUNT(CASE WHEN COALESCE(reviewed_at,0)<=0 THEN 1 END) AS missing_review_time
"""


def sql_step(step):
    section = re.search(rf"^-- Q{step} .*?\n(.*?);", SQL.read_text(encoding="utf-8"), re.M | re.S)
    if not section:
        raise ValueError(f"找不到清单 SQL Q{step}")
    return re.sub(r":([a-z_]+)", r"%(\1)s", section[1])


def statements(kind):
    """由同一段 SQL 构造统计和分页查询，单一类型不依赖其他业务表。"""
    step = {"finished": 2, "segment": 3, "review": 5}[kind]
    base, page = sql_step(step).split("-- PAGE")
    base = re.sub(r"--[^\n]*", "", base).strip()
    extra = REVIEW_STATS if kind == "review" else MEDIA_STATS
    totals = f"SELECT COUNT(*) AS rows_expected, COALESCE(MAX(row_id),0) AS max_id, {extra} FROM ({base}) src"
    return totals, base + page


def queries():
    return [sql_step(1), *(statements(kind)[1] for kind in ASSET_KINDS)]


def export(cur, albums, cutoff, output, *, dates=None):
    """保留旧版调用接口。调用方提供已授权的专辑、只读事务游标和文本流。"""
    dates = dates or FinishedRange.from_config(load_config(CONFIG))
    tasks = []
    for album in identifiers(albums):
        cur.execute(sql_step(1), dict(album_id=album, cutoff_s=cutoff, **dates.sql_params()))
        tasks.extend(dict(row, album_id=str(album)) for row in cur.fetchall())
    report = dict(cutoff_s=cutoff, partitions=tasks, by_kind=ASSET_KINDS, **dates.fields(),
                  totals=dict(rows_expected=sum(t["rows_expected"] for t in tasks)))
    stream(cur, report, 1000, output.write, 5)


def identifiers(values):
    if not isinstance(values, list) or not values:
        raise ValueError("专辑范围不能为空")
    if any(type(v) not in (str, int) or not re.fullmatch(r"[1-9][0-9]*", str(v)) for v in values):
        raise ValueError("专辑 ID 须为正整数或十进制字符串")
    ids = list(map(int, values))
    if len(set(ids)) != len(ids) or max(ids) > 2**63 - 1:
        raise ValueError("专辑 ID 重复或越界")
    return ids


def load_config(path):
    cfg = json.loads(path.read_text(encoding="utf-8"))
    keys = {"default_kind", "allowed_album_ids", "page_size", "connect_timeout_s",
            "read_timeout_s", "progress_interval_s"}
    if (not isinstance(cfg, dict) or set(cfg) - {"db", "finished_time_range"} != keys
            or cfg["default_kind"] not in (*ASSET_KINDS, "all")):
        raise ValueError("导出配置字段或默认类型无效")
    FinishedRange.from_config(cfg)
    db = cfg.get("db", {})
    if not isinstance(db, dict) or set(db) - {"host", "port", "name", "user", "password"}:
        raise ValueError("导出配置 db 必须是包含数据库连接字段的对象")
    for key in keys - {"default_kind", "allowed_album_ids"}:
        if type(cfg[key]) is not int or cfg[key] <= 0:
            raise ValueError(f"配置 {key} 须为正整数")
    if cfg["allowed_album_ids"] is not None:
        cfg["allowed_album_ids"] = identifiers(cfg["allowed_album_ids"])
    return cfg


def connection_args(cfg):
    db = cfg.get("db", {})
    values = {}
    for key in DB_KEYS:
        field = key.lower()
        env = "XWSEM_DB_" + key
        value = os.getenv(env) or db.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"请设置环境变量 {env} 或配置文件中的 db.{field}")
        values[field] = value if field == "password" else value.strip()
    port = os.getenv("XWSEM_DB_PORT") or db.get("port", 3306)
    if type(port) not in (int, str) or not re.fullmatch(r"[0-9]{1,5}", str(port)) or not 1 <= int(port) <= 65535:
        raise ValueError("数据库端口无效")
    return dict(host=values["host"], port=int(port), user=values["user"],
                password=values["password"], database=values["name"],
                charset="utf8mb4", connect_timeout=cfg["connect_timeout_s"], read_timeout=cfg["read_timeout_s"])


@contextmanager
def snapshot_cursor(cfg):
    params = connection_args(cfg)
    try:
        import pymysql
    except ImportError as exc:
        raise RuntimeError("请安装项目 export 依赖组") from exc
    try:
        with pymysql.connect(**params, cursorclass=pymysql.cursors.DictCursor) as db:
            with db.cursor() as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                cur.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
                try:
                    yield cur
                finally:
                    db.rollback()
    except pymysql.MySQLError as exc:
        code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else "unknown"
        hint = {1045: "登录失败", 1049: "库名无效", 1054: "表字段不匹配", 1064: "SQL 或事务语法不兼容",
                1142: "读取权限不足", 1146: "表不存在", 2003: "连接失败", 2013: "连接中断"}
        raise RuntimeError(f"MySQL {code} · {hint.get(code, '请检查数据库配置和只读事务支持')}") from None


def albums(cur, requested, allowed, *, changes=False):
    scope = requested if requested is not None else allowed
    if requested and allowed is not None and not set(requested) <= set(allowed):
        raise ValueError("指定专辑超出配置的授权范围")
    sql = "SELECT id FROM tblXwAlbum WHERE deleted=0"
    args = {}
    if scope:
        args = {f"a{i}": value for i, value in enumerate(scope)}
        sql += " AND id IN (" + ",".join(f"%({k})s" for k in args) + ")"
    cur.execute(sql + " ORDER BY id", args)
    active = [int(row["id"]) for row in cur.fetchall()]
    if changes:
        return active
    if requested and set(requested) != set(active):
        raise ValueError("指定专辑不存在、已删除或不可见")
    return identifiers(active)


def check_db(cur, kinds):
    cur.execute("SELECT id FROM tblXwAlbum WHERE deleted=0 LIMIT 0")
    for kind in kinds:
        totals, page = statements(kind)
        args = dict(album_id=0, cutoff_s=1, after_id=0, max_id=0, page_size=0, **FinishedRange().sql_params())
        cur.execute(totals + " WHERE 1=0", args)
        cur.fetchall()
        cur.execute(page, args)
        cur.fetchall()
    return dict(mode="check-db", read_only_snapshot=True, album_table=True, checked=list(kinds))


def plan(cur, album_ids, kinds, cutoff, dates=FinishedRange()):
    queries = {kind: statements(kind) for kind in kinds}
    tasks, combined, per_kind = [], Counter(), {k: Counter() for k in kinds}
    for album in album_ids:
        for kind in kinds:
            totals, _ = queries[kind]
            cur.execute(totals, dict(album_id=album, cutoff_s=cutoff, **dates.sql_params()))
            stats = {k: int(v) for k, v in cur.fetchone().items()}
            upper = stats.pop("max_id")
            if kind == "review":
                stats["unknown"] = stats["rows_expected"] - sum(stats[k] for k in REVIEW_RESULT.values())
            else:
                stats["asr_needs_check"] = stats["rows_expected"] - stats["asr_candidates"]
            tasks.append(dict(album_id=str(album), kind=kind, max_id=str(upper), **stats))
            combined.update(stats)
            per_kind[kind].update(stats)
    if "review" not in kinds:
        for stats in [combined, *per_kind.values()]:
            count = stats["rows_expected"]
            stats["duration_hours"] = round(stats["duration_ms"] / 3_600_000, 4)
            stats["size_gib"] = round(stats["file_bytes"] / 2**30, 4)
            stats["asr_candidate_pct"] = round(100 * stats["asr_candidates"] / count, 2) if count else None
    return dict(cutoff_s=cutoff, album_count=len(album_ids), totals=dict(combined),
                by_kind=per_kind, partitions=tasks, **dates.fields())


def normalize(row, kind):
    keys = ["album_id", "asset_id", "row_id"]
    if kind == "review":
        keys += ["push_record_id", "third_material_id", "ad_id", "current_version"]
        row["status"] = REVIEW_RESULT.get(row["result"], "unknown")
        row["version_match"] = "unknown"
    else:
        keys += ["folder_id", "version"]
    for key in keys:
        if row[key] is not None:
            if type(row[key]) not in (int, str):
                raise ValueError(f"{key} 类型存在精度风险")
            row[key] = str(row[key])
    if not row["asset_id"] or (kind != "review" and not row["version"]):
        raise ValueError("素材标识或版本缺失")
    return row


def stream(cur, report, page_size, write_line, interval):
    pages = {kind: statements(kind)[1] for kind in report["by_kind"]}
    bounds = FinishedRange.from_config(report).sql_params()
    total = report["totals"]["rows_expected"]
    start = last = time.monotonic()
    done = 0
    digest = hashlib.sha256()
    channels = {}
    for task in report["partitions"]:
        kind = task["kind"]
        args = dict(album_id=int(task["album_id"]), cutoff_s=report["cutoff_s"],
                    after_id=0, max_id=int(task["max_id"]), page_size=page_size, **bounds)
        count = 0
        while args["after_id"] < args["max_id"]:
            cur.execute(pages[kind], args)
            batch = cur.fetchall()
            if not batch:
                break
            for raw in batch:
                row = normalize(raw, kind)
                current = int(row["row_id"])
                if (row["album_id"] != task["album_id"] or not args["after_id"] < current <= args["max_id"]
                        or row.get("kind", "review") != kind):
                    raise RuntimeError("专辑、类型或分页主键异常")
                args["after_id"] = current
                if kind == "review":
                    channels.setdefault(row["channel"] or "UNKNOWN", Counter())[row["status"]] += 1
                line = json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"
                write_line(line)
                digest.update(line.encode("utf-8"))
            count += len(batch)
            done += len(batch)
            now = time.monotonic()
            if now - last >= interval or done == total:
                speed = done / max(now - start, 1e-6)
                print(f"已导出 {done}/{total} 条 · {speed:.1f} 条/秒 · 预计剩余 {(total-done)/speed:.0f} 秒",
                      file=sys.stderr, flush=True)
                last = now
        if count != task["rows_expected"] or args["after_id"] != args["max_id"]:
            raise RuntimeError(f"专辑 {task['album_id']} {kind} 对账失败，预期 {task['rows_expected']} 实际 {count}")
        task["rows_written"] = count
    report.update(rows_written=done, sha256=digest.hexdigest())
    if "review" in pages:
        report["by_channel"] = channels


def publish(path, write):
    """同目录独占创建，失败保留未完成文件。硬链接提交避免并发覆盖目标。"""
    tmp = path.with_name(path.name + ".incomplete")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tmp.open("x", encoding="utf-8", newline="") as dst:
        write(dst)
        dst.flush()
        os.fsync(dst.fileno())
    os.link(tmp, path)
    tmp.unlink()


def delta_window(args, kind, selection, dates):
    state = json.loads(args.state.read_text(encoding="utf-8")) if args.state else None
    if state is not None:
        if "uda" in state:
            raise ValueError("当前库已使用 UDA，请在 5090 上运行 update")
        if state["kind"] != kind or state["selection"] != selection:
            raise ValueError("同步范围变化，请核对专辑和素材类型")
        dates.require_same(state)
        start = state["last_success_s"]
    else:
        start = args.start_s
    if args.cutoff_s > int(time.time()):
        raise ValueError("同步截止时间不能晚于当前时间")
    if type(start) is not int or not 0 <= start < args.cutoff_s:
        raise ValueError("无效同步区间，截止秒数必须晚于上次成功时间")
    return dict(start_s=start, since_s=max(0, start - args.overlap_s), cutoff_s=args.cutoff_s,
                previous_batch=mysql_checkpoint(state)["batch_id"] if state else None, **dates.fields()), state


def change_row(raw, kind):
    row = normalize(raw, kind)
    video = row["file_type"] == "video" or (not row["file_type"] and
            (kind == "finished" or row["segment_type"] in (0, 1, 4)))
    if row["deleted"] or not video:
        return dict({k: row[k] for k in ("album_id", "kind", "asset_id", "row_id", "version", "change_s")},
                    op="remove")
    row.pop("deleted")
    return dict(row, op="upsert")


def export_changes(cur, args, kinds, ids, size, window, state):
    """同一只读快照内计数和分页，导出过程不推进已提交水位。"""
    active = list(map(str, ids))
    added = set(active) - set(mysql_checkpoint(state)["albums"]) if state else set()
    queries = {k: sql_step(6 if k == "finished" else 7).split("-- PAGE") for k in kinds}
    bounds = FinishedRange.from_config(window).sql_params()
    tasks = []
    for album in active:
        for kind in kinds:
            params = dict(album_id=int(album), cutoff_s=args.cutoff_s, since_s=window["since_s"],
                          full_scan=int(args.reconcile or album in added))
            if kind == "finished":
                params.update(bounds)
            cur.execute("SELECT COUNT(*) AS n FROM (" + queries[kind][0] + ") t", params)
            tasks.append(dict(kind=kind, album_id=album, rows_expected=int(cur.fetchone()["n"]), params=params))
    report = dict(window, albums=active, partitions=tasks, page_size=size,
                  mode="reconcile" if args.reconcile else "incremental",
                  totals={"rows_expected": sum(t["rows_expected"] for t in tasks)})

    def write(dst):
        digest, counts = hashlib.sha256(), Counter()
        for task in tasks:
            kind = task["kind"]
            params = dict(task["params"], page_size=size, after_s=-1, after_id=0)
            written = 0
            while written < task["rows_expected"]:
                cur.execute("".join(queries[kind]), params)
                batch = cur.fetchall()
                if not batch:
                    break
                for raw in batch:
                    row = change_row(raw, kind)
                    pos = (int(row["change_s"]), int(row["row_id"]))
                    if (row["album_id"] != task["album_id"] or row["kind"] != kind
                            or pos <= (params["after_s"], params["after_id"])):
                        raise ValueError("增量分页顺序或范围异常")
                    params["after_s"], params["after_id"] = pos
                    line = json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"
                    dst.write(line)
                    digest.update(line.encode())
                    counts[row["op"]] += 1
                    written += 1
            if written != task["rows_expected"]:
                raise RuntimeError("增量导出对账失败")
            task["rows_written"] = written
        report.update(sha256=digest.hexdigest(), file=args.output.name, rows_written=counts.total(), ops=counts)
    if args.output:
        publish(args.output, write)
    else:
        report["mode"] = "dry-run"
    return report


def arguments(argv, review):
    cli = argparse.ArgumentParser(description="导出历史媒体审核记录" if review else __doc__)
    cli.add_argument("--config", type=Path, default=CONFIG,
                     help="未指定时依次读取 XWSEM_EXPORT_CONFIG、configs/export.json、configs/defaults/export.json")
    scope = cli.add_mutually_exclusive_group()
    scope.add_argument("--albums", nargs="+", type=int, help="有完整权限的专辑 ID，以空格分隔")
    scope.add_argument("--all-albums", action="store_true", help="当前数据源和配置范围内的全部有效专辑")
    modes = cli.add_mutually_exclusive_group()
    modes.add_argument("--check-db", action="store_true", help="检查连接、只读事务与查询字段")
    modes.add_argument("--dry-run", action="store_true", help="只统计规模，不导出明细")
    if not review:
        update = cli.add_mutually_exclusive_group()
        update.add_argument("--incremental", action="store_true", help="导出新增、修改及移除记录")
        update.add_argument("--reconcile", action="store_true", help="全量元数据对账")
        start = cli.add_mutually_exclusive_group()
        start.add_argument("--state", type=Path, help="读取上次同步提交的 state/sync.json")
        start.add_argument("--start-s", type=int, help="手动指定同步起点 Unix 秒")
        cli.add_argument("--overlap-s", type=int, help="使用 --state 默认重叠 300 秒，手动起点默认不重叠")
        cli.add_argument("--kind", choices=(*ASSET_KINDS, "all"), help="默认兼容导出两类视频")
    cli.add_argument("--page-size", type=int, help="每页条数，默认 1000")
    cli.add_argument("--cutoff-s", type=int, default=int(time.time()), help="截止 Unix 秒，不含该秒，默认启动时间")
    cli.add_argument("--output", type=Path, help="新建的 JSONL 清单")
    cli.add_argument("--summary", type=Path, help="自定义统计 JSON 文件名，可用于预估")
    args = cli.parse_args(argv)
    if not review:
        changes = args.incremental or args.reconcile
        if changes and not args.check_db and args.state is None and args.start_s is None:
            cli.error("增量和对账需要 --state 或 --start-s")
        if not changes and any(x is not None for x in (args.state, args.start_s, args.overlap_s)):
            cli.error("同步区间参数需要 --incremental 或 --reconcile")
        if args.overlap_s is None:
            args.overlap_s = 300 if args.state else 0
        if args.overlap_s < 0:
            cli.error("重叠秒数不能为负数")
    if args.check_db:
        if args.output or args.summary or args.albums or args.all_albums:
            cli.error("--check-db 不需要范围或输出路径")
    elif not args.albums and not args.all_albums:
        cli.error("请选择 --albums 或 --all-albums")
    if args.dry_run and args.output:
        cli.error("预估仅支持 --summary，不写入 --output")
    if not args.check_db and not args.dry_run and not args.output:
        cli.error("正式导出必须指定 --output")
    if args.output and not args.summary:
        args.summary = args.output.with_suffix(".summary.json")
    if args.cutoff_s <= 0 or (args.page_size is not None and args.page_size <= 0):
        cli.error("截止时间和每页条数必须为正整数")
    paths = [p for p in (args.output, args.summary) if p]
    reserved = [s for p in paths for s in (p, p.with_name(p.name + ".incomplete"))]
    if len({p.resolve() for p in reserved}) != len(reserved):
        cli.error("清单、统计和临时路径不能重合")
    for path in reserved:
        if os.path.lexists(path):
            cli.error(f"文件已存在，请核查或改用新路径 {path}")
    return args


def run(args, *, review=False):
    cfg = load_config(args.config)
    size = args.page_size or cfg["page_size"]
    selected = "review" if review else args.kind or cfg["default_kind"]
    kinds = ASSET_KINDS if selected == "all" else (selected,)
    dates = FinishedRange.from_config(cfg) if "finished" in kinds else FinishedRange()
    requested = identifiers(args.albums) if args.albums else None
    changes = not review and (args.incremental or args.reconcile)
    scope = requested or cfg["allowed_album_ids"]
    selection = sorted(map(str, scope)) if scope else "all"
    if changes and not args.check_db:
        window, state = delta_window(args, selected, selection, dates)
    with snapshot_cursor(cfg) as cur:
        if args.check_db:
            result = check_db(cur, kinds)
            if changes:
                for k in kinds:
                    cur.execute(sql_step(6 if k == "finished" else 7),
                                dict(album_id=0, cutoff_s=1, since_s=0, full_scan=0,
                                     after_s=-1, after_id=0, page_size=0, **dates.sql_params()))
                    cur.fetchall()
            return result
        ids = albums(cur, requested, cfg["allowed_album_ids"], changes=changes)
        if changes:
            report = export_changes(cur, args, kinds, ids, size, window, state)
            report.update(kind=selected, selection=selection, album_count=len(ids))
            payload = json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            report["summary_sha256"] = hashlib.sha256(payload.encode()).hexdigest()
        else:
            report = plan(cur, ids, kinds, args.cutoff_s, dates)
            report.update(mode="dry-run" if args.dry_run else "export", kind=selected, page_size=size)
            if not review:
                report.update(selection=selection, albums=list(map(str, ids)))
            if args.output:
                if not report["totals"]["rows_expected"] and not review:
                    raise ValueError("没有符合条件的视频，未生成空清单")
                report["file"] = args.output.name
                publish(args.output, lambda dst: stream(cur, report, size, dst.write, cfg["progress_interval_s"]))
    if args.summary:
        payload = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        publish(args.summary, lambda dst: dst.write(payload))
        return dict(summary=str(args.summary), **{k: v for k, v in report.items() if k != "partitions"})
    return report


def main(argv=None, *, review=False):
    os.umask(0o077)
    args = arguments(argv, review)
    try:
        report = run(args, review=review)
    except (OSError, ValueError, RuntimeError) as exc:
        raise SystemExit(f"导出终止 · {exc}") from None
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
