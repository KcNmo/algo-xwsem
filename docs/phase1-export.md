# 一期数据准备与全量导出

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

[configs/export.example.json](../configs/export.example.json) 的 `db` 已预填主机、端口、库名和只读账号。两个导出脚本共用这套设置。使用默认连接时只需通过凭据管理工具注入 `XWSEM_DB_PASSWORD`，也可在 Bash 或 Zsh 下执行以下命令后输入密码。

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

**用文件提供密码**时，先创建 Git 忽略的本机副本，再填写 `db.password`。两个导出脚本默认优先读取 `configs/export.json`，文件不存在时读取示例配置。

```bash
cp -n configs/export.example.json configs/export.json
chmod 600 configs/export.json
# 填好本地副本中的 db.password 后执行
python tools/export_snapshot.py --check-db --kind finished
python tools/export_review.py --check-db
```

`--config` 指向完整替代文件，每次调用均需指定。旧配置不含 `db` 时仍可完全通过环境变量连接。导出摘要不含连接参数，发布包也不包含 `configs/export.json`。

**范围由数据库可见性和专辑授权共同决定。** 程序无法从数据库登录名推断 xwmis 用户、文件夹或团队权限。只在获准读取全部目标专辑或使用受限视图时使用 `--all-albums`。账号看得到其他专辑时，使用 `--albums 12 13` 指定已获完整授权的专辑，或复制 [export.example.json](../configs/export.example.json) 到 `data/export.local.json`，将 `allowed_album_ids` 改为 `["12","13"]`，每次传入 `--config data/export.local.json`。12 和 13 仅为示例。文件夹级权限须先在数据源限制。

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
