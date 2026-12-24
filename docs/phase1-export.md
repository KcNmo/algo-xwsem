# 一期数据准备与全量导出

> 5090 项目工作目录为 `/data/rd/dingqingguo01/algo-xwsem`，运行数据默认写入 `/data/xwsem`。生产批次请使用[统一入口](phase1-tencent-cloud-5090.md)及[正式库目录](library.md)。下文 `data/` 和 `work/` 是手动指定的独立作业示例，不能直接作为一键流程的分区批次。

## 成片创建日期

默认处理**北京时间 2026-12-09 至 2026-12-23** 创建的成片，含首尾两天。这是截至 2026-12-23 的 15 个完整自然日，日期固定，后续运行不滚动。[手动 UDA SQL](xwsem-finished-snapshot-range.spark.sql) 使用同一范围，每日 UDA 全量任务不受影响。导出机和 5090 使用相同的日期设置。按优先级读取 `XWSEM_EXPORT_CONFIG` 指向的文件、`configs/export.json` 或[无凭据默认配置](../configs/export.defaults.json)。已有本机配置时，在顶层加入以下字段，保留其他设置。

```json
{
  "finished_time_range": {
    "start_date": "2026-12-09",
    "end_date": "2026-12-23"
  }
}
```

- 按成片 `create_time`（Unix 秒）判断。起止日都包含，同一天表示完整一天。例如结束日填 `2026-12-23`，会取到 12 月 24 日零点之前。任一端为 `null` 表示该侧不限。两端均为 `null` 或旧配置完全缺少此字段时保持全历史。起止日颠倒或日期无效会报错。
- MySQL 的全量统计、分页、每日变更、新专辑补录和全量对账共用范围。还需满足 `create_time < cutoff_s`。创建日期不限制后续更新或删除的发生日期。视频物料和独立媒体审核导出沿用原规则。
- [CSV 首次建库与追加导入](phase1-csv-import.md)按清单和专辑授权处理，可包含范围外的成片。导入时保留首次日期配置，后续首次接入 UDA 或 MySQL 时按该配置扫描。
- 5090 的 `inspect`、`plan`、`run` 按配置跳过范围外成片，不下载其原片。启用范围时，成片必须有整数 `create_time`。用 `inspect` 核对 `total` 和 `skipped_by_date`（未显示表示跳过 0 条）。输入全部在范围外时停止，不提交空快照。
- 正式库保存首次建库配置和实际覆盖区间。建库后用 [backfill](phase1-daily-sync.md#历史回补) 扩展覆盖，保留原 `finished_time_range`、数据目录和 COS 前缀。原全历史库继续使用时两端设为 `null`。配置与已冻结批次或初始范围不符会停止处理。

## UDA 每日成片清单

若只需导出某段创建日期，另建[手动任务](xwsem-finished-snapshot-range.spark.sql)，按 [CSV 导入说明](phase1-csv-import.md)写入同一正式库。每日任务仍导出完整快照。

在 UDA 配置一个 Spark SQL 日任务，使用[成片全量导出 SQL](xwsem-finished-snapshot-df.spark.sql)。`{@date}` 取北京时间业务日 `yyyyMMdd`，等 `tblXwFinishedVideo` 和 `tblXwAlbum` 的同日 ODS 全量分区均就绪后执行。任务覆盖当天的 `cosn://zyb-toufang-1253445850/xwsem/exports/dt={@date}/`。首次和后续导出共用这个路径，保留历史日期，每天只安排一个写入任务。

SQL 只按 `{@date}` 选择快照分区，不限制成片创建日期。每天输出全部有效成片的元数据，包括一键衍生产物。若源分区异常或没有有效视频，任务报错。每行附带业务日 `snapshot_dt` 和全量条数 `snapshot_rows`。在 5090 筛选前校验这两个字段，避免缺片或使用旧版限时清单。旧任务升级时先发布新版 SQL，使用新业务日的完整分区。

**上线前核对授权。** SQL 无法读取 5090 的 `allowed_album_ids`。如有专辑等范围限制，先在上游限定授权数据。清单含业务 ID、原片 Key 和 ASR 原文，须确认 `xwsem/exports/` 禁止匿名读取。为 UDA 授予该前缀的覆盖写入权限，5090 只需列出该前缀并读取对象。特征库仍写入独立的 DMP 桶。

5090 的 `update` 和 `backfill` 自动下载缺失的分区，也可在项目根目录使用[下载命令](../tools/download_uda.py)提前准备。清单始终使用签名 SDK，优先复用[存储配置](phase1-tencent-cloud-5090.md#第一次上机配置存储)的原片桶。确认桶为 `zyb-toufang-1253445850`、地域为 `ap-beijing`。新机器也可以只注入 `XWSEM_COS_SECRET_ID` 和 `XWSEM_COS_SECRET_KEY`，临时凭证还需 `XWSEM_COS_TOKEN`。以下以业务日 `20261223` 为例。

```bash
bash tools/run_phase1.sh setup-storage  # 已安装 COS 依赖时跳过
dt=20261223
.venv/bin/python -m tools.download_uda --dt "$dt"
.venv/bin/xwsem inspect "${XWSEM_DATA_ROOT:-/data/xwsem}/exports/dt=$dt/finished.jsonl"
```

下载命令要求存在 `_SUCCESS`，按文件名顺序解压合并 `part-*.json.gz` 并逐行校验。若结果为空、分片损坏或下载期间分区变化，命令会失败。已有文件受保护，同日重新下载可用 `--output` 指定新文件。原视频仍按 `file_pid` 按需读取。

单独下载只保存原始 JSONL，不推进同步进度。`update --dt 20261223` 会核对分区、原始摘要、主键和专辑，先在本机生成临时 SQLite 索引，再按处理范围冻结清单与摘要。为解压后的全量元数据及临时索引预留空间。首次使用配置范围，后续使用所有已提交区间。`--preexported` 仅用于旧版带摘要交接。

## 数据库直接导出

首次全量请保存 JSONL 和对应的 `.summary.json`。后续可按[每日增量更新手册](phase1-daily-sync.md)使用 `--incremental --state` 或 `--reconcile --state`。增量模式包含移除操作，允许空清单，由 `xwsem sync` 接收。以下全量命令和历史审核导出用法保持不变。

在具备访问权限的内网机器上，从项目源码根目录执行。只需 Python 3.12 和导出依赖，不需要 GPU、COS 或模型。工具从本地 [SQL 文件](history-manifest.sql)读取模板，单独复制脚本或安装 wheel 无法提供全部文件。

| 工具 | 输入 | 输出 |
|---|---|---|
| [export_snapshot.py](../tools/export_snapshot.py) | 专辑、视频范围、可选截止秒数 | 视频清单和统计摘要，可供 [GPU 回填](phase1-backfill.md) |
| [export_review.py](../tools/export_review.py) | 同一授权范围内的成片及历史媒体审核表 | 媒体审核明细和结果分布，独立存放 |
| [reject_coverage.py](../tools/reject_coverage.py) | 已有拒审 CSV 或审核 JSONL、可信的 algo-xwrepair 源码目录 | 仅输出历史记录的聚合统计 |

## 1. 准备连接和授权范围

```bash
uv venv --python 3.12
source .venv/bin/activate
uv pip install -e '.[export]'
umask 077
mkdir -p data
```

[默认配置](../configs/export.defaults.json)不含数据库连接信息。两个导出脚本共用同一套设置。在导出机上通过环境变量或本地配置提供主机、库名和只读账号，再通过凭据管理工具注入 `XWSEM_DB_PASSWORD`，也可在 Bash 或 Zsh 下执行以下命令后输入密码。

```bash
read -rs XWSEM_DB_PASSWORD
export XWSEM_DB_PASSWORD
python tools/export_snapshot.py --check-db --kind finished
```

每个字段优先使用非空环境变量。环境变量未设置或为空字符串时，读取当前配置文件的对应字段。端口两处均未设置时默认 3306。密码两处均未提供时，程序会在连接前提示缺少密码。

| JSON 字段 | 优先使用的环境变量 |
|---|---|
| `db.host` | `XWSEM_DB_HOST` |
| `db.port` | `XWSEM_DB_PORT` |
| `db.name` | `XWSEM_DB_NAME` |
| `db.user` | `XWSEM_DB_USER` |
| `db.password` | `XWSEM_DB_PASSWORD` |

**用文件提供密码**时，先创建 Git 忽略的本机副本，再添加顶层 `db` 对象，填写上表字段。GPU 机仅需范围配置。

```bash
cp -n configs/export.defaults.json configs/export.json
chmod 600 configs/export.json
# 填好本地副本中的 db.password 后执行
python tools/export_snapshot.py --check-db --kind finished
python tools/export_review.py --check-db
```

`--config` 指向完整替代文件，每次调用均需指定。旧配置不含 `db` 时仍可完全通过环境变量连接。导出摘要不含连接参数，发布包也不包含 `configs/export.json`。

**范围由数据库可见性和专辑授权共同决定。** 程序无法从数据库登录名推断 xwmis 用户、文件夹或团队权限。只在获准读取全部目标专辑或使用受限视图时使用 `--all-albums`。账号看得到其他专辑时，使用 `--albums 12 13` 指定已获完整授权的专辑，或复制 [export.defaults.json](../configs/export.defaults.json) 到 `data/export.local.json`，将 `allowed_album_ids` 改为 `["12","13"]`，每次传入 `--config data/export.local.json`。12 和 13 仅为示例。文件夹级权限须先在数据源限制。

- `allowed_album_ids` 默认 null，表示没有额外的本地限制。指定列表后，自动模式只读取列表中的有效专辑，显式越界请求会报错。空列表和重复 ID 被拒绝。
- 视频及审核命令都读取 `tblXwAlbum.id` 和 `deleted`，只选未删除的专辑。显式请求含无效专辑时终止，避免静默缺行。
- `--check-db` 在只读一致性事务内对所需表执行零行查询，检查字段和读取权限。无法验证用户的业务授权或代理是否提供跨分片全局一致性。若代理不支持一致性快照，改用受控的静态副本，工具不自动降级到普通分页。
- 只导出成片时需要 `tblXwFinishedVideo`。只导出物料时需要 `tblXwSegment`。审核命令还需成片表和 `tblXwVideoAdReviewRecord`，不读内部审核结果表。

## 2. 估算并导出全量素材

推荐先跑全部授权成片。保留同一个时间上界方便对账。每次调用有各自的数据库快照，即使上界相同，调用之间的修改或删除仍可能影响数量。

```bash
cutoff=$(date +%s)
python tools/export_snapshot.py --check-db --kind finished
python tools/export_snapshot.py --all-albums --kind finished --cutoff-s "$cutoff" \
  --dry-run --summary data/estimate.json
python tools/export_snapshot.py --all-albums --kind finished --cutoff-s "$cutoff" \
  --output data/history.jsonl
xwsem inspect data/history.jsonl
```

如果计划一次回填成片和视频物料，改用以下命令。只需要物料时用 `--kind segment`。

```bash
python tools/export_snapshot.py --check-db --kind all
python tools/export_snapshot.py --all-albums --kind all --dry-run
python tools/export_snapshot.py --all-albums --kind all \
  --output data/history_full.jsonl --summary data/export_summary.json
```

| 参数 | 行为 |
|---|---|
| `--albums` 或 `--all-albums` | 二选一。检查连接时省略两项 |
| `--kind` | 仅视频命令支持。默认 all，兼容之前的双表导出。第一次只做成片请显式写 finished |
| `--cutoff-s` | Unix 秒，默认命令启动时刻。视频只取 `create_time < cutoff_s` 的当前行 |
| `--page-size` | 正整数，默认 1000。ASR 字段很大时可降低 |
| `--dry-run` | 只做聚合，不传回明细。默认打印 JSON，可用 `--summary` 落盘 |
| `--output` | 正式导出的新 JSONL 文件，父目录自动创建 |
| `--summary` | 正式导出默认与清单同目录，例如 `history.summary.json`。可指定新路径 |

仅导出当前有效视频。保留旧数据的空媒体类型，物料还要满足相应视频类型码。已删除、图片和明确的音频行被排除。旧文件归档线索在 Q4，须另行核验。重复度只用成片，视频物料不计入相似历史成片数。

**预估怎么看**　`totals` 给出整体数量、时长和文件大小，`by_kind` 按类型拆分，`partitions` 记录各专辑的行数和主键上界。正式摘要另含写入数、文件名及 SHA-256。

- `duration_hours`、`size_gib` 是非负时长和大小的合计换算，原值为 `duration_ms`、`file_bytes`。按业务行累计，别名可能重复计费量，文件大小和时长缺失也可能导致低估。
- `asr_candidates` 仅统计状态为 1 且转写字段初看非空的行。`asr_candidate_pct` 为该数除以总行数，空范围取 null。其余进入 `asr_needs_check`。这些数量不等于 GPU 必须重新转写的数量。后续还会验证句子格式、音频身份和实际时长。
- `missing_key`、`missing_md5`、`missing_size`、`missing_duration` 分别提示路径、校验值、大小和时长问题。缺路径的记录仍保留供排查，回填前应核实。

默认每 5 秒在标准错误输出已导出行数、速度和预计剩余时间。长事务优先使用只读副本。导出过程中逐专辑核对实际行数和最后一行主键，标识按字符串保留。文件在同一目录使用独占的 `.incomplete` 临时路径，完成后通过硬链接提交，请选择支持硬链接的本地磁盘。失败时核查未完成文件，换一个新名称重新执行。只交接已生成正式摘要且文件摘要一致的批次。

```bash
python - <<'PY'
from pathlib import Path
import hashlib, json
manifest = Path("data/history.summary.json")
report = json.loads(manifest.read_text())
with (manifest.parent / report["file"]).open("rb") as stream:
    actual = hashlib.file_digest(stream, "sha256").hexdigest()
if actual != report["sha256"] or report["rows_written"] != report["totals"]["rows_expected"]:
    raise SystemExit("请重新核对文件与行数")
print("清单校验通过", report["rows_written"])
PY
```

## 3. 独立导出历史媒体审核结果

```bash
python tools/export_review.py --check-db
python tools/export_review.py --all-albums --dry-run
python tools/export_review.py --all-albums --output data/review_history.jsonl
```

可传与成片任务相同的 `--cutoff-s`、`--config` 或 `--albums`。Q5 按 `video_id` 关联仍可见的成片。排除已删除审核行及创建、更新、审核时间达到截止点的记录。审核时间为空或零时保留并统计。来源表会更新已有结果，较早的截止时间无法恢复被覆盖的结果。每个审核表主键一行，同一视频在不同广告、账户或渠道的记录可能多次出现。汇总中的 `by_channel` 仅在正式导出后生成。

| 字段 | 解释 |
|---|---|
| `row_id`、`asset_id`、`album_id` | 审核行、成片视频和当前专辑标识 |
| `push_record_id`、`third_material_id`、`ad_id`、`channel` | 推送记录、媒体素材和广告标识、渠道 |
| `result`、`status` | 1 待审、2 通过、3 拒审，其他归为 unknown |
| `comment`、`reviewed_at` | 媒体审核表保存的反馈和审核秒数 |
| `current_version`、`version_match` | 前者来自当前成片，后者固定 unknown。不能把媒体审核结果直接绑定到当前文件 |

不复制账户、完整扩展字段或广告名称。审核反馈可能含业务信息，按原数据权限单独保管。仅把视频清单交给回填程序，审核文件不要作为 `xwsem run` 输入。

## 4. 统计历史拒审样本覆盖

该命令仅分类已有拒审通知。它读取指定的可信 algo-xwrepair 目录中的本地分类器和词表，不需要数据库、Redis、COS、模型或 GPU。使用 Python 3.12，在两个源码目录相邻时执行。

```bash
python tools/reject_coverage.py --repair-root ../algo-xwrepair \
  --input ../algo-xwrepair/ref/reject_seed.csv --output data/seed_coverage.json
python tools/reject_coverage.py --repair-root ../algo-xwrepair \
  --input data/review_history.jsonl --output data/review_coverage.json
```

- CSV 按单分区的 `(source_type, source_id)` 确认唯一性。时间是修复流程或产物记录创建时间。JSONL 仅统计 `result=3`，按审核行 ID 确认唯一性，时间来自 `reviewed_at`。两份数据存在重叠可能，不合并计数。
- `primary` 采用分类器排序首项，每条只计一次。`labels` 包含多标签，各项不能相加。`UNKNOWN` 表示分类器未匹配。统计保留渠道、来源、月份、缺失数、分类版本及输入文件摘要，省略视频 ID、账号和原始文案。
- 日期按北京时间处理，缺失或解析失败单列。来源记录数量与视频 ID 去重数量分别展示。仅有拒审样本不能估算总体拒审率，输出不包含对新素材的预判。
