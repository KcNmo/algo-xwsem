# 5090 手动导入成片 CSV

**CSV 可独立首次建库，也可追加到已有的 MySQL、UDA 或 CSV 成片库。** 在 5090 先按[执行手册](phase1-tencent-cloud-5090.md)配置授权和存储。已有清单时可直接跳至[预估及执行](#2-5090-预估及执行)。无需预先运行 UDA 任务或连接 MySQL。已有库继续使用相同的初始日期、专辑授权、模型、数据根目录和 COS 发布前缀。

| 场景 | 处理方式 |
|---|---|
| 只使用 CSV | 每次执行 `csv.sh`，只更新清单内的授权成片。首次导入后 `status` 显示每日同步尚未开始，已覆盖日期为空 |
| CSV 建库后接入 UDA | 在原目录执行 `./tools/5090/uda.sh`。使用不早于导入记录的完整分区，补齐配置区间，按行号维护单独导入的范围外成片 |
| CSV 建库后接入 MySQL | 同机执行 `./tools/5090/mysql.sh`。首次从零开始扫描配置范围内的授权专辑。分机时先回传 `state/sync.json`，再按[增量交接](phase1-daily-sync.md#旧版-mysql-导出和交接)执行 `export-daily` 和 `sync` |
| 已在做每日同步 | 继续使用原来的每日命令。CSV 不切换每日数据源，不推进截止时间，也不扩展整段日期。已切换到 UDA 的库仍由 UDA 维护 |

三种入口共用 `library/` 和 `cache/`。接入每日同步时，重叠素材按已有特征和缓存复用规则处理。MySQL 的日期查询不覆盖范围外的单条导入，后续可用 CSV 更新这些成片。要补齐整个日期区间，用 [UDA 回补](phase1-daily-sync.md#历史回补)。

## 1. UDA 独立手动任务

保留[每日全量任务](xwsem-finished-snapshot-df.spark.sql)。新建手动 Spark SQL 任务 `xwsem_finished_snapshot_range`，粘贴[日期范围 SQL](xwsem-finished-snapshot-range.spark.sql)。启用 Spark SQL 变量替换。开头两个参数与 5090 默认配置一致，按北京时间筛选 2026-12-09 至 2026-12-23 创建的成片，包含首尾两天。

```sql
SET xwsem.start_date=2026-12-09;
SET xwsem.end_date=2026-12-23;
```

- 以北京时间 `create_time` 为准，含起止日。起始日必填。结束日不限时将第二行写成 `SET xwsem.end_date=;`，目录名变成 `2026-12-09_/`。结束日早于起始日会报错。
- `{@date}` 选择两张 ODS 表均已完成的同日全量分区。历史日期也用最新分区，按创建时间筛选仍然有效的成片，保留一键衍生。避免用旧快照覆盖库中较新的变更。
- 例如业务日为 `20261223`，输出目录为 `cosn://zyb-toufang-1253445850/xwsem/manual/2026-12-09_2026-12-23/dt=20261223/`。同范围同业务日重跑会覆盖该目录，不能与下载同时执行。日任务仍写 `xwsem/exports/`。
- 清单包含业务 ID、原片 Key 和 ASR 原文，须在上游限定授权并禁止匿名读取。5090 使用 [COS 源桶配置](phase1-tencent-cloud-5090.md) 和签名 SDK，即使原片使用公开读取模式。单文件需有 HEAD、GET 权限，目录需列举和读取权限。DMP 桶用于发布特征。

## 2. 5090 预估及执行

首次建库和追加导入使用相同命令。首次预估缺少环境时只准备读取清单所需的依赖。首次正式导入会准备推理环境并检查模型，已备好权重可加 `--offline-models`。没有有效授权行时不创建空库。以下示例中的范围和业务日替换为实际输出。COS 参数只填源桶内的对象键或目录前缀。

```bash
cd /data/rd/dingqingguo01/algo-xwsem
export XWSEM_DATA_ROOT="${XWSEM_DATA_ROOT:-/data/xwsem}"
prefix=xwsem/manual/2026-12-09_2026-12-23/dt=20261223/
./tools/5090/csv.sh --cos-prefix "$prefix" --dry-run
```

核对数量后在同一终端执行。

```bash
./tools/5090/csv.sh --cos-prefix "$prefix"
./tools/5090/csv.sh status
```

三种输入方式选一种。目录模式检查 `_SUCCESS`，分页读取直接子目录层级的所有 CSV 分片，按 ETag 下载并核对大小和下载前后的清单。也可单独指定一个完整 CSV 文件，单文件无需成功标记。

```bash
# 单个 COS 对象
./tools/5090/csv.sh --cos-key xwsem/manual/finished.csv --dry-run

# 5090 本地 CSV
./tools/5090/csv.sh --input /data/xwsem/imports/finished.csv --dry-run
```

`--dry-run` 只读取清单及已有索引，不下载原片、不推理、不提交。去掉该选项正式导入，默认发布至同一 DMP 入口。加 `--local-only` 仅本机提交，之后运行 `bash tools/run_phase1.sh publish` 补发。原片可用 `--local-media` 指定本地镜像。

| 预估字段 | 含义 |
|---|---|
| `total`、`unauthorized`、`duplicates` | 原始记录数、跳过的未授权行数、授权范围内相同重复行数 |
| `new`、`changed`、`unchanged` | 业务键新增、已有记录变化、元数据完全相同的数量 |
| `reuse`、`check_media` | 确认可直接复用、需要核验原片的数量。核验后仍可能命中特征库或缓存 |
| `file_bytes`、`size_gib`、`unknown_size` | 需核验原片的已知大小合计及大小未知的条数 |

## 3. 清单格式与入库规则

推荐直接使用手动 SQL 的原始输出。UTF-8 CSV 可带 BOM，每个文件都需带表头。含逗号、换行或引号的字段用双引号包裹，内部双引号写两次。不要用表格软件将 ID 转为浮点数。

- 必填列为 `row_id,asset_id,album_id,version,create_time,update_time,file_pid`。前三列对应成片表主键、video_id 和专辑 ID，使用正十进制字符串。版本为非负整数，时间为 Unix 秒，`file_pid` 为源桶 MP4 或 MOV 对象键。
- 可选列为 `kind,file_type,folder_id,source,source_ref_id,file_md5,file_size,duration_ms,asr_status,asr_result,snapshot_dt`。仅接收 finished 视频。ASR 两列须同时提供或同时省略，更新已有成功转写的成片时须提供两列。保留文件大小和 MD5 有助于免下载复用。
- SQL 输出 `snapshot_dt`，同一批使用同一业务日。需要写入变更时，快照不能早于库最近使用的分区。后续每日更新和回补也须使用足够新的分区。自行准备的 CSV 若省略此列，以清单的最新创建或更新时间保护新数据，无法据此确认原始快照日期。
- 相同行自动去重。行号或业务键冲突、版本或更新时间回退、输入损坏会停止导入。导入只新增或更新清单内的授权成片。没有列出的成片保留。范围外成片单独跟踪，不将同一天的其他成片标记为已处理。后续全量更新继续检查变更、删除和撤权。
- 正式导入共用 `library/` 和 `cache/`。部分清单不推进每日截止时间，不扩展整段日期。源 CSV 不上传 DMP。清单验证完成后，实际变化行和摘要冻结在本机 `imports/`，失败时保留原有正式库，按 `status` 提示重试相同命令。待续跑时使用已冻结的批次，替换源文件不改变该批次。
