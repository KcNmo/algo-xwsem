"""汇总已有媒体拒审记录的渠道、时间和类别，不读取待评视频或推断风险。"""
import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import sys

BEIJING = timezone(timedelta(hours=8))
CSV_COLUMNS = {"source_type", "source_id", "channel", "video_id", "review_reject_reason", "time", "dt"}


def records(src, seed):
    if seed:
        reader = csv.DictReader(src)
        if not CSV_COLUMNS.issubset(reader.fieldnames or []):
            raise ValueError("拒审样本 CSV 表头不完整")
        for row in reader:
            if None in row or any(row[k] is None for k in CSV_COLUMNS):
                raise ValueError(f"CSV 第 {reader.line_num} 行列数不符")
            yield row
    else:
        for line in src:
            review = json.loads(line)
            if review["result"] == 3:
                yield dict(source_type="MEDIA_REVIEW", source_id=review["row_id"], video_id=review["asset_id"],
                           channel=review["channel"], time=review["reviewed_at"], dt="",
                           review_reject_reason=review["comment"])


def local_date(value, seed):
    if not value:
        return None
    try:
        if seed:
            return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").date().isoformat()
        if int(value) > 0:
            return datetime.fromtimestamp(int(value), BEIJING).date().isoformat()
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return None


def summarize(src, *, seed, classify, name, version):
    @lru_cache(maxsize=8192)
    def codes(reason, channel):
        return classify(reason, channel=channel).category_codes

    seen, videos, partitions = set(), set(), set()
    channels, sources, months = Counter(), Counter(), Counter()
    primary, labels, by_channel = Counter(), Counter(), defaultdict(Counter)
    dates = Counter()
    missing_reason = missing_video = missing_date = multi = 0
    for n, row in enumerate(records(src, seed), 1):
        source = row["source_type"].strip()
        identity = (source, str(row["source_id"] or "").strip())
        if not source or not identity[1] or identity in seen:
            raise ValueError(f"第 {n} 条拒审记录的来源标识为空或重复，请先按单一快照去重")
        seen.add(identity)
        if row["dt"]:
            partitions.add(row["dt"])
            if len(partitions) > 1:
                raise ValueError("拒审样本包含多个日期分区，请逐个快照统计")
        video = str(row["video_id"] or "").strip()
        if video and video != "0":
            videos.add(video)
        else:
            missing_video += 1
        channel = (row["channel"] or "").strip() or "UNKNOWN"
        reason = (row["review_reject_reason"] or "").strip()
        missing_reason += not reason
        tags = codes(reason, channel) if reason else ("UNKNOWN",)
        primary[tags[0]] += 1
        by_channel[channel][tags[0]] += 1
        labels.update(set(tags))
        multi += len(tags) > 1
        channels[channel] += 1
        sources[source] += 1
        date = local_date(row["time"], seed)
        if date:
            dates[date] += 1
            months[date[:7]] += 1
        else:
            missing_date += 1
    return dict(source="reject_seed" if seed else "review_history", partitions=sorted(partitions),
                rows=len(seen), distinct_video_ids=len(videos), missing_video_id=missing_video,
                missing_reason=missing_reason, sources=sources, channels=channels, taxonomy=version,
                primary=primary, primary_by_channel=by_channel, labels=labels, multiple_labels=multi,
                names={k: name(k) for k in sorted(labels)},
                time=dict(field="source_create_time" if seed else "reviewed_at", timezone="UTC+08:00",
                          first=min(dates, default=None), last=max(dates, default=None),
                          missing_or_invalid=missing_date, months=months))


def main():
    os.umask(0o077)
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--repair-root", type=Path, required=True, help="受信任的 algo-xwrepair 源码目录")
    cli.add_argument("--input", type=Path, required=True, help="单分区 reject_seed.csv 或 review_history.jsonl")
    cli.add_argument("--output", type=Path, required=True, help="新建的聚合统计 JSON")
    args = cli.parse_args()
    if args.input.suffix.lower() not in (".csv", ".jsonl") or args.output.exists():
        cli.error("输入扩展名需为 .csv 或 .jsonl，输出须为新文件")
    root = args.repair_root.resolve()
    if not (root / "agent/src/retrieval/reason_classification.py").is_file():
        cli.error("找不到 algo-xwrepair 的拒因分类器")
    # 仅在这个独立离线命令进程中复用已有的版本化分类器。应用和导出命令无跨库依赖。
    sys.path.insert(0, str(root))
    from agent.src.retrieval.reason_classification import TAXONOMY_VERSION, category_name, classify_reason
    csv.field_size_limit(16 * 1024 * 1024)
    with args.input.open(encoding="utf-8-sig", newline="") as src:
        result = summarize(src, seed=args.input.suffix.lower() == ".csv", classify=classify_reason,
                           name=category_name, version=TAXONOMY_VERSION)
    with args.input.open("rb") as src:
        result["input_sha256"] = hashlib.file_digest(src, "sha256").hexdigest()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as dst:
        json.dump(result, dst, ensure_ascii=False, sort_keys=True, indent=2)
        dst.write("\n")
    print(f'已统计 {result["rows"]} 条历史拒审记录，结果写入 {args.output}')


if __name__ == "__main__":
    main()
