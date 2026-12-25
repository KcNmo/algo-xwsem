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

## 专辑演示

[demo.sh](demo.sh) 默认处理高中业务专辑 384，固定北京时间 2026-12-09 至 2026-12-23，含首尾。CSV 缺少独立的业务线字段，这次按已确认的专辑 ID 限定业务范围。模型推断的学段用于解释，避免用它二次过滤业务样本。更换专辑或日期用 `--album-id`、`--start-date`、`--end-date`，仍校验授权配置。

先确认现有 5090 环境可读原片 COS、可读写私有 DMP，权重和 `revisions.json` 已在 `$XWSEM_DATA_ROOT/weights/`。默认数据目录为 `/data/xwsem`。已有私有配置或完整环境变量将直接复用。首次执行会按项目配置检查 Python 3.12、FFmpeg、GPU、模型及安装依赖，缺少 Python 包时仍需可用的包源或 uv 缓存。模型始终离线使用。只执行预估时无需这些依赖。

```bash
cd /data/rd/dingqingguo01/algo-xwsem
export XWSEM_DATA_ROOT="${XWSEM_DATA_ROOT:-/data/xwsem}"
bash tools/5090/demo.sh --dry-run
bash tools/5090/demo.sh --preview-pairs 3
```

自动查找 `$XWSEM_DATA_ROOT/imports/finished.csv` 和数据目录或仓库 `data/` 下的 `imports/2026-12-09_2026-12-23/dt=*/finished.csv`。找到多个文件或使用其他路径时，给每条命令加 `--input /绝对路径/finished.csv`。相对路径从仓库根目录计算。预估只筛选 CSV 和统计条数，实际导入继续执行标准校验。

本次清单预估 358 条，原片标称共约 36.68 GiB。首日 34 条作底库，其余 324 条逐日回看。358 条均有口播文本，按清单时长初检有 343 条可复用，其他可能需要重新转写。末日 79 条与此前 279 条相比，初筛 9 条口播全文相同、另 23 条开头相同。最终转写和文件校验以 5090 的运行结果为准。这些数量仅用于核对输入和抽取对照。

1. 脚本按选中行的 SHA-256 前 16 位隔离任务，写入 `$XWSEM_DATA_ROOT/demo/album384/2026-12-09_2026-12-23/<摘要>/`。同一清单可按原命令重试。独立缓存、特征库和任务锁，复用上层权重。原始 CSV、正式库和每日进度保持不变。
2. 每次在新目录 `report-*/analysis/` 生成 [12 个视角、三档粒度和精确复核报告](../../docs/clustering.md)。核对报告总数和基线后，默认通过 COS SDK 发布到 DMP 的 `<配置前缀>/demo/album384/2026-12-09_2026-12-23/<摘要>/clusters/<report_id>/`。清单最后上传并回读，终端输出本地路径和发布回执。回读模式为 `cos`，不依赖 ZOS。加 `--local-only` 可关闭发布，首次向量化仍需读取原片。
3. 复制 `analysis/cluster_report.html` 到本地即可离线查看。可选 `--preview-pairs 3` 额外下载前 3 对的去重原片，校验摘要后只放在 `analysis/` 同级的 `previews/`。需播放时一并复制该目录，在「重复复核」点击「关联本地原片」选中全部文件，保留文件名。视频格式须受浏览器支持。
4. 建议先看「历史趋势」的 12 月 23 日，点「查看配对」。在「重复复核」切换「口播全文相同」「开头相同，全文有差异」与「历史待复核」，对照画面、口播和分项分数。再回地图解释相似主题。人工结论在刷新前导出。高分仅表示候选，命中率不等于业务确认率。

同一份清单已建库后可用 `--report-only` 只跑 CPU。按需要选择其中一条命令。

```bash
# 不发布，复用已建库的向量，重算完整报告
bash tools/5090/demo.sh --report-only --local-only
# 测试指定视角和粒度
bash tools/5090/demo.sh --report-only --local-only --views overall,script,hook --resolution medium
# 对相同清单重出报告并发布，另下载前 3 对预览
bash tools/5090/demo.sh --report-only --preview-pairs 3
```

可加 `--cluster-config` 或 `--rules` 指定实验参数。精确复核默认最多 5,000 条。大范围仅做主题分析时，直接在已有库上运行 `xwsem cluster`。发布失败时本地报告仍保留，可将 `XWSEM_OUTPUT_PREFIX` 设为终端打印的独立 DMP 前缀，使用 `XWSEM_READBACK=cos .venv/bin/xwsem cluster-publish --report /绝对路径/analysis` 补传。
