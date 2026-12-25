# 腾讯云 8 × RTX 5090 执行手册

5090 从非 DMP 桶读取 UDA 清单和原片，完成内容理解与向量化。日常更新、历史回补和 CSV 导入共用 `/data/xwsem/library/`、`/data/xwsem/cache/` 和 DMP 发布入口 `xwsem/library/latest.json`。同一数据目录一次运行一个写入任务，同一发布前缀只配置一台写入机。

## 先确认当前状态

已有项目时进入工作目录，确认使用的是原来的数据根目录。新机器先看[首次上机](#首次上机)。

```bash
cd /data/rd/dingqingguo01/algo-xwsem
export XWSEM_DATA_ROOT="${XWSEM_DATA_ROOT:-/data/xwsem}"
umask 077
bash tools/run_phase1.sh status
```

`status` 只读，可在另一终端运行。先看数据目录、`library/latest.json`、`state/sync.json` 和“待续跑”，再选择操作。它只检查本机。换机时还要核对 DMP 的 `xwsem/library/latest.json`，避免在空目录里重复建库。

## 按数据来源选择脚本

[三个脚本](../tools/5090/README.md)均可直接执行，支持 `--help` 和 `status`。以下命令从项目根目录运行。选定本次数据来源后只执行对应的一项。

| 来源 | 常用命令 | 使用条件 |
|---|---|---|
| UDA 每日全量分区 | `./tools/5090/uda.sh` | [首次建库](#首次建库)或[每日更新](#每日更新)，默认取北京时间昨天的完整分区 |
| UDA 历史成片 | `./tools/5090/uda.sh backfill --days 15 --dry-run` | 已建库，预估[向前回补](#历史回补) 15 天的数量 |
| MySQL | `./tools/5090/mysql.sh` | 5090 可直连数据库，且库尚未切换到 UDA。仅内网可访问时按[分机交接](#旧版-mysql-交接)操作 |
| 本地或非 DMP 源桶 CSV | `./tools/5090/csv.sh --input /data/xwsem/imports/finished.csv --dry-run` | 可独立首次建库或追加导入。手动 SQL 的输出用 [`--cos-prefix`](#导入指定成片) |

首次运行先[配置存储](#第一次上机配置存储)。如果首次作业中断、有待续跑批次、旧库范围不同或只有远端库，先看[续跑与故障处理](#续跑与故障处理)。

UDA 和 MySQL 入口默认执行 `update`，会提交并发布。回补和 CSV 导入可先用 `--dry-run` 预估。三个入口都调用 [run_phase1.sh](../tools/run_phase1.sh)，沿用原配置、特征库、缓存和任务锁。环境准备和存储验收使用通用入口。已有向量可直接使用 [evaluate.sh](../tools/5090/evaluate.sh) 评测。

> **UDA 和 MySQL 初始扫描、手动 SQL 默认筛选北京时间 2026-12-09 至 2026-12-23 创建的成片，首尾两天都包含。** 这 15 天的日期固定。每日 UDA 仍导出全部有效成片。要增加一段日期，用 `backfill`。CSV 按清单选取授权成片，允许导入范围外的单条记录。

## 两个 UDA 任务与日期

| 任务 | 元数据输出位置，均相对于源桶 | 5090 读取方式 |
|---|---|---|
| [每日全量 SQL](xwsem-finished-snapshot-df.spark.sql) | `xwsem/exports/dt={@date}/part-*.json.gz` | `update`、`daily`、`backfill` 自动读取 |
| [手动日期范围 SQL](xwsem-finished-snapshot-range.spark.sql) | `xwsem/manual/起始日_结束日/dt={@date}/part-*.csv` | `import --cos-prefix` 读取整个业务日目录 |

两项任务都保留一键衍生成片。专辑和成片两张 ODS 表的同日全量分区就绪后再执行。源清单含业务 ID、原片 Key 和 ASR 原文，须在上游落实授权，禁止匿名读取清单。手动 CSV 只能作为部分清单导入，不能替换每日分区。

- **快照业务日**由 UDA 的 `{@date}` 和 5090 的 `--dt YYYYMMDD` 指定。默认读取北京时间昨天的完整分区。只接受已经结束的业务日。回补过去的成片也应读取最新可用的完整分区。
- **成片创建日期**按 `create_time` 筛选。当前范围从 `2026-12-09 00:00:00` 起，到 `2026-12-24 00:00:00` 前。完整处理该范围需要 `20261223` 或更新的完整分区。范围内成片在截止日后发生的换片、转写变化和删除仍会同步。
- **实际覆盖范围**以 `status` 为准。`finished_time_range` 记录首次配置，`finished_coverage` 记录已覆盖的日期区间。手动导入的范围外成片按单条维护。

5090 依次查找 `XWSEM_EXPORT_CONFIG` 指定的文件、`configs/export.json`、[仓库默认配置](../configs/defaults/export.json)。首次建库前核对以下字段，保留配置里的其他字段。`allowed_album_ids` 填授权专辑 ID 列表，`null` 表示接受上游清单中的全部专辑。5090 筛选前会把完整分区下载到本机。

```json
{
  "finished_time_range": {
    "start_date": "2026-12-09",
    "end_date": "2026-12-23"
  }
}
```

**已有库先比对首次范围和专辑授权。** 更新仓库不会覆盖服务器的私有配置。若已按 30 天或其他范围建库（包括 `end_date` 为 `null` 的情况），继续维护该库时保留首次建库的 `finished_time_range`。直接改成上述 15 天会因范围不匹配而停止同步。仅需本次导出这 15 天的成片时，使用手动 SQL 即可。

安装项目环境后，可用下列命令查看实际生效的文件和筛选条件，再与 `status` 中的首次范围及 `selection` 核对。命令不输出数据库或存储凭证。

```bash
.venv/bin/python - <<'PY'
from tools.export_snapshot import CONFIG, load_config
from xwsem.finished_range import FinishedRange

cfg = load_config(CONFIG)
print("配置文件", CONFIG)
print("首次范围", FinishedRange.from_config(cfg))
print("授权专辑", cfg["allowed_album_ids"] or "上游清单全部专辑")
PY
```

## 首次上机

仅在项目目录尚不存在时克隆仓库，需要已配置 GitHub SSH 访问权限。

```bash
cd /data/rd/dingqingguo01
git clone git@github.com:KcNmo/algo-xwsem.git
cd /data/rd/dingqingguo01/algo-xwsem
export XWSEM_DATA_ROOT=/data/xwsem
umask 077
mkdir -p "$XWSEM_DATA_ROOT"
bash tools/run_phase1.sh status
nvidia-smi --query-gpu=index,name,memory.free,driver_version --format=csv
df -h "$XWSEM_DATA_ROOT"
df -i "$XWSEM_DATA_ROOT"
```

确认运行账号可写数据目录，GPU 0～7 可见，磁盘能容纳权重、解压后的全量清单、SQLite 临时索引、视频临时文件、推理缓存、工作快照和正式分片。长任务可先用 `tmux new -s xwsem` 建立会话，按 `Ctrl+B` 再按 `D` 离开，用 `tmux attach -t xwsem` 返回。新终端重新确认项目目录、数据根目录、配置路径和凭证。

## 第一次上机配置存储

程序依次查找 `XWSEM_STORAGE_CONFIG` 指定的文件、`configs/storage.json`、[默认存储配置](../configs/defaults/storage.json)。已有私有配置时直接核对桶和前缀。首次需要自定义时，可将以下默认值保存为 `configs/storage.json`，权限设为 `600`。凭证仅写入本机私有配置或通过环境变量注入。

```json
{
  "cos": {
    "bucket": "zyb-toufang-1253445850",
    "region": "ap-beijing",
    "downloadMode": "sdk"
  },
  "output": {
    "bucket": "zyb-toufang-dmp-1253445850",
    "region": "ap-beijing",
    "prefix": "xwsem",
    "readback": "cos+zos"
  },
  "zos": {
    "buckets": [{"bucket": "zyb-toufang-dmp"}],
    "socket": "/usr/local/var/run/zos.sock"
  }
}
```

| 访问目标 | 权限 | 凭证环境变量 |
|---|---|---|
| 非 DMP 源桶 | 每日清单和 CSV 目录需列举和读取，单个 CSV 需 HEAD、GET，原片按需读取 | `XWSEM_COS_SECRET_ID`、`XWSEM_COS_SECRET_KEY`、`XWSEM_COS_TOKEN` |
| DMP 私有桶 | 读取发布前序和已有对象，上传私有对象、回读校验并更新指针 | `XWSEM_OUTPUT_SECRET_ID`、`XWSEM_OUTPUT_SECRET_KEY`、`XWSEM_OUTPUT_TOKEN` |

凭证由运行环境或凭证管理工具注入。长期凭证提供 ID 和密钥，临时凭证再加令牌。也可在私有配置的 `cos` 和 `output` 下分别配置 `secretId`、`secretKey`、`token`。环境变量按整组优先，缺项不会从文件补齐。未配置 DMP 凭证时会尝试源桶账号，该账号需另有 DMP 授权。**清单始终用签名 SDK 读取**，包括预估、使用本地原片或公开原片时。提前注入凭证，定时任务不能依赖终端提示。

### 验收 DMP 写入和回读

```bash
# 已执行 setup 时可跳过 setup-storage
bash tools/run_phase1.sh setup-storage
bash tools/run_phase1.sh storage-check
```

`setup-storage` 只准备存储验收环境。`storage-check` 会在 DMP 的 `xwsem/_checks/<随机ID>/` 写入合成的 `facts.jsonl` 和 `video.npy`，分别经 COS 和 ZOS 下载后核对字节数及 SHA-256。测试对象会保留。检查终端“验收通过”和 `tmp/storage-check/<随机ID>/result.json`，确认 `ok=true`、`readback="cos+zos"` 且两个对象的两种回读均为 `verified`。

若当前机器没有 ZOS 边车，可用 `bash tools/run_phase1.sh storage-check --cos-only` 单独验收 COS。这个选项只对本次命令生效。后续发布若也只用 COS，须在对应命令上加 `--cos-only` 或显式配置 `XWSEM_READBACK=cos`。此结果不能证明 ZOS 可用。

## 首次建库

配置好存储，确认本机和远端没有存量库后，任选一种来源首次建库。

- **CSV** 可直接按[导入指定成片](#导入指定成片)执行。无需先拉取 UDA 全量分区或连接数据库。
- **MySQL** 同机直连用 `./tools/5090/mysql.sh`，分机部署见[内网交接](#旧版-mysql-交接)。
- **UDA** 等每日全量分区就绪后，选择下方一次完成或分阶段验收。

### 一次完成

```bash
./tools/5090/uda.sh update
bash tools/run_phase1.sh status
.venv/bin/xwsem verify-library --library "$XWSEM_DATA_ROOT/library"
```

首次 `update` 自动准备环境、下载并检查模型、获取清单、试跑、全量推理、建库并发布。默认不生成报告。可用 `--dt 20261223` 明确指定首次分区。缺少系统依赖时可加 `--install-system`，在支持 apt 的主机上安装 FFmpeg、tmux 和 python3-venv。已准备好完整权重时加 `--offline-models`。

### 先验收原片和试跑，再发布

```bash
# 从 setup 运行至 check，下载完整分区并核对预计处理条数
./tools/5090/uda.sh all --to check

# 从首次冻结清单读取一条原片，检查下载和文件校验结果
bash tools/run_phase1.sh source-check

# 最多取前 16 条试跑
bash tools/run_phase1.sh smoke
```

核对 `check` 打印的创建日期和预计条数。`source-check` 应输出 `ok=true`，可加 `--query-id` 指定首次清单中的成片。

### 检查内容理解 V2

三种数据源共用 [V2 提示词和字段定义](understanding-v2.md)。模型一次生成七组 26 个字段，包括摘要、关键词、产品形态及五个教育字段。新增字段随 `facts.jsonl` 发布，沿用 10 通道、1536 维 FP16 向量。默认抽帧数、输入 16384 Token 和输出 1536 Token 的上限保持不变。输出校验失败时最多纠错一次。

**升级前检查**　尚未建库时直接运行新版。已有 V1 库时保留其数据和状态，旧库可在同版本内评测。V2 的提示词、结构与缓存身份均已变化，若要切换须统一重新生成目标范围的特征并验收，不能混入旧库，也不能用整理分片代替重算。旧版未完成作业不要沿用到新版。检查已有库时，读取 `library/catalog/<index_id>/manifest.json` 的 `schema_version`，或核对发布记录中引用的 `schemas/facts_v2.json`。

首次试跑后可执行以下只读检查，汇总物理特征行、可用时间轴、纠错次数和生成长度，不打印原始口播。该命令适用于上面的 `smoke` 快照。

```bash
.venv/bin/python - <<'PY'
import json, os
from pathlib import Path
from xwsem.understanding.validator import validate

root = Path(os.environ.get("XWSEM_DATA_ROOT", "/data/xwsem")) / "tmp/smoke/snapshot"
manifest = json.loads((root / "manifest.json").read_text())
assert manifest["schema_version"] == 2 and sum(manifest["dims"].values()) == 1536
rows = [json.loads(line) for p in root.glob("part-*/facts.jsonl") for line in p.read_text().splitlines()]
assert rows
for row in rows:
    validate(row["fields"])
print("特征行", len(rows), "有分句时间", sum(bool(r["asr_segments"]) for r in rows))
print("发生过纠错的行数", sum(len(r["vl_output_tokens"]) > 1 for r in rows))
print("每行平均生成 Token（含纠错）", round(sum(sum(r["vl_output_tokens"]) for r in rows) / len(rows)))
PY
```

在授权环境抽查 `fields.general`、`fields.education`、`script`、`asr_origin` 与 `asr_segments`。确认模型能区分购买者和使用者、教学知识点和教学方法、直播间引流和课程形态。无时间戳时使用全文，无口播时仅依靠画面。超过上下文预算会先去掉时间标记，全文仍超限时检查 `failures.jsonl` 中的 `context_limit`。通过后继续全量建库。

```bash
./tools/5090/uda.sh resume --from full --to init --publish
bash tools/run_phase1.sh status
.venv/bin/xwsem verify-library --library "$XWSEM_DATA_ROOT/library"
```

- 首次流程顺序为 `setup → models → export → check → smoke → full → init`。需要附加单条抽查时显式加 `--to report --query-id 成片ID`。`all` 和 `resume` 仅在显式加 `--publish` 时发布正式库。已有环境和权重、仅需准备 UDA 首次清单时用 `all --from export --to check`。**单独运行 `export` 走旧版 MySQL 导出流程。**
- 原片默认通过 SDK 按 `file_pid` 读取。使用本地镜像时，给读取原片的命令加 `--local-media /mnt/video-root`，镜像内保留 COS Key 路径。若源桶对应的 `zos.buckets` 行已设置 `isPublic=true`，可用 `source-check --public-media` 单独验证公开读取，后续命令需继续指定相同方式。公开读取只接受配置桶的 Key 或允许列表中的无签名地址，失败不会自动切换身份。
- 已有可用 ASR 时复用清单中的转写，缺少可用转写时从有声视频提取音频并本地转写。原片和转写正文均不应贴入公共日志。

## 每日更新

将 [UDA 每日全量任务](xwsem-finished-snapshot-df.spark.sql) 的成功标记 `_SUCCESS` 作为调度前提。5090 读取 `part-*.json.gz`，检查分片稳定性、`snapshot_dt`、`snapshot_rows` 和成片标识，复用本机已有的 `exports/dt=YYYYMMDD/finished.jsonl`。首次之后，按有效索引检查新增、换片、转写变化、删除和撤权。

```bash
./tools/5090/uda.sh update
bash tools/run_phase1.sh status
```

| 需要 | 命令 |
|---|---|
| 指定已完成的全量分区，日期替换为实际业务日 | `./tools/5090/uda.sh update --dt 20261223` |
| 完整对账，仍复用可用特征 | `./tools/5090/uda.sh update --reconcile` |
| 只更新并发布库，跳过本批评测 | `./tools/5090/uda.sh update --no-report` |
| 本机提交，稍后补发 | `./tools/5090/uda.sh update --local-only` |
| 补发本地已提交的版本 | `bash tools/run_phase1.sh publish` |

已建库后，`update` 与 `daily` 默认评测本批新增及特征变化的成片并发布日报。同一业务日的普通更新在成功后再次执行会复用已提交结果。`--reconcile` 扩大核对范围到全部已覆盖记录，不会改变日期配置。脚本不会自动安装定时任务，见[调度示例](phase1-daily-sync.md#调度示例)。

## 历史回补

使用最新完整分区按成片创建日期补齐缺口。无需改首次配置或 UDA 每日 SQL。预估会读取元数据，不下载原片、不推理、不提交。以下两组示例按需选用，初始范围未扩展时，两组都覆盖同一批日期。

```bash
# 从当前连续覆盖段起点向前取 30 天
./tools/5090/uda.sh backfill --days 30 --dry-run
```

先看 `uncovered` 和 `pending.total`。若尚未回补过，默认首批为 2026-11-09 至 2026-12-08。确认需要这一批后执行。

```bash
./tools/5090/uda.sh backfill --days 30
bash tools/run_phase1.sh status
```

**每次成功执行 `--days 30` 都会再向前推进 30 天。** 若要可重复执行同一批，用明确的起止日期。已覆盖部分会跳过，已单独导入的同一成片也会跳过。

```bash
./tools/5090/uda.sh backfill --start-date 2026-11-09 --end-date 2026-12-08 --dry-run
./tools/5090/uda.sh backfill --start-date 2026-11-09 --end-date 2026-12-08
```

- **补固定截止日以后的成片**也可以指定起止日期。例如，等 `20261224` 或更新的分区就绪后，用 `./tools/5090/uda.sh backfill --start-date 2026-12-24 --end-date 2026-12-24 --dry-run` 预估当天数据。确认后去掉 `--dry-run`。结束日不能晚于所读分区的业务日。
- **补完全部更早历史**时，先运行 `./tools/5090/uda.sh backfill --all-history --dry-run`。去掉 `--dry-run` 后按自然月从近到远提交。

回补成功会扩展 `finished_coverage`，不推进每日截止时间。已经删除的原片和被覆盖的历史版本无法从当前快照恢复。详见[历史回补说明](phase1-daily-sync.md#历史回补)。

## 导入指定成片

空库和已有库都使用 `csv.sh`。首次正式执行会准备环境和模型，使用本地完整权重可加 `--offline-models`。已有 CSV 可直接使用，也可通过 [手动 SQL](xwsem-finished-snapshot-range.spark.sql) 选取成片。后者需修改开头两个日期参数并启用 Spark SQL 变量替换，保留每日任务和原来的 5090 初始配置。

**三种来源选一种。** 参数只填源桶内的对象键或前缀，省略桶名和协议。目录模式要求 `_SUCCESS`，只合并指定目录直接包含的 CSV 文件。单个文件无需成功标记。以下以手动任务的默认日期和业务日 `20261223` 为例，按实际输出替换。

```bash
# 方式一，预估整个 COS 分片目录
prefix=xwsem/manual/2026-12-09_2026-12-23/dt=20261223/
./tools/5090/csv.sh --cos-prefix "$prefix" --dry-run
```

```bash
# 方式二，预估 COS 单个文件
./tools/5090/csv.sh --cos-key xwsem/manual/finished.csv --dry-run

# 方式三，预估 5090 本地文件
./tools/5090/csv.sh --input /data/xwsem/imports/finished.csv --dry-run
```

核对 `total`、`unauthorized`、`duplicates`、`new`、`changed` 和 `reuse`。`check_media` 表示还需核验原片的数量，核验后仍可能命中特征库或本机缓存。正式执行时去掉所选命令的 `--dry-run`。以方式一为例，在设好 `prefix` 的同一终端执行。

```bash
./tools/5090/csv.sh --cos-prefix "$prefix"
bash tools/run_phase1.sh status
```

- CSV 使用带表头的 UTF-8，保留长 ID、ASR 引号和换行。`import` 不接受 `--dt`、`--reconcile` 或日期范围参数。详见[字段及校验规则](phase1-csv-import.md#3-清单格式与入库规则)。
- 仅新增或更新清单内已授权的成片，未列出的记录保留。完全相同的行去重，冲突和版本回退会停止导入。导入不推进每日进度，不将整天标记为已回补。
- CSV 独立建库后，`status` 显示每日同步尚未开始。可持续导入 CSV，或在同一目录执行 `./tools/5090/uda.sh` 或 `./tools/5090/mysql.sh` 接入每日同步。首次扫描会补齐配置范围内其他成片，沿用已有特征和缓存。详见[接入规则](phase1-csv-import.md)。
- 例如仅导入 10 月 25 日的一条成片，次日 `update` 会继续维护该条成片。以后回补 10 月 25 日时仍能补齐其他成片。后续全量分区应与已使用的手动快照同日或更新。

## 结果验收与发布

`update`、`backfill`、`import` 默认发布到同一 DMP 入口。加 `--local-only` 只在本机提交，之后用 `publish` 补发。`--dry-run` 仅供回补和 CSV 导入预估。完整发布先写入并回读特征分片、索引、变更文件和发布清单，最后更新 `xwsem/library/latest.json`。下游按发布链读取，不能仅凭每日截止时间判断是否有新版本。

以下路径相对于 `XWSEM_DATA_ROOT`。先看 `status` 与本批命令退出码，首次建库、恢复或需要全库校验时运行 `.venv/bin/xwsem verify-library --library "$XWSEM_DATA_ROOT/library"`。

UDA、MySQL 和 CSV 首次建库都使用[同一套向量配置](../configs/embedding.json)，后续增量和回补写入同一特征库。按 `library/latest.json` 的 `release` 路径打开发布清单，核对 `dtype` 为 `float16`，`dims` 中 `video` 和 `script` 各 256 维，其余八路各 128 维。十路合计 1536 维，每行纯向量占 3 KiB，另计模型、缓存、元数据和工作快照。

| 检查项 | 文件或命令输出 |
|---|---|
| 当前素材数量、已覆盖区间、每日截止、回补和导入次数 | `bash tools/run_phase1.sh status`，进度保存在 `state/sync.json` |
| 当前有效素材 | `library/catalog/<index_id>/current.jsonl`，按业务键找到 `part_id` 和从 0 开始的 `pos` |
| 内容理解、口播、向量 | `library/features/base/<feature_version>/<part_id>/facts.jsonl` 和同目录各通道 `.npy`，使用同一行号 |
| 本地推理缓存 | `cache/facts/` 和 `cache/vectors/`，不随正式库上传 |
| 运行日志 | `logs/dt=YYYYMMDD/phase1.log` 记录阶段。已建库的 `update` 看 `daily.log`，回补看 `backfill.log`，CSV 看 `import.log` |
| 失败记录 | `tmp/smoke/`、`tmp/bootstrap/` 或 `tmp/jobs/<作业ID>/` 下的 `snapshot/part-*/failures.jsonl` |

完整目录、COS 读取顺序和校验规则见[特征库与消费协议](library.md)。

### 查询已有向量库并发布重复度报告

从 5090 项目根目录运行 [evaluate.sh](../tools/5090/evaluate.sh)。读取已提交的 `library/` 向量和内容理解字段，使用 CPU 分块精确评分，无需 GPU、模型、原片和输入清单。将下方 ID 替换成已有的成片 ID。

```bash
cd /data/rd/dingqingguo01/algo-xwsem

# 单条评测，默认保留本机报告并发布
./tools/5090/evaluate.sh --query-id 956012340000000001

# 多条同批查询。两个 ID 都从历史候选中排除
./tools/5090/evaluate.sh --query-id 956012340000000001 --query-id 956012340000000002

# 本地验证，不访问 COS
./tools/5090/evaluate.sh --query-id 956012340000000001 --local-only
```

| 任务 | 待评范围和发布行为 |
|---|---|
| 首次建库 | 只建库。需要抽查时单独执行 `evaluate.sh` |
| 已建库的 `update`、`daily`、`sync` | 自动评测新增或特征变化的成片并发布日报。仅元数据变化、删除或无变更时不生成空报告 |
| CSV 追加、历史回补 | 默认只更新库。需要评测时在本次命令附加 `--with-report`。每个提交批次独立对照其余有效记录。回补时库中可能已有更新的素材 |
| 手动评测 | 指定一个或多个 `--query-id`。同一索引、查询集合、评分和业务版本复用本地报告 |
| 控制选项 | `--no-report` 跳过增量评测，`--local-only` 保留本机结果，`--cos-only` 只用 COS 回读，`--dry-run` 仅预估导入或回补 |

每条待评成片与同一 `scope_id` 下全部可见历史成片比较，排除本批所有待评 ID 的全部版本。只统计有效、未删除、未撤权的成片。标准 UDA、MySQL、CSV 清单未提供授权域时使用空字符串，域内可跨所有已授权专辑。上游须保证这些专辑允许互查，独立权限范围分开配置数据根目录和 COS 前缀。此处不改变特征身份和缓存键。单独复评旧素材时以本次冻结的有效索引为准，创建日期不代表版本可见时间。

**阅读报告**　打开终端输出的 `business_report.html`，点击素材查看全库、专辑内、跨专辑的对照表。综合、画面与内容、画面、脚本、创意、营销、叙事、表现和同一文件分别给出命中数、可比数与比例。高相似比例按该项达标 ID 数除以实际可比 ID 数计算，独立文件按内容摘要去重。分母为零时显示横线。全库独立去重，两个范围的文件数不能直接相加。最高分、前五平均分均为评分，不代表重复比例。详情见[评测统计口径](phase1-evaluation.md)。

### 查看模型摘要和教育属性

已有 V2 特征时，直接执行上面的 `evaluate.sh --query-id` 命令即可生成新版报告并发布。评测沿用 10 通道、1536 维 FP16、原有权重和阈值。教育对比在排名确定后进行，无需重跑模型、重新提取向量或清理缓存。补传旧报告会保留旧格式。V1 缺少的字段不能通过评测补齐。

1. 在 `business_report.html` 搜索素材 ID、摘要、学科或知识点。点击素材查看当前片和历史片的「模型摘要」，原文来自 `facts.jsonl` 的 `fields.general.summary`。缺失时显示「暂无模型摘要」。「业务总结」由评测规则生成，独立展示。
2. 查看「教育内容对比」。优先取同一文件，否则用主模式排名第一的历史片。逐项核对产品形态、学段、年级、学科、知识点、教学方法、关键词。没有可比历史片时只展示本片信息。
3. 可按「同知识点不同创意」「同教学方法不同案例」「同案例不同讲解」「同痛点不同解决方案」「跨学科创意复用」筛选。标签用于复核，可以重叠，不改变分数、排序、重复等级、数量和比例。详见[判定条件](phase1-evaluation.md#教育内容对比)。
4. 交接选片表用 `business_summary.csv`。服务读取 `summary.csv` 的 `model_summary`、`reference_model_summary`、`education_labels` 和成组的本片值、历史值、状态列，例如 `subjects`、`reference_subjects`、`subjects_status`。两份 CSV、HTML 和技术明细随同一批次上传。

### 从 COS 按批次或素材 ID 读取

下列命令只读 DMP 报告索引，使用已配置的 COS 凭证。发布成功时记录终端返回的 `batch_id`、`report_id`、`manifest` 和 `prefix`。

```bash
# 最新一次成功发布的增量日报
./tools/5090/evaluate.sh get

# 指定批次
read -rp '输入报告发布时返回的 batch_id ' batch
./tools/5090/evaluate.sh get --batch-id "$batch"

# 指定素材。显式授权域的库另加 --scope-id 授权域ID
./tools/5090/evaluate.sh get --asset-id 956012340000000001

# 查看该素材全部评分维度及参考素材，只读取对应的明细行
./tools/5090/evaluate.sh get --asset-id 956012340000000001 --detail
```

默认根目录为 `cos://zyb-toufang-dmp-1253445850/xwsem/reports/`。返回路径均相对该目录。应用服务可通过私有 COS GET 直接读取，业务 ID 保持字符串。

| 相对路径 | 用途 |
|---|---|
| `latest.json` | 最新日报，手动评测、回补和 CSV 不推进。沿 `previous_release` 可追溯前序日报 |
| `by-batch/<batch_id>/latest.json` | 批次发布记录，含报告路径、校验摘要和批次统计 |
| `assets/<asset_id>/latest.json` | 默认域的一条素材最近成功发布的评测。查看 `items` 中的版本、分范围指标、同文件命中和 Top K 参考素材 |
| `assets/scopes/<scope_id>/<asset_id>/latest.json` | 非空授权域独立索引。含特殊字符的标识用 `get` 命令查询 |
| `releases/dt=YYYYMMDD/<report_id>.json` | 不可变发布记录。日期沿用冻结分区，完整路径以返回值为准 |
| `batches/dt=YYYYMMDD/<report_id>/` | 完整的技术 CSV、业务 CSV、HTML、`details.jsonl` 和 `manifest.json`。标定用 `pairs.jsonl` 仅保留本机 |

**按批次读取**　先按 `manifest_sha256` 验证清单，再按 `checksums` 核验同目录的文件。跨批去重使用 `report_id`。

**按素材读取**　默认返回主模式的分范围摘要。加 `--detail` 时，`items[].detail.scopes` 包含该版本各范围的完整指标。例如跨专辑脚本重复比例为 `items[].detail.scopes.cross_album.metrics.script.high_id_rate`。对接 COS 的服务也可以按 `items[].offset` 和 `length` 请求同目录 `details.jsonl` 的字节范围 `bytes=offset-(offset+length-1)`，并用 `items[].sha256` 校验原始字节（包含行尾换行符）。字节偏移从 0 起，物理行号 `line` 从 1 起。

新版报告索引以 `education_version=1` 标识教育对比格式。该标识与内容理解 V2 的版本号独立。旧索引可能不含以下键，服务应按缺失处理。

| 按素材查询的返回字段 | 内容 |
|---|---|
| `items[].general.summary`、`items[].general.product_type`、`items[].general.keywords` | 当前素材的模型摘要、产品形态、关键词 |
| `items[].education`、`items[].education_labels` | 当前素材的五个教育字段、与选中历史片的教育重复类型候选 |
| `items[].reference` | 选中历史片的 `history`、`general`、`education` 和 `education_comparison`。无对照时为 null |
| `items[].reference.education_comparison.knowledge_points` | `status` 取 `same`、`partial`、`different`、`unknown`，`shared` 给出共有知识点 |
| `items[].detail.matches.overall[]` | 加 `--detail` 后可读每条综合候选的 `fields.general.summary`、`fields.education`、`education_comparison` 和 `education_labels`。无口播模式查看 `visual_context` |

查询入口表示最近评测结果，素材删除、撤权或版本更新后，应再按当前业务权限及有效版本过滤。按行读取只节省传输量。素材索引含历史摘要与属性，明细文件包含整批素材，读取权限只授予有权读取相应内容的服务。

### 单独补传报告

报告在特征库提交后发布。私有写入并按配置回读校验，先传不可变文件与清单，再更新素材、批次和日报入口。素材指针逐个推进，批次入口在全部素材索引成功后更新。若报告上传失败，已提交的特征库和同步进度保留。按日志给出的目录补传，目录中须有 `manifest.json` 和其余四个文件。无需重新执行导入、回补或推理。

```bash
# 手动报告目录为 reports/dt=YYYYMMDD/check-<摘要>，增量报告为状态中 reports 指向目录下的 history/
read -rp '输入本机报告目录绝对路径 ' report_dir
./tools/5090/evaluate.sh publish --report "$report_dir"
```

对同一批次重复补传会校验已有文件。较旧的评测不会覆盖更新的查询入口。没有当日新增评测时，`reports/latest.json` 保持原值。首次成功发布日报之前该对象不存在。

## 续跑与故障处理

先运行 `bash tools/run_phase1.sh status`，保留原始清单、配套摘要、权重、配置和 `tmp/`。不要手动修改 `sync.json`、`latest.json` 或删除待续跑标记。

| 现象 | 处理 |
|---|---|
| 首次建库中断 | CSV 重试原 `csv.sh` 命令。UDA 或 MySQL 重试原 `update` 命令，保留原参数。分阶段任务可用 `resume --to init --publish` 接续 |
| 已有待续跑批次 | 按 `status` 提示重试原命令。`state/uda-pending.json` 记录请求和批次。CSV 使用 `imports/` 中冻结的 JSONL 和摘要，替换源 CSV 不会改变该批次 |
| 首次批次来源不匹配，或 UDA 提示有待提交的 MySQL 批次 | 按提示改用原来源脚本续跑。分机增量按原批次 ID 执行 `mysql.sh sync`。完成后再切换来源 |
| 首次范围或专辑授权不匹配 | 核对 `XWSEM_EXPORT_CONFIG`、`configs/export.json`、首次批次摘要和库状态，恢复一致的初始配置。历史缺口用 `backfill` |
| 提示业务日过旧、缺片、行数异常或同日分区改变 | 核实 ODS 分区、`_SUCCESS` 和业务日。检查本机已缓存的 `exports/dt=YYYYMMDD/finished.jsonl`。已提交同日快照不可替换，使用更新的完整分区 |
| 授权清单缩量或待移除素材超过 10% | 先核实上游数据、授权和删除情况。确认属实才在原更新或回补命令上明确指定 `--dt YYYYMMDD --allow-shrink`。此选项不放宽分片完整性和版本检查 |
| COS 读取失败 | 区分源桶清单、原片和 DMP 回读，分别检查地域、凭证、令牌有效期、列举或读取权限。公开原片模式不适用于清单 |
| DMP 上传或回读失败 | 核对写入、私有 ACL 和下载权限。SHA-256 不一致时停止发布并核对同名对象。修复后重试原命令 |
| 只有远端库或本机有 `latest.json` 但缺少状态 | 按[迁移与恢复说明](library.md#一致性迁移与恢复)先恢复完整目录及引用分片，再执行下方恢复命令。不要重新建库覆盖已有发布链 |

仅在正式库文件齐全且需恢复本机状态时使用以下命令。

```bash
.venv/bin/xwsem restore-state --library "$XWSEM_DATA_ROOT/library"
.venv/bin/xwsem verify-library --library "$XWSEM_DATA_ROOT/library"
bash tools/run_phase1.sh status
```

### ZOS 路由与超时

优先读取 `zos.buckets` 中 DMP 对应行的 `addr`。没有专属地址时，脚本默认设置 `ZYB_CLUSTER_TYPE=docker`，使用边车套接字。运行 `test -S /usr/local/var/run/zos.sock && echo OK` 检查挂载。平台指定非集群代理时，配置 `zos.localProxy` 并执行 `ZYB_CLUSTER_TYPE='' bash tools/run_phase1.sh storage-check`。连接失败不会自动切换路由。

`zos.client` 默认连接超时 `500ms`、单次请求超时 `360s`、重试 2 次。验收结果中的 `proxySource` 标明路由。遇到 ZOS HTTP 244，检查逻辑桶、运行环境、对象路径及 `devPrefix`。`RUN_ENV=prod` 或 `tips` 时不传开发前缀。

| 设置 | 环境变量 |
|---|---|
| 源桶、地域、原片下载方式、额外可信来源 | `XWSEM_COS_BUCKET`、`XWSEM_COS_REGION`、`XWSEM_COS_DOWNLOAD_MODE`、`XWSEM_COS_ORIGINS` |
| DMP 桶、地域、前缀和回读方式 | `XWSEM_OUTPUT_BUCKET`、`XWSEM_OUTPUT_REGION`、`XWSEM_OUTPUT_PREFIX`、`XWSEM_READBACK` |
| ZOS 逻辑桶、套接字、专用地址、非集群代理 | `XWSEM_ZOS_BUCKET`、`XWSEM_ZOS_SOCKET`、`XWSEM_ZOS_ADDR`、`XWSEM_ZOS_LOCAL_PROXY` |

旧配置的 `xwsem/phase1` 前缀会自动映射到 `xwsem`。显式设置的 `XWSEM_OUTPUT_PREFIX` 优先。

## 手动准备环境和模型

`bash tools/run_phase1.sh setup` 和 `bash tools/run_phase1.sh models` 已覆盖下列安装和下载步骤。需要手动准备时，先按需安装系统依赖。使用 root 时可省略 `sudo`。

```bash
sudo apt-get update
sudo apt-get install -y ffmpeg tmux python3-venv
```

检查系统工具，使用与正式库一致的数据目录。

```bash
cd /data/rd/dingqingguo01/algo-xwsem
umask 077
export XWSEM_DATA_ROOT="${XWSEM_DATA_ROOT:-/data/xwsem}"
mkdir -p "$XWSEM_DATA_ROOT"/{exports,state,tmp,logs,weights}
nvidia-smi --query-gpu=index,name,memory.free,driver_version --format=csv
df -h "$XWSEM_DATA_ROOT"
df -i "$XWSEM_DATA_ROOT"
ffmpeg -version
ffprobe -version
```

首次安装 Python 3.12 环境和依赖。以下命令使用仓库指定的 PyTorch 版本和 CUDA 12.8 安装源。

```bash
if ! command -v uv >/dev/null; then
  python3 -m venv "$HOME/.venvs/xwsem-uv"
  "$HOME/.venvs/xwsem-uv/bin/python" -m pip install uv
  export PATH="$HOME/.venvs/xwsem-uv/bin:$PATH"
fi
if [[ ! -x .venv/bin/python ]]; then uv venv --python 3.12; fi
source .venv/bin/activate
uv pip install torch==2.9.1 torchvision==0.24.1 torchaudio==2.9.1 \
  --index-url https://download.pytorch.org/whl/cu128
uv pip install -e '.[gpu,cos,export]'
uv pip check
```

### 下载模型并检查八卡

```bash
python tools/stage_models.py
xwsem doctor
```

默认优先访问 Hugging Face，无法直连时自动使用 ModelScope。使用 ModelScope 需要先安装 Git LFS。要指定下载源，在已激活的环境中执行 `python tools/stage_models.py --source modelscope`，或给 5090 启动脚本设置环境变量 `XWSEM_WEIGHTS_SOURCE=modelscope`。下载脚本还支持 `auto`、`hf` 和 `hf-mirror`。

模型与版本锁统一保存在 `$XWSEM_DATA_ROOT/weights/`，默认目录为 `/data/xwsem/weights/`。若 GPU 机无法联网，在能访问模型仓库且已安装本项目的机器上准备权重。使用 Hugging Face 时安装 `huggingface-hub>=0.34,<1`。将完整权重目录连同 `revisions.json` 复制到 GPU 机的上述目录，运行 `xwsem doctor`。首次建库使用这些本地权重时加 `--offline-models`。

| GPU 编号 | 模型 | 任务 |
|---|---|---|
| 0～4 | Qwen3-VL-8B-Instruct | 视频内容理解 |
| 5～6 | Qwen3-VL-Embedding-2B | 视频与文本向量化 |
| 7 | Qwen3-ASR-1.7B | 补充语音转写 |

默认分配见 [推理配置](../configs/inference.json)。`doctor` 检查权重文件和八卡 BF16 运算，实际模型加载与推理在试跑阶段验证。

## 旧版 MySQL 交接

已有旧版 `work/base` 时先按[迁移说明](library.md#一致性迁移与恢复)接入有效特征。已有 MySQL 成片库切换到 UDA 时，先完成待提交的旧批次，保持首次日期和专辑授权一致，再使用截止时间不早于原库进度的全量 UDA 分区运行 `update`。切换成功后由 UDA 维护。成片、物料混合库继续使用原 MySQL 流程。

同机直连时使用 `./tools/5090/mysql.sh update`。仅内网机可访问数据库时，按[分机交接说明](phase1-daily-sync.md#旧版-mysql-导出和交接)把 JSONL 与同名摘要传至 5090 的 `exports/dt=YYYYMMDD/`，首次与后续增量分别执行下列命令。每次成功后将 `state/sync.json` 回传内网机。脚本不会自动跨机传输。

```bash
# 首次接收内网机的全量清单
./tools/5090/mysql.sh update --preexported
```

```bash
# 后续每次接收内网机 export-daily 生成的增量清单
read -rp '本次导出批次 ID ' batch
./tools/5090/mysql.sh sync --batch "$batch"
```
