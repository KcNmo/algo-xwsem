# algo-xwsem

一期离线完成视频理解、向量化与重复度评测。输入来自 xwmis 授权清单和 COS 原片。八卡推理输出七组 26 个字段、ASR 正文及可用的分句时间和 10 路 FP16 向量，合计 1536 维。CPU 扫描指定历史快照，分别统计命中的业务 ID 与不同文件。无需 xwmis 下发请求、Redis、向量数据库或常驻 API。

- [统一目录、COS 消费协议、旧库迁移与换机恢复](docs/library.md)
- [腾讯云 8 × RTX 5090 执行手册](docs/phase1-tencent-cloud-5090.md) · [按数据来源选脚本](tools/5090/README.md) · [通用入口](tools/run_phase1.sh)
- [COS 原片、DMP 私有桶与 ZOS 边车配置](configs/defaults/storage.json) · [上传及回读验收](tools/storage_check.py)
- [UDA 成片每日全量导出 SQL](docs/xwsem-finished-snapshot-df.spark.sql) · [5090 通过 COS SDK 下载清单](docs/phase1-export.md#uda-每日成片清单)
- [UDA 手动指定日期导出 CSV](docs/xwsem-finished-snapshot-range.spark.sql) · [非 DMP 源桶和本地 CSV 导入](docs/phase1-csv-import.md)
- [数据准备与全量导出](docs/phase1-export.md) · [默认导出配置](configs/defaults/export.json)
- [八卡回填、COS 暂存与断点恢复](docs/phase1-backfill.md)
- [每日增量更新、定时调度和全量对账](docs/phase1-daily-sync.md)
- [特征组、独立版本与按需回填](docs/phase1-features.md) · [基础任务声明](configs/features/base.json)
- [一期评分、校准与报告说明](docs/phase1-evaluation.md)
- [业务选片报告与复核示例](docs/business-report.md) · [业务文案与展示配置](configs/business.json)
- [选定范围内的素材聚类、分布地图和多样性分析](docs/clustering.md) · [模拟数据生成器](tools/demo_cluster.py)
- [V2 字段字典](docs/understanding-v2.md) · [内容理解示例](docs/examples/understanding_v2.json) · [JSON Schema](schemas/understanding_v2.json) · [通用提示词](prompts/understanding_v2.txt) · [教育规则](prompts/education_v1.txt)
- [推理配置](configs/inference.json) · [向量构造配置](configs/embedding.json) · [评分配置](configs/similarity.json) · [三期规划](docs/offline-video-evaluation.md)

## 5090 工作目录与运行入口

项目工作目录为 `/data/rd/dingqingguo01/algo-xwsem`。运行数据默认存放在 `/data/xwsem`，通过 `XWSEM_DATA_ROOT` 可指定其他绝对路径。已有 `work/base` 时先按[迁移说明](docs/library.md)接入旧特征，避免重新建库。

导出和存储的默认配置集中在 [configs/defaults/](configs/defaults/)。本机覆盖文件仍放在 `configs/export.json` 和 `configs/storage.json`，由 Git 忽略。环境变量 `XWSEM_EXPORT_CONFIG` 和 `XWSEM_STORAGE_CONFIG` 指定的路径优先于本机文件。请勿将凭证写入默认配置。

```bash
cd /data/rd/dingqingguo01/algo-xwsem
export XWSEM_DATA_ROOT=/data/xwsem
bash tools/run_phase1.sh status
```

[UDA 每日分区](tools/5090/uda.sh)、[MySQL](tools/5090/mysql.sh) 和 [CSV 清单](tools/5090/csv.sh) 均可独立首次建库，支持 `--help` 和 `status`。三种入口共用同一份正式特征库和缓存。CSV 仅处理清单内的授权成片，可随时追加，不推进每日同步进度。见 [CSV 首次建库与追加导入](docs/phase1-csv-import.md)。

以下以 UDA 为例。在 UDA 配置[每日全量 SQL](docs/xwsem-finished-snapshot-df.spark.sql)，等 ODS 分区完成后运行。5090 按[执行手册](docs/phase1-tencent-cloud-5090.md)配置 COS、DMP 和授权专辑。默认从北京时间昨天的完整分区读取，首次和后续更新共用一个库，5090 无需连接数据库。

```bash
bash tools/run_phase1.sh setup-storage
bash tools/run_phase1.sh storage-check

# 首次建库，之后自动增量。默认发布至 DMP，有新增或特征变化时自动评测并发布日报
./tools/5090/uda.sh update

# 可选，预估后向前补 30 天。每次成功执行 --days 都会继续向前推进
./tools/5090/uda.sh backfill --days 30 --dry-run
./tools/5090/uda.sh backfill --days 30
bash tools/run_phase1.sh status

# 可选，手动任务写完 _SUCCESS 后预估该目录。替换成实际的日期范围和业务日
./tools/5090/csv.sh --cos-prefix xwsem/manual/2026-12-09_2026-12-23/dt=20261223/ --dry-run

# 可选，完整对账或按指定成片进行评测
./tools/5090/uda.sh update --reconcile
./tools/5090/evaluate.sh --query-id 956012340000000001
./tools/5090/evaluate.sh get --asset-id 956012340000000001
```

`update`、`backfill` 和 `import` 默认发布到同一个 `xwsem/library/latest.json`，加 `--local-only` 仅本机提交，后续用 `publish` 补发。`daily` 和 `sync` 默认发布，分阶段的 `all` 和 `resume` 用 `--publish`。评测只对照同一授权域内的历史库，排除整批待评 ID，按全库、专辑内、跨专辑统计。见[报告查询和补传](docs/phase1-tencent-cloud-5090.md#从-cos-按批次或素材-id-读取)。详见[指定日期、按月回补和故障恢复](docs/phase1-daily-sync.md#历史回补)。

## 查看业务报告

执行 `xwsem evaluate` 后，浏览器直接打开输出目录的 **`business_report.html`**。可按重复程度、类型和建议筛选，点击素材查看双方的模型摘要和[七项教育内容对比](docs/phase1-evaluation.md#教育内容对比)。教育类型只供复核，沿用原有向量、分数和重复率。用 **`business_summary.csv`** 交接全批次选片表。服务可[从 COS 按批次或素材 ID 读取](docs/phase1-tencent-cloud-5090.md#从-cos-按批次或素材-id-读取)。

已有一期技术报告时，可单独生成业务文件，无需模型、GPU、快照或 COS。输出目录须尚未创建。

```bash
xwsem business --report docs/examples/phase1-simulated --output work/business-from-example
```

## 在 CPU 上复现一份报告

从项目根目录运行。以下命令只用模拟向量，不下载模型、不访问 COS。每次使用新的输出目录。

```bash
uv venv --python 3.12
source .venv/bin/activate
uv pip install -e .
# 14 条模拟选片案例，打开 work/selection/report/business_report.html
python -m tools.demo_business work/selection
# 单条技术评测示例
python tools/demo_snapshot.py work/demo
xwsem evaluate --history work/demo/history --queries work/demo/queries \
  --output work/demo/report --top-k 1 --write-pairs
cat work/demo/report/summary.csv
```

单条技术示例中有 5 个可见历史 ID。4 个有可比口播，其中 2 个综合达标，指向同一个文件。另一个 ID 缺口播，单列于 `visual_context`。展示 1 个样例不会改变全量计数。

[模拟汇总 CSV](docs/examples/phase1-simulated/summary.csv) · [模拟明细 JSONL](docs/examples/phase1-simulated/details.jsonl)

## 探索一批成片的聚类分布

`xwsem cluster` 从正式库或已提交的 base 快照中筛选成片，按文件去重，在选中范围内独立聚类。浏览器离线打开 `cluster_report.html`，可切换七种视角、框选和导出清单、查看代表片、专辑分布和每日趋势。使用当前 Python 3.12 环境安装可选依赖。

```bash
uv pip install -e '.[cluster]'
# 1,200 个独立模拟文件，输出 work/cluster-demo/report/cluster_report.html
python -m tools.demo_cluster work/cluster-demo
# 从正式库读取。日期按北京时间，报告目录必须是新目录
xwsem cluster --input /data/xwsem/library --start-date 2026-12-09 --end-date 2026-12-23 \
  --views all --resolution all --output work/reports/cluster-01
```

聚类只使用现有特征，不消耗 GPU，不修改正式库或每日评测。用 `--views extended` 查看开场等五个扩展视角，用 `--review` 对小范围素材生成近重复候选、逐日历史趋势和人工复核页。见[筛选条件、评分口径、资源与抽样说明](docs/clustering.md)。

[5090 专辑演示](tools/5090/README.md#专辑演示)从本地 CSV 开始，默认取高中业务专辑 384 的 2026-12-09 至 2026-12-23 成片，在独立目录完成 GPU 向量化和 CPU 分析。默认仅发布报告至 DMP 演示目录。

```bash
bash tools/5090/demo.sh --dry-run
bash tools/5090/demo.sh --preview-pairs 3
```

## 导出范围和结果

UDA 每天导出全部有效成片元数据。5090 的 UDA、MySQL 初始扫描与手动 UDA SQL 默认处理**北京时间 2026-12-09 至 2026-12-23 创建的成片**，包含首尾两天，日期固定。初始日期由 `configs/export.json` 的 `finished_time_range` 指定。CSV 可单独导入范围外的成片。日常更新、评测和专项任务读取同一正式库。详见[成片创建日期](docs/phase1-export.md#成片创建日期)。

一键流程只处理授权专辑的有效成片。导出使用统一的 `exports/dt=YYYYMMDD/`，原片按 COS Key 读取，可用的 ASR 随清单复用。视频物料、媒体审核明细和拒审统计按[数据准备手册](docs/phase1-export.md)单独执行。媒体审核不参与基础特征推理。

正式库位于 `/data/xwsem/library`，可直接传给 `evaluate`、`FeatureReader` 以及后续专项的 `plan` 和 `run`。当前评分阈值需要通过业务样本校准。详见[特征组与专项回填](docs/phase1-features.md)。

## 测试

系统需提供 FFmpeg 和 ffprobe。运行 `python -m unittest discover -s tests -v`。核心测试使用真实短视频解码与替代推理进程。安装模型依赖后另测随机小型 Qwen3-VL 的输入、池化、生成接口。生产库、COS 与 8 张 5090 的吞吐量和实际业务准确率仍需现场验证。
