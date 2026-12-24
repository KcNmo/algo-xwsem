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

UDA 和 MySQL 入口默认执行 `update`，会提交并发布。回补和 CSV 导入可先用 `--dry-run` 预估。三个入口都调用 [run_phase1.sh](../tools/run_phase1.sh)，沿用原配置、特征库、缓存和任务锁。环境准备、存储验收、独立发布和评测仍使用通用入口。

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

5090 依次查找 `XWSEM_EXPORT_CONFIG` 指定的文件、`configs/export.json`、[仓库默认配置](../configs/export.defaults.json)。首次建库前核对以下字段，保留配置里的其他字段。`allowed_album_ids` 填授权专辑 ID 列表，`null` 表示接受上游清单中的全部专辑。5090 筛选前会把完整分区下载到本机。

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

已有可用的私有配置时直接核对桶和前缀。程序优先读取 `XWSEM_STORAGE_CONFIG` 指定的文件，其次读取 `configs/storage.json`。首次没有配置时，可将以下不含凭证的 JSON 保存为 `configs/storage.json`，权限设为 `600`。不要覆盖既有配置。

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

核对 `check` 打印的创建日期和预计条数。`source-check` 应输出 `ok=true`，可加 `--query-id` 指定首次清单中的成片。试跑后在授权环境抽查 `tmp/smoke/snapshot/part-000000/facts.jsonl` 中的 `fields`、`script` 和 `asr_origin`。确认结果后继续执行。

```bash
./tools/5090/uda.sh resume --from full --to init --publish
bash tools/run_phase1.sh status
.venv/bin/xwsem verify-library --library "$XWSEM_DATA_ROOT/library"
```

- 首次流程顺序为 `setup → models → export → check → smoke → full → init → report`。`all` 和 `resume` 仅在显式加 `--publish` 时发布正式库。已有环境和权重、仅需准备 UDA 首次清单时用 `all --from export --to check`。**单独运行 `export` 走旧版 MySQL 导出流程。**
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
| 更新并为本批新增或特征变化的成片生成本地日报，同时发布库 | `./tools/5090/uda.sh daily --publish` |
| 本机提交，稍后补发 | `./tools/5090/uda.sh update --local-only` |
| 补发本地已提交的版本 | `bash tools/run_phase1.sh publish` |

当天需要日报时，直接用 `daily --publish` 代替该次 `update`。同一业务日的普通更新在成功后再次执行会复用已提交结果。`--reconcile` 扩大核对范围到全部已覆盖记录，不会改变日期配置。脚本不会自动安装定时任务，见[调度示例](phase1-daily-sync.md#调度示例)。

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

| 检查项 | 文件或命令输出 |
|---|---|
| 当前素材数量、已覆盖区间、每日截止、回补和导入次数 | `bash tools/run_phase1.sh status`，进度保存在 `state/sync.json` |
| 当前有效素材 | `library/catalog/<index_id>/current.jsonl`，按业务键找到 `part_id` 和从 0 开始的 `pos` |
| 内容理解、口播、向量 | `library/features/base/<feature_version>/<part_id>/facts.jsonl` 和同目录各通道 `.npy`，使用同一行号 |
| 本地推理缓存 | `cache/facts/` 和 `cache/vectors/`，不随正式库上传 |
| 运行日志 | `logs/dt=YYYYMMDD/phase1.log` 记录阶段。已建库的 `update` 看 `daily.log`，回补看 `backfill.log`，CSV 看 `import.log` |
| 失败记录 | `tmp/smoke/`、`tmp/bootstrap/` 或 `tmp/jobs/<作业ID>/` 下的 `snapshot/part-*/failures.jsonl` |

完整目录、COS 读取顺序和校验规则见[特征库与消费协议](library.md)。

### 单条成片评测

复用正式库中的向量做 CPU 评测。替换示例成片 ID，省略 `--query-id` 时取当前库第一条有效成片。

```bash
bash tools/run_phase1.sh report --query-id 956012340000000001
```

终端会打印 `business_report.html` 所在路径。单条报告写到 `reports/dt=YYYYMMDD/check-<摘要>/`，只有执行 `report --query-id 956012340000000001 --publish` 时才单独上传到 DMP 的 `xwsem/reports/`。发布特征库不会自动发布报告。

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
./tools/5090/mysql.sh sync --batch "$batch" --publish --no-report
```
