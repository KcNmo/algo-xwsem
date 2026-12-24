# algo-xwsem

一期离线完成视频理解、向量化与重复度评测。输入来自 xwmis 授权清单和 COS 原片。八卡推理输出五组 18 个字段、ASR 原文和 10 路 FP16 向量。CPU 扫描指定历史快照，分别统计命中的业务 ID 与不同文件。无需 xwmis 下发请求、Redis、向量数据库或常驻 API。

- [腾讯云 8 × RTX 5090 一键执行、分阶段运行与续跑](docs/phase1-tencent-cloud-5090.md) · [Bash 入口](tools/run_phase1.sh)
- [COS 原片、DMP 私有桶与 ZOS 边车配置](configs/storage.example.json) · [上传及回读验收](tools/storage_check.py)
- [数据准备与全量导出](docs/phase1-export.md) · [导出配置](configs/export.example.json)
- [八卡回填、COS 暂存与断点恢复](docs/phase1-backfill.md)
- [每日增量更新、定时调度和全量对账](docs/phase1-daily-sync.md)
- [特征组、独立版本与按需回填](docs/phase1-features.md) · [基础任务声明](configs/features/base.json)
- [一期评分、校准与报告说明](docs/phase1-evaluation.md)
- [业务选片报告与复核示例](docs/business-report.md) · [业务文案与展示配置](configs/business.json)
- [内容理解示例](docs/examples/understanding_v1.json) · [JSON Schema](schemas/understanding_v1.json) · [提示词](prompts/understanding_v1.txt)
- [推理配置](configs/inference.json) · [向量构造配置](configs/embedding.json) · [评分配置](configs/similarity.json) · [三期规划](docs/offline-video-evaluation.md)

## 首次克隆

在已配置 GitHub SSH 访问权限的服务器上执行。

```bash
cd /data
git clone git@github.com:KcNmo/algo-xwsem.git
cd algo-xwsem
```

仓库只包含不带凭证的示例配置。可直接使用环境变量，或从 `configs/*.example.json` 复制出 `configs/export.json` 和 `configs/storage.json`，按需填写本机配置。程序优先读取本机文件，Git 忽略这两个文件以及 `data/`、`work/`、`weights/`。请勿把凭证写入示例文件。

## 腾讯云存储验收

在服务器项目根目录执行，存储检查无需启动模型或构建镜像。

```bash
bash tools/run_phase1.sh setup-storage

# DMP 写入、COS 和 ZOS 回读，只使用合成文件
bash tools/run_phase1.sh storage-check

# 已有 data/history.jsonl 后，选择一种方式检查原片下载
bash tools/run_phase1.sh source-check
bash tools/run_phase1.sh source-check --public-media
```

原片默认走签名 SDK。显式加 `--public-media` 可测试公开读取，成功后在推理、续跑和同步时沿用该选项。已有 ASR 随清单导出。DMP 私有归档仍需授权。凭证可通过环境变量或 `XWSEM_STORAGE_CONFIG` 指向的本地 JSON 配置，仓库模板不存密钥。

ZOS 按 DMP 桶的 `addr`、集群边车、非集群 `localProxy` 的顺序选路。脚本默认设置 `ZYB_CLUSTER_TYPE=docker`。双通道存储验收核对字节数及 SHA-256，结果见 `work/storage-check/<随机ID>/result.json`。单独验证 COS 可加 `--cos-only`。凭证、原片来源限制及常见错误见[执行手册](docs/phase1-tencent-cloud-5090.md)。

首次建库或每日更新需要归档时分别运行 `bash tools/run_phase1.sh all --publish` 或 `bash tools/run_phase1.sh daily --publish`。已建库可运行 `bash tools/run_phase1.sh publish`。正式归档逐个文件回读通过后再提交本地状态。

## 查看业务报告

执行 `xwsem evaluate` 后，浏览器直接打开输出目录的 **`business_report.html`**。投放同学可按重复程度、类型和建议筛选，编导可点击素材查看与同一条历史片的差异。用 **`business_summary.csv`** 交接全批次选片表。原技术报告仍然保留。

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

## 真实任务

内网导出机安装 `uv pip install -e '.[export]'`。[导出配置](configs/export.example.json) 已预填地址、端口、库名和只读账号，密码优先读 `XWSEM_DB_PASSWORD`，未设置或为空时读 `db.password`。请勿提交真实密码。按[数据准备手册](docs/phase1-export.md)确认专辑授权范围后再使用以下全量命令。

```bash
python tools/export_snapshot.py --check-db --kind finished
python tools/export_snapshot.py --all-albums --kind finished --dry-run --summary data/estimate.json
python tools/export_snapshot.py --all-albums --kind finished --output data/history.jsonl
```

改为 `--kind all` 可同时导出视频物料。历史媒体审核记录由 `tools/export_review.py` 单独导出，只做历史数据准备和统计，不参与重复度打分。GPU 机只需素材清单和原片访问权限。

按[八卡手册](docs/phase1-backfill.md)准备环境、模型和授权清单。历史与待评批次分别生成快照，后续调权仅需重复最后一条命令。

```bash
xwsem inspect data/history.jsonl
xwsem doctor
export ZYB_CLUSTER_TYPE=docker
xwsem run --input data/history.jsonl --work work/full --cache work/cache --stage-prefix semantic/staging
xwsem verify --work work/full
xwsem run --input data/queries.jsonl --work work/queries --cache work/cache
xwsem evaluate --history work/full --queries work/queries --output work/reports/trial-01
```

启用 `--stage-prefix` 会上传完整分片。正式发布需另调 `xwsem publish`。报告保存在本地。默认权重、线性标定和阈值均为试验初值。旧七字段、九向量快照不能混用，需以新目录重新生成。

## 每日增量更新

首次全量完成后，把原始导出摘要和已完成的基础快照一起接入有效库。只需建库一次。

```bash
xwsem init-library --work work/full --summary data/history.summary.json --library work/base
xwsem verify-library --library work/base
```

内网导出机读取上次成功回传的 `state/sync.json`。文件名每天使用新值。将 JSONL 及同名 `.summary.json` 送至 GPU 机后执行 `sync`，成功后再回传新的状态文件。

```bash
# 内网导出机
python tools/export_snapshot.py --all-albums --kind finished --incremental \
  --state data/state/sync.json --output data/daily/20261224.jsonl

# GPU 机
xwsem sync --input data/daily/20261224.jsonl --library work/base --cache work/cache --compare-daily
```

正常情况下仅新增、替换或输入不确定的原片需要下载。每日自动评测新增及有效特征变化的成片，排除已删除和已替换的旧版本。历史向量仍在 CPU 上按块扫描。定时入口、每周对账、按月整理和 COS 备份见[每日同步手册](docs/phase1-daily-sync.md)。

后续补充专项时可将 `work/base` 直接作为 `plan` 或 `run` 的输入。专项版本与快照独立，详见[回填手册](docs/phase1-features.md)。

## 测试

系统需提供 FFmpeg 和 ffprobe。运行 `python -m unittest discover -s tests -v`。核心测试使用真实短视频解码与替代推理进程。安装模型依赖后另测随机小型 Qwen3-VL 的输入、池化、生成接口。生产库、COS 与 8 张 5090 的吞吐量和实际业务准确率仍需现场验证。
