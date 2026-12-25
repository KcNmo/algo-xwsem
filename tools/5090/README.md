# 5090 按数据来源执行

先在 5090 上进入项目目录，确认数据目录和当前进度。首次使用先按[执行手册](../../docs/phase1-tencent-cloud-5090.md)准备环境、授权与存储。

```bash
cd /data/rd/dingqingguo01/algo-xwsem
export XWSEM_DATA_ROOT="${XWSEM_DATA_ROOT:-/data/xwsem}"
./tools/5090/uda.sh status
```

**三种来源都能独立首次建库。** 按本次任务选择一行，沿用相同的 `XWSEM_DATA_ROOT`。手动 UDA 任务产出的 CSV 走 CSV 入口。

| 任务 | 从项目根目录执行 |
|---|---|
| [UDA](uda.sh) 首次建库或按北京时间昨天的分区更新 | `./tools/5090/uda.sh` |
| 指定 UDA 业务日，替换为已完成的分区 | `./tools/5090/uda.sh update --dt 20261223` |
| 预估向前回补 15 天 | `./tools/5090/uda.sh backfill --days 15 --dry-run` |
| [MySQL](mysql.sh) 同机直连建库或更新 | `./tools/5090/mysql.sh` |
| 使用内网机导出的首次清单和同名摘要建库 | `./tools/5090/mysql.sh update --preexported` |
| [CSV](csv.sh) 预估本地文件 | `./tools/5090/csv.sh --input /data/xwsem/imports/finished.csv --dry-run` |
| 预估非 DMP 源桶单个文件 | `./tools/5090/csv.sh --cos-key xwsem/manual/finished.csv --dry-run` |
| 预估手动 SQL 产出的分片目录，需有 `_SUCCESS` | `./tools/5090/csv.sh --cos-prefix xwsem/manual/2026-12-09_2026-12-23/dt=20261223/ --dry-run` |

每个脚本都支持 `--help` 和只读的 `status`。脚本会切换到项目根目录，相对路径以项目根目录为准。路径含空格时加双引号，本地文件建议用绝对路径。COS 参数只填桶内对象键或前缀。

- `uda.sh` 和 `mysql.sh` 省略命令时执行 `update`。已切到 UDA 的库不能回切 MySQL。内网导出与 5090 分开部署时，按[分机交接步骤](../../docs/phase1-daily-sync.md#旧版-mysql-导出和交接)操作。
- CSV 首次建库和追加使用相同命令。先用 `--dry-run` 核对数量，去掉后正式执行。CSV 不推进每日截止或覆盖整天。需要每日同步时，在原目录执行 `./tools/5090/uda.sh` 或 `./tools/5090/mysql.sh`，详见[首次接入说明](../../docs/phase1-csv-import.md)。
- 历史回补需要已建库。重复执行 `backfill --days 15` 会继续向前推进。
- `update`、`backfill` 和 CSV 正式导入默认发布到 DMP。加 `--local-only` 只提交到本机。三个入口调用同一个 [run_phase1.sh](../run_phase1.sh)，共用特征库、缓存、任务锁和日志。中断后按原来源、原参数重试。

## 评测和报告查询

首次建库只生成特征。已建库后 `update`、`daily` 和 `sync` 默认评测新增、特征变化的成片，发布特征库和日报。`--no-report` 跳过评测，`--local-only` 只写本机。CSV 追加及回补用 `--with-report` 开启。全库限于同一授权域，整批待评 ID 不进入历史候选。

```bash
./tools/5090/evaluate.sh --query-id 101 --query-id 102
./tools/5090/evaluate.sh get --asset-id 101
./tools/5090/evaluate.sh get --asset-id 101 --detail
./tools/5090/evaluate.sh get --batch-id "$batch"
./tools/5090/evaluate.sh get
./tools/5090/evaluate.sh publish --report "$report_dir"
```

将 ID、发布回执的 `batch_id` 和本机报告目录替换为实际值。详见[查询已有向量库并发布重复度报告](../../docs/phase1-tencent-cloud-5090.md#查询已有向量库并发布重复度报告)。
