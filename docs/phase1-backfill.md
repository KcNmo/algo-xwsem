# 一期工程设计与八卡操作手册

> 5090 项目工作目录为 `/data/rd/dingqingguo01/algo-xwsem`，运行数据默认写入 `/data/xwsem`。生产批次请使用[统一入口](phase1-tencent-cloud-5090.md)及[正式库目录](library.md)。下文 `data/` 和 `work/` 是手动指定的独立作业示例，不能直接作为一键流程的分区批次。

本手册针对默认 `base` 任务。首次全量完成后请保留对应的 `.summary.json`，用于[建立有效库及每日更新](phase1-daily-sync.md)。增量选片、专项运行和版本隔离见[按需回填手册](phase1-features.md)。

## 1. 完成标准与边界

目标是把**指定快照内获授权、未删除且可读取的历史视频**转换为可复用的整片与内容理解向量。先在单台 Linux 八卡机跑通从清单到归档的闭环。一次作业由一个 Python 主进程、若干 CPU 工作线程和八个单卡推理进程组成。一次只需要启动一条 `xwsem run` 命令。

- 成片和视频物料都可生成向量，保留 `kind`。后续只在 `finished` 内统计历史成片命中，`segment` 只用于追溯来源。旧版本以 `archive` 单列。
- 清单总数等于成功业务行数加失败行数。成功行包含部分字段缺失的记录。每条成功行都必须有有效的 `video` 向量。静音素材允许缺 `script`。缺项不作为零相似。
- 存量全量向量化完成后，才组织具体待评批次做相似度扫描。一次性回填不运行全库两两比较。用 [xwsem evaluate](phase1-evaluation.md) 比较指定批次与冻结历史，生成离线选片报告。
- 只在模型输入阶段进行整片采样。不保存可检索的局部帧向量，不做镜头复制时长判断。检测脚本相似时以实际转写为准，不用 VLM 编造台词。
- 实现假定同机八张卡共享本地磁盘。若腾讯云实际提供多台机器，按专辑或不重叠的清单文件分配独立任务，每台改成自己的 GPU 编号和工作目录。当前调度器不做跨机互联。

## 2. 工程结构

```text
algo-xwsem/
  pyproject.toml                  Python 3.12，按内网导出、COS、GPU 分组依赖
  configs/inference.json          模型目录、GPU 分配、视频预算、分片大小
  configs/features/base.json      默认任务和算法修订号
  configs/defaults/export.json   创建日期、导出范围、分页、超时及进度间隔
  configs/defaults/storage.json  COS、DMP 和 ZOS 默认配置
  configs/embedding.json          十路维度和文本输入映射
  configs/similarity.json         标定、分组、权重与阈值
  configs/business.json           业务报告标题、分页、类型与建议文案
  prompts/understanding_v2.txt    通用广告理解提示词
  prompts/education_v1.txt        教育行业规则
  prompts/retry_v2.txt            纠错提示词
  schemas/understanding_v2.json   结构化输出与枚举
  tools/
    export_snapshot.py            检查只读连接、估算规模、按专辑导出视频清单
    daily_sync.py                 同机定时入口和冻结批次重试
    export_review.py              独立导出历史媒体审核记录
    reject_coverage.py            统计已有拒审样本的渠道、类别和时间
    stage_models.py               下载模型并保存修订号，支持离线搬运
    demo_snapshot.py              构造可复算快照
    demo_business.py              构造 14 条业务选片样例并评测
    ablation.py                   标注对的字段消融与阈值扫描
  src/xwsem/
    features/                     分组、身份、版本、计划与联合读取
    understanding/                JSON 解析、Schema 校验
    embedding/                    按字段构造输入
    evaluation/                   余弦、标定、分类、报告
      business/                   选片决策、内容对照、离线 HTML 与 CSV
    cli.py                        导出后推理、回填、库管理、评测与发布入口
    records.py                    ID、字段、ASR 与数据统计
    media.py                      COS 或本地文件、字节校验、ffprobe、FFmpeg
    models.py                     单卡常驻进程、提示词、字段校验、池化和降维
    pipeline.py                   有界并发、同文件复用、进度、断点和失败隔离
    snapshot.py                   分片、行映射、质量校验、COS 恢复与发布
  tests/
    test_batch.py                 文件、音视频、模拟推理、失败与恢复
    test_features.py              专项、回填、独立版本和旧快照兼容
    test_sync.py                  每日变更、有效索引、报告、备份和整理
    test_export.py                导出、统计、分页与对账
    test_understanding.py         七组字段与输入构造
    test_evaluation.py            跨块统计、时间隔离、消融与重评分
    test_qwen.py                  随机小型 Qwen3-VL 的 CPU 接口测试
```

导出、特征生成和评测独立运行。可选的历史拒审样本统计命令在单独进程中从指定的可信 algo-xwrepair 目录加载拒因分类器，不更改全局 PYTHONPATH。

### 2.1 从两个仓库沿用的业务约定

| 源码 | 核对结果与本期处理 |
|---|---|
| [xwmis 成片](../../xwmis/models/video/finished_video.go) 和 [物料](../../xwmis/models/video/segment.go) | 主键 `id` 用于分页。`video_id` / `segment_id` 才是业务标识。`duration` 用毫秒，`file_size` 用字节。保留来源、专辑、文件夹、版本和时间。人工上传来源不等同于人工拍摄 |
| [ASR 结果构建](../../xwmis/service/asr/asr.go)、[句子定义](../../xwmis/api/asr/client.go)、[状态常量](../../xwmis/components/xwconsts/material_options.go) | `asr_status=1` 且 `asr_result` 为有效句子数组才允许复用。检查秒级起止、顺序、文本和实测时长。`3` 表示无音轨，实测仍以当前原片为准 |
| [音频身份](../../xwmis/models/video/finished_audio.go) 和 [转写触发](../../xwmis/service/asr/asr_trigger.go) | xwmis 维护独立音频。已有 `audio_source_md5` 时核对 `file_md5`，后者为空则按版本和路径计算回退身份。下载原片后直接抽音轨补 ASR，省去第二次 MP3 请求 |
| [修复文件签名](../../xwmis/service/algorepair/frame.go) 和 [修复详情](../../xwmis/service/algorepair/detail.go) | 继承“文件身份与审核版本分离”的约定。下载后用内容 SHA-256 确认相同文件。修复中间步骤的 `stepId` 与正式成片 ID 分开，未入成片表的步骤不计成片 |
| [algo-xwrepair 媒体访问](../../algo-xwrepair/src/media.py) 和 [COS 初始化](../../algo-xwrepair/src/service.py) | 沿用 SDK、HTTPS、临时令牌、对象 Key 检查。只接收配置桶内 Key，不接受任意外链、签名 URL、路径跳转。分块落盘，控制单文件大小 |
| [提示词上下文](../../algo-xwrepair/ai/src/context/prompt.py)、[JSON 解析](../../algo-xwrepair/shared/model_json.py) | 不向模型暴露 URL、业务状态及来源结论。禁止重复字段，检查 26 个键、类型和多选枚举。模型返回无效结构时增加纠错提示重试一次 |
| [转写服务](../../algo-xwrepair/ai/src/models/asr.py) 和 [RAG 分片装载](../../algo-xwrepair/src/knowledge/loader.py) | 转写链路含异步回调和 Redis。本期直接加载本地模型。沿用固定版本和分片校验思路，原片桶与输出桶单独配置。拒审样本不承担全量清单职责 |

### 2.2 清单和身份

最小单行示意。业务 ID 按字符串传递，禁止先经过浮点表示。

```json
{"kind":"finished","asset_id":"956012340000000001","album_id":"12","version":"3","file_pid":"example/demo.mp4","file_type":"video","duration_ms":120000,"asr_status":1,"asr_result":[{"start_time":0.2,"end_time":2.5,"text":"这道应用题有两种解法"}]}
```

| 标识 | 生成方式与用途 |
|---|---|
| 业务版本 | `(scope_id, kind, album_id, asset_id, version)`。重复即拒绝整张清单。一个文件可对应多行 |
| `content_id` | 读取完整原片时计算 SHA-256。校验非空文件大小与合法 32 位 MD5。缺失 MD5 时仍可按实测内容归并，无法据此证明对象在导出前未被覆盖 |
| `feature_id` | 对特征版本、授权域、专辑、内容摘要和可复用转写输入（含有效分句时间）共同计算摘要。同一专辑内相同输入才共享推理。相同脚本不同画面不会合并。跨专辑独立计算 |
| `understanding_version` | 模型摘要、Prompt、Schema、采样、输入预算和转写策略。`understanding_id` 还绑定授权域、专辑、内容摘要和实际复用的转写输入 |
| `embedding_version` | Embedding 权重摘要、帧数、处理方式、维度和构造模板。`feature_id` 将其绑定到 `understanding_id` |
| `evaluation_version` | 评分规则和算法修订号。只写入报告，修改阈值后无需执行 `run` |
| `business.version` | 业务文案规则修订号、配置和 HTML 模板的摘要。可从原报告单独[重新生成](business-report.md) |
| `feature_version` | 记录组名、结构版本与实际推理规格的摘要，独立于其他专项、调度和评分规则 |
| `snapshot_id` | 已提交根清单 SHA-256。用 `xwsem verify` 查看 |
| `version` | 由清单文件摘要、业务行数、分片大小、计划、来源与特征规格决定。相同输入与配置可断点重跑。换清单必须换工作目录，可复用同一授权域的本地特征缓存 |

导出清单只有当前状态。`create_time` 是业务创建时刻，不能证明当前视频版本在创建时已经存在。若需对历次替换文件补录，另按 [Q4](history-manifest.sql) 查线索，去重、确认授权、匹配对象归档后再转换成 `kind=archive` 的清单，使用旧文件自己的路径和元数据。单独清单记录不可恢复数。没有可靠可见时间的旧片不能用于按历史时点回放。

## 3. 运行时数据流

```text
主进程读一片清单 ── CPU 线程按行下载、检查文件、探测音视频
                     │
                     ├─ 已存在相同有效输入 ──────────────────────┐
                     └─ 未命中缓存                              │
                         ├─ 有可用 ASR，直接复用                 │
                         ├─ 有音轨缺 ASR，GPU 7 补转写          │
                         └─ 无音轨，保留缺项                     │
                             ↓                                 │
                      FFmpeg 生成同一份临时采样文件              │
                             ↓                                 │
                      GPU 0～4 任一空闲进程生成七组 26 项信息           │
                             ↓                                 │
                      GPU 5～6 任一空闲进程生成整片及文本向量      │
                             ↓                                 │
                      本地原子写入单条缓存 ──────────────────────┘
                             ↓
                 按原清单顺序写分片 → 校验 → 可选 COS 暂存
                             ↓
                   全量对账 → 本地总清单 → 单独发布
```

### 3.1 八卡如何分工

| 物理卡 | 默认模型和实现 | 处理方式 |
|---|---|---|
| 0～4 | [Qwen3-VL-8B-Instruct](https://huggingface.co/Qwen/Qwen3-VL-8B-Instruct) | 5 个独立副本。每次一条视频加口播，贪心解码，最多 1536 个输出 token |
| 5～6 | [Qwen3-VL-Embedding-2B](https://huggingface.co/Qwen/Qwen3-VL-Embedding-2B) | 2 个副本。整片只用画面。口播和八项非空文本单独编码，同一素材内文本合批 |
| 7 | [Qwen3-ASR-1.7B](https://github.com/QwenLM/Qwen3-ASR) | 按需转写 16 kHz 单声道音频。不做时间戳对齐 |

- 主进程不加载 CUDA 模型。`spawn` 创建单卡独立子进程，先设 `CUDA_VISIBLE_DEVICES` 再导入 PyTorch，每个进程只使用本地 `cuda:0`。模型只加载一次。各角色用空闲进程队列分发，CPU 线程等待其对应结果。无需 NCCL、张量并行或独立推理服务。
- 先用 5+2+1，避免首批缺 ASR 时整批卡住。可以将 7 号卡改给 VL，但此时 `gpus.asr=[]` 的作业遇到需补转写的记录会失败。更稳妥的做法是保留一张补转写卡，或将需要补转的清单另批处理。配置以能看见的实际物理卡为准。
- 这是稳定性优先的起跑配置。实际可用显存、CPU 核数、磁盘与带宽仍需在租机检查。默认 16 个在途任务。FFmpeg 限制解码线程，模型通过路径共享 RGB 采样文件，队列内不传整段视频和显存张量。
- 以 120 秒、竖版 9:16 视频为例，默认约 120 帧，每帧约 256 × 448，RGB 共约 41.3 MB。短片按实长采样，长片扩展采样间隔覆盖全片。视觉编码再从缓存里均匀取最多 64 帧，模型输入按偶数帧处理，关闭处理器二次抽帧。视频与音轨分别解码，两种视觉模型共用一次画面解码。

### 3.2 七组字段与十路特征

[通用提示词](../prompts/understanding_v2.txt)组合[教育规则](../prompts/education_v1.txt)，多选枚举在启动时从[输出约束](../schemas/understanding_v2.json)注入。每个有效输入只请求一次视频理解，解析失败可纠错一次。ASR 正文存入 `facts.script`，有效分句存入 `facts.asr_segments`。新增八个字段供结构化检索和专项任务读取。详见[V2 字段字典](understanding-v2.md)和[字段与计分规则](phase1-evaluation.md)。

[向量构造配置](../configs/embedding.json)指定整片、口播各 256 维，创意、开场、叙事、痛点、解决方案、利益、案例、表现各 128 维。按[向量模型参考实现](https://github.com/QwenLM/Qwen3-VL-Embedding/blob/main/src/models/qwen3_vl_embedding.py)取得末个有效 token，逐通道截维、按 FP32 做 L2 归一化，再写 FP16。十路合计 1536 维，每行 3072 字节，每百万向量行约 3.072 GB，另计缓存、元数据、报告与临时媒体。

本地分层缓存先写已验证的理解 JSON，再写完整向量。向量阶段失败或仅修改 Embedding 配置时，使用相同 `--cache` 可省去相同输入的 ASR 和 VL 推理。受影响的任务依然需要读取视频校验内容和解码整片。若共享采样帧上限变化，理解版本也会变。推理实现发生语义变更时同步调整 [基础任务声明](../configs/features/base.json) 或 [版本模块](../src/xwsem/features/version.py) 的对应算法修订号。评分规则或分类逻辑变更时维护 `evaluation.scoring.version`。升级自旧九路格式请启用新工作目录，不要改名覆盖旧快照。

## 4. 从空机器到全量运行

### 4.1 在内网准备只读清单

执行目录为项目根目录。内网和 GPU 主机使用各自的 Python 环境。全量命令及独立媒体审核导出见[数据准备手册](phase1-export.md)。也可以直接从已授权的数仓导出同格式文件。

```bash
uv venv --python 3.12
source .venv/bin/activate
uv pip install -e '.[export]'
mkdir -p data
umask 077
python tools/export_snapshot.py --check-db --kind finished
python tools/export_snapshot.py --albums 12 13 --kind finished --dry-run
python tools/export_snapshot.py --albums 12 13 --kind finished --output data/history.jsonl
xwsem inspect data/history.jsonl
```

- 上例的 12、13 是占位专辑 ID。导出机与 GPU 机须保持[成片创建日期](phase1-export.md#成片创建日期)一致，启用日期限制的外部成片清单须带有 Unix 秒整数 `create_time`。数据库连接信息仅在内网导出机提供，GPU 机不需要数据库账号。
- [导出程序](../tools/export_snapshot.py)查有效专辑，再按[清单 SQL](history-manifest.sql) Q2 或 Q3 的相同条件统计并导出。每次在同一个只读一致性快照内记录上界及预期条数，默认按主键每页 1000 行，逐专辑对账。优先在专用只读副本上执行，避免长事务影响线上。截止时间限制业务创建时间，不会复原当时的表状态。
- 仅适用于操作方有完整授权的专辑，文件夹级权限须在上游受限视图或数仓导出中落实。作业不代替权限审核。不要把包含身份凭证的签名 URL、全库账号或过期权限带到租机。
- 自行导出时，对齐 `asset_id`、`album_id`、`version`、`kind`、`file_pid`、`file_type`。尽量带齐 Q2/Q3 的文件校验、类型、时间、ASR、来源字段。`inspect` 会检查重复业务版本和基础范围，输出 ASR 候选量。`asr_status=1` 本身无法独立证明原始转写与当前文件相符，换片信息不可信的清单设置 `reuse_asr=false`。
- 导出失败时保留 `.incomplete`，换新文件名重新导出一致性快照。通过批准的内网传输方式将最终 JSONL 及摘要文件放到 GPU 机的 `data/history.jsonl` 并核对 SHA-256。超大清单建议按授权专辑分多次作业。`inspect` 会在内存中保留业务主键集合，推理矩阵只按块处理。

### 4.2 在 GPU 机准备依赖和权重

建议 Linux x86_64、Python 3.12 和 FFmpeg。确保整台主机的 8 张 GPU 对同一个容器可见。本项目直接按配置设置子进程的可见卡，不要与其他作业复用同一组设备。以下为 [PyTorch 官方 CUDA 12.8 安装组合](https://pytorch.org/get-started/previous-versions/)的候选环境。目标机驱动、显存和包解析仍需实测。

```bash
nvidia-smi --query-gpu=index,name,memory.total,memory.free,driver_version --format=csv
df -h .
df -i .
ffmpeg -version
ffprobe -version
uv venv --python 3.12
source .venv/bin/activate
uv pip install torch==2.9.1 torchvision==0.24.1 torchaudio==2.9.1 --index-url https://download.pytorch.org/whl/cu128
uv pip install -e '.[gpu,cos]'
uv pip check
python tools/stage_models.py
xwsem doctor
```

- [stage_models.py](../tools/stage_models.py) 默认优先使用 Hugging Face，无法直连时自动选择 ModelScope。也可运行 `python tools/stage_models.py --source modelscope` 指定国内下载源，需要 Git LFS。镜像 `hf-mirror` 对部分模型的大文件可能返回 404。
- 权重统一保存在 `$XWSEM_DATA_ROOT/weights/`，默认目录为 `/data/xwsem/weights/`。`revisions.json` 按模型和下载源固定版本。ModelScope 下载后会在能读取 HF 文件清单时按清单筛选文件。只需下载一次，推理时各进程只读本地权重。
- 如果 GPU 机无法联网，先在可下载权重的机器上准备模型，再将整个权重目录和其中的 `revisions.json` 复制到 GPU 机的同一数据目录，执行 `xwsem doctor`。
- `doctor` 核对本地模型文件和每张卡的 BF16 小矩阵运算。它不实际加载三组大模型。第一批小样必须确认每个子进程启动日志、可用显存和三种模型输出。`doctor` 以及每次执行 `run` 都会重新读取模型文件计算摘要，有一次顺序磁盘读取的开销。
- [默认存储配置](../configs/defaults/storage.json) 分别配置原片和输出桶。原片凭证使用 `XWSEM_COS_SECRET_ID`、`XWSEM_COS_SECRET_KEY`、`XWSEM_COS_TOKEN`。DMP 建议独立设置 `XWSEM_OUTPUT_SECRET_ID`、`XWSEM_OUTPUT_SECRET_KEY`、`XWSEM_OUTPUT_TOKEN`。也可通过 `XWSEM_STORAGE_CONFIG` 指定服务器私有配置，在 `cos` 和 `output` 下设置 `secretId`、`secretKey`、`token`。同一账户优先选环境变量整组，缺少专用输出凭证时才沿用原片账户。不同地域可用 `XWSEM_COS_REGION` 和 `XWSEM_OUTPUT_REGION` 分别覆盖。临时凭证到期后更新并重试。
- 已有历史清单时，运行 `bash tools/run_phase1.sh source-check` 验证单条原片。需要尝试免密读取时加 `--public-media`，底层命令使用 `XWSEM_COS_DOWNLOAD_MODE=public`。只有显式标为公开的原片桶可选此模式。公开地址受 `cos.origins` 限制，不跟随重定向，仍校验大小和有效 MD5。已有 ASR 从清单读取。存储凭证、读取方式和代理地址不参与模型特征版本。
- 在 5090 按[执行手册](phase1-tencent-cloud-5090.md)运行 `bash tools/run_phase1.sh storage-check`。暂存与归档都通过 COS 私有写入，默认分别经 COS 与 ZOS 下载核对。ZOS 先看 DMP 专属 `addr`，再按集群变量选择边车或 `localProxy`。手动调用底层命令走边车时设置 `export ZYB_CLUSTER_TYPE=docker` 并确认套接字可用。只有直连 COS 时可显式设置 `export XWSEM_READBACK=cos`，该模式未验证 ZOS。暂存恢复仍使用 COS GET，仅对象不存在才视为未命中。
- 若只有本地镜像，给 `run` 增加 `--local-media /mnt/video-root`，目录下保持与 COS Key 相同的路径，省略 `--stage-prefix` 可完全本地运行。发布为独立操作。

### 4.3 小样、试跑与全量

```bash
mkdir -p data work
umask 077
xwsem inspect data/history.jsonl
head -n 16 data/history.jsonl > data/smoke.jsonl
xwsem run --input data/smoke.jsonl --work work/smoke --cache work/cache
xwsem verify --work work/smoke
```

第一步只查接口兼容。样例中至少放入一条需补转写的有声素材、一条已有 ASR 和一条静音片，查看 `facts.jsonl` 的 `asr_origin`，确认没有把所有视频误判成无声。取前 16 条只是示例，不能代表全库。

第二步从不同来源、时长、授权专辑、快切、数字人、静音、修复与重拍中选约 500 条。保留少量同文件多 ID 和同脚本换人的对照样本。用 `data/pilot.jsonl` 和 `work/pilot` 运行同一命令。确认每路缺失率、解析失败率、证据质量和显存峰值后冻结配置。共享 `--cache` 时试点已完成的同版本特征可复用，仍需读取原片核对字节。

第三步开始全量。下列命令会将已成功的分片写入指定私有暂存区，适合可能释放的租机。脚本启用管道错误传播，便于批任务发现非零退出。

```bash
set -eo pipefail
export ZYB_CLUSTER_TYPE=docker
source .venv/bin/activate
umask 077
mkdir -p work
xwsem run --input data/history.jsonl --config configs/inference.json \
  --work work/full --cache work/cache --stage-prefix semantic/staging \
  2>&1 | tee -a work/full.log
xwsem verify --work work/full
```

完成后检查上游有无撤权、删除和换片，确认产物对应目标快照。发布到有相同访问限制的结果域时执行下列独立命令。

```bash
xwsem publish --work work/full --prefix semantic/published
```

发布会再读校验并上传完整快照，最后提交根 `manifest.json`，目标路径带根清单摘要。暂存和发布两套副本有额外流量与容量开销。正式使用前为原片缓存、暂存和历史快照分别配置清理周期。只发布 `snapshot/` 的白名单文件，避免传播临时媒体和本地缓存。

## 5. 恢复、对账和交付

```text
work/full/
  run.json                            原始输入 SHA、代码和权重版本、配置
  snapshot/
    manifest.json                     只有所有分片对账后才生成
    part-000000/
      metadata.jsonl                  每成功业务 ID 一行，含 pos、feature_id、missing
      facts.jsonl                     每向量行一条，含完整口播、可用分句、26 个字段、时长、来源及生成长度
      video.npy  script.npy                               各 [N, 256]
      creative_idea.npy hook.npy story.npy pain.npy       各 [N, 128]
      solution.npy benefit.npy proof.npy presentation.npy 各 [N, 128]
      failures.jsonl                  每失败业务行一条，含 stage、error
      manifest.json                   行数、缺失、失败、文件校验值
      backup.json                     本机暂存回执，仅在启用暂存时存在
work/cache/facts/前两位/理解摘要.json     通过校验的理解结果与口播
work/cache/vectors/前两位/特征摘要.npz  完整特征缓存，试点和全量作业可以共用
```

**行号规则**　`(part, pos)` 表示特征行。多个业务行可共享一个 pos。多个分片也可保存同一个 content_id，跨片计数须再次按 ID、内容摘要分别去重。`vectors` 统计物理行数，不能直接用作全库唯一文件数。`partial` 是成功行的子集，反映至少一个字段缺失。每路缺项都标记在 `metadata.missing`，对应矩阵行填零占位。

**恢复策略**　每 1024 条业务行提交并校验一片。单机工作目录加独占锁。每条理解结果和完整向量分别原子写入本地缓存。只有校验通过且失败数为零的分片才可远程恢复。数据异常会阻止正式发布。

| 情况 | 执行动作 |
|---|---|
| 进程中断或临时令牌到期 | 重新配置有效凭证，重跑相同命令。完整分片只做校验，未完成分片需再读原片，缓存命中时跳过模型 |
| 租机释放、换机 | 重新放置同一清单、配置、代码和权重，使用同一输出桶和暂存前缀，新工作目录启动。程序按版本探测、下载、核对分片。没完成的分片重新处理 |
| 某条视频校验不符、损坏或无法下载 | 记入分片失败文件，其他分片继续。整个分片全部失败时提前退出，防止凭证或模型普遍异常。单次结束仍有失败则不生成可发布总清单 |
| 输入记录需修正、文件已被删除或永久不可恢复 | 保留原始失败清单，修正授权范围或文件后生成新清单、新工作目录。单独对账原始总数、成功数和无法恢复数。不能从报告中悄悄丢弃失败项 |
| OOM、视频超过预算、VLM 输出被截断 | 先检查错误阶段。默认 2 GiB、900 秒、16384 输入 token 是试跑上限。超限项另组清单，调整分辨率、帧数、长度限制或输出预算。改变特征版本的结果独立发布，比较前统一重算 |
| 清单或向量校验错误 | 停止使用损坏的分片，保留故障副本。从同版已核对的暂存区恢复到新目录，或重建分片。不能把校验错误转换为零命中 |

### 5.1 资源和工期怎样估算

成功记录的 `vl_output_tokens` 按尝试顺序列出实际生成长度，两个数表示首次输出无效、纠错后成功。失败记录的 `vl_invalid_at_limit` 表示重试仍无效且触及生成上限，`vl_invalid` 表示其他结构或解析异常。达到上限仅是疑似截断，需复查后再调整。

- 单机先按 16 个在途任务试跑。2 GiB 是每一条原片的硬上限，极端情况下并发原片约 32 GiB。另留 RGB 临时文件、WAV、权重、最终矩阵和缓存空间。单条缓存会产生大量小文件，运行前看磁盘 inode。若 CPU 解码或磁盘饱和，先降 `workers`，不要增加常驻进程。
- 每完成 25 行输出进度和分阶段错误统计，每片打印累计操作次数和时间。计时包含等待 GPU 的排队时间，不能当成单卡纯推理延迟。另用 `nvidia-smi dmon` 观察八卡利用率和显存。首批加载、导出、校验和上传分别计时。
- 用连续多片的成功业务行数除以墙钟时间得到端到端行吞吐。全量工期按清单行数除以该吞吐估算，另计尾批和异常补跑。按 `emb_count` 统计实际推理次数，结合 `cache_count` 判断复用率。不要用第二次缓存命中的速度估首跑产能。
- 暂存结果应与输入版本匹配，正式交付同时记录成功数、部分完成数、各字段缺失数、各来源分布、失败原因和人工复核样例。当前 CLI 对账行数、矩阵和掩码，分来源质量分析由试点复核完成。

### 5.2 验证范围

本地测试用 FFmpeg 生成带音轨和无音轨的短视频，验证媒体探测和采样。用模拟推理和内存对象存储验证分片、别名、校验、重试、快照隔离与换机恢复。另启动八个 CPU 子进程验证角色分配和进程复用，并用 Transformers 4.57.6 的随机小型 Qwen3-VL 验证视频张量、文本批处理、池化和生成调用。CPU 评分测试包括 500 条模拟记录、去重、权限和时间过滤、不同评分模式与阈值试验。未连接公司数据库、COS、真实模型权重或腾讯云八卡环境，当前不能承诺生产性能和实际召回质量。
