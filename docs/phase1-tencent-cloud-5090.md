# 腾讯云 8 × RTX 5090 执行手册

适用于单台 Ubuntu 服务器，使用 Bash。假设代码位于持久化数据盘的 `/data/algo-xwsem`，原片从 COS 读取，特征和报告保存在本地。使用 `--publish` 可将内容理解、向量和索引归档到 DMP 私有桶。路径不同请替换下文的项目目录。

**推荐使用下方脚本。** 需要逐条运行时，首次按第 1～7 步操作，之后每天执行第 8 步。两种方式共用相同的清单、缓存、素材库和增量进度，选一种即可。

| 运行方式 | 首次导出 | 每日更新 |
|---|---|---|
| GPU 机获准并能连接公司 MySQL | 全部在 GPU 机执行 | 第 8A 步 |
| 数据库仅内网可达 | 第 3 步在内网机执行，其他步骤在 GPU 机执行 | 第 8B 步 |

## 快速开始

服务器需已安装 Git、Python 3 和 NVIDIA 驱动。使用服务器自己的 SSH 密钥获得私有仓库读取权限后，首次执行以下命令。已有仓库可跳过克隆。

```bash
cd /data
git clone git@github.com:KcNmo/algo-xwsem.git
cd algo-xwsem
```

建议在 `tmux` 中运行长任务。任务结束后，若 `main` 工作区干净，执行 `git pull --ff-only` 获取更新。在服务器改代码前可用 `git switch -c gpu/first-run` 建分支，提交后用 `git push -u origin HEAD` 推送，推送需要仓库写权限。不要在推理过程中切换版本。

脚本只处理成片。**首次导出默认读取当前数据源和配置允许的全部有效专辑。** 若只允许部分专辑，在导出机执行 `cp -n configs/export.example.json configs/export.json`，再把本地 `configs/export.json` 的 `allowed_album_ids` 设为实际 ID 列表。文件夹权限由上游数据源限制。

### 第一次上机，配置存储

在 5090 上直接执行，**无需构建镜像、下载模型或连接数据库**。已完成新版 `setup` 可跳过 `setup-storage`。

```bash
cd /data/algo-xwsem
bash tools/run_phase1.sh setup-storage
```

使用前核对 [storage.example.json](../configs/storage.example.json) 的地域、桶名和写入目录。原片读取与 DMP 写入分别验收，前者需要已有成片清单，后者只用合成文件。

| 用途 | 默认配置 | 环境变量覆盖 |
|---|---|---|
| 原片只读 | `zyb-toufang-1253445850`，`ap-beijing` | `XWSEM_COS_BUCKET`、`XWSEM_COS_REGION` |
| 原片下载方式 | `cos.downloadMode=sdk` | `XWSEM_COS_DOWNLOAD_MODE`，可选 `sdk` 或 `public` |
| 额外可信来源 | `cos.origins` | `XWSEM_COS_ORIGINS`，多个来源以逗号分隔 |
| DMP 私有读写 | `zyb-toufang-dmp-1253445850`，`ap-beijing` | `XWSEM_OUTPUT_BUCKET`、`XWSEM_OUTPUT_REGION` |
| DMP 目录 | `xwsem/phase1` | `XWSEM_OUTPUT_PREFIX` |
| ZOS 逻辑桶 | `zyb-toufang-dmp` | `XWSEM_ZOS_BUCKET` |
| ZOS 边车套接字 | `/usr/local/var/run/zos.sock` | `XWSEM_ZOS_SOCKET` |
| DMP 桶专用代理、非集群代理 | 默认均为空 | `XWSEM_ZOS_ADDR`、`XWSEM_ZOS_LOCAL_PROXY` |
| 验收方式 | `cos+zos`，两条下载路径都需通过 | `XWSEM_READBACK` |

**凭证按组选择。** 推荐使用环境变量或凭证管理工具。每组同时提供 ID 和密钥，临时凭证再加令牌。组内只要填写一项就不会从其他来源拼接缺失字段。

| 访问目标 | 第一选择 | 第二选择 |
|---|---|---|
| 原片 SDK | `XWSEM_COS_SECRET_ID`、`XWSEM_COS_SECRET_KEY`、`XWSEM_COS_TOKEN` | 本地配置 `cos.secretId`、`cos.secretKey`、`cos.token` |
| DMP 写入和 COS 回读 | `XWSEM_OUTPUT_SECRET_ID`、`XWSEM_OUTPUT_SECRET_KEY`、`XWSEM_OUTPUT_TOKEN` | 本地配置 `output.secretId`、`output.secretKey`、`output.token` |

只有 DMP 两种凭证均未设置时，才尝试使用原片账户。此时该账户也要拥有 DMP 授权。脚本在交互终端只会提示输入缺少的整组凭证，输入仅在当次命令有效。

如需在服务器用 JSON 管理凭证，首次从模板创建私有副本，编辑副本中的对应字段。程序优先读取 `XWSEM_STORAGE_CONFIG` 指定的文件，其次读取 Git 忽略的 `configs/storage.json`，缺省使用示例配置。不要在仓库模板中填写密钥，模板会随项目打包。

```bash
umask 077
cp -n configs/storage.example.json configs/storage.json
chmod 600 configs/storage.json
```

### 检查原片能否免密读取

先完成第 3 步，确保 GPU 机已有 `data/history.jsonl`。以下命令只读取清单中的一条成片，使用选定方式下载到临时目录，计算 SHA-256，核对清单提供的大小及有效 MD5，随后清理文件。可追加 `--query-id 实际成片ID` 指定素材。

```bash
# 显式测试公开读取，不会发送原片 SecretId、SecretKey 或 Token
bash tools/run_phase1.sh source-check --public-media

# 按默认配置使用签名 SDK 读取，适用于私有原片或公开测试返回 403 的情况
bash tools/run_phase1.sh source-check
```

成功时 `work/logs/source-check.log` 会记录 `ok=true`、读取方式、素材 ID、字节数、摘要及清单是否带有 ASR。脚本不会输出 ASR 正文。验证一条成功只说明该对象可读。同批存在混合权限时优先用 SDK。

- `algo-xwrepair` 会直接读取上游提供的可信 URL，只有对象 Key 时使用 SDK 签名。本项目的 `file_pid` 通常是对象 Key，默认走 SDK。ZOS 的 `isPublic=true` 不保证所有对象都能匿名下载。
- 显式选择 `--public-media` 时，只有 `zos.buckets` 中对应原片逻辑桶标记为 `isPublic=true` 才可尝试公开读取。Key 默认拼成桶的 HTTPS URL。如清单提供完整无签名 URL，必须精确匹配默认 HTTPS 来源或 `cos.origins`。拒绝重定向、含凭证或查询串的 URL。不要将签名 URL 放入清单。
- 公开模式通过后，可运行 `bash tools/run_phase1.sh all --preexported --public-media --publish`。续跑、每日更新或分机同步继续加 `--public-media`，或在本地配置设 `cos.downloadMode=public`。公开读取失败时不会自动切换身份。DMP 上传仍需写入凭证。
- ASR 文本由 MySQL 的 `asr_result` 字段随清单导出。可用时直接复用，缺失或校验不通过时从有声原片提取音频并在本地转写。读取已有 ASR 不会额外访问 COS。

### 验收 DMP 私有上传和 ZOS 回读

```bash
bash tools/run_phase1.sh storage-check
```

按照 `algo-xwrepair` 的顺序选择 ZOS 路由。先检查 `zos.buckets` 中 **DMP 对应行**的 `addr`，原片桶的设置不会覆盖 DMP。没有专用地址且 `ZYB_CLUSTER_TYPE` 非空时使用 Unix 套接字。脚本默认设置 `ZYB_CLUSTER_TYPE=docker`，服务和套接字由平台提供。若平台指定使用非集群代理，填写 `zos.localProxy` 后运行 `ZYB_CLUSTER_TYPE='' bash tools/run_phase1.sh storage-check`。连接失败不会自动切换代理。

在 `zos.client` 中配置连接超时 `connectTimeout`、请求超时 `timeout` 和连接重试次数 `retry`。默认分别为 500 毫秒、360 秒、1 次。结果中的 `proxySource` 标明 `bucket.addr`、`sidecar` 或 `localProxy`。

验收在 `xwsem/phase1/_checks/<随机ID>/` 下写入合成的 `facts.jsonl` 和 `video.npy`，不使用真实素材。每个对象先由 COS SDK 以私有权限上传，再分别经 COS 和 ZOS 完整下载并比对字节数、SHA-256。测试对象保留在私有桶，可按公司规则为 `_checks/` 设置生命周期。

**通过标准**为命令退出码 0，终端显示“验收通过”，`work/storage-check/<随机ID>/result.json` 中 `ok=true`、`readback="cos+zos"`，两个对象的 `cos` 和 `zos` 均为 `verified`。日志位于 `work/logs/storage-check.log`。

| 失败阶段 | 排查方法 |
|---|---|
| COS PUT | 核对 DMP 地域、凭证有效期、目录写入权限及私有 ACL 设置权限 |
| COS GET | 检查同一对象的下载权限。上传成功后仍需通过真实下载 |
| ZOS 找不到套接字 | 执行 `test -S /usr/local/var/run/zos.sock && echo OK`，核对平台边车、共享目录和访问权限 |
| ZOS HTTP 244 | 边车未找到对象。核对逻辑桶、所属环境、对象路径和 `devPrefix`。与 xwmis 约定一致，`RUN_ENV=prod` 或 `tips` 时不传开发前缀 |
| SHA-256 不一致 | 停止发布，核对本地版本和远端同名对象。脚本禁止覆盖已有对象 |

如果 5090 暂时没有 ZOS 边车，可执行 `bash tools/run_phase1.sh storage-check --cos-only` 单独验证 COS。此结果只证明 COS 可读写。平台提供边车后重新执行默认验收。

### 归档真实素材库

以下命令按当前进度选用。首次建库、续跑和每日同步都要显式加 `--publish` 才会归档。仅验证过 COS 且计划只用 COS 时，再加 `--cos-only`。默认双通道校验不会在 ZOS 失败后自动降级。

```bash
# 首次同机执行，内网已导出清单的 GPU 机另加 --preexported
bash tools/run_phase1.sh all --publish

# 首次流程中断后重试
bash tools/run_phase1.sh resume --publish

# 已有 work/base 时补传并重新核验所有引用文件，无需再次推理
bash tools/run_phase1.sh publish

# 每日增量，分机模式在 sync --batch 命令末尾加 --publish
bash tools/run_phase1.sh daily --publish
```

归档目录为 `xwsem/phase1/library/`，包含快照的 `facts.jsonl`、`metadata.jsonl`、各路 `.npy`、校验清单及当前索引。原视频、原始导出、缓存和业务报告留在本地。首次会上传所有被引用的分片，后续相同目标和回读方式的增量只上传新增快照及新索引。双通道校验会额外读取两遍本批上传文件，请预留带宽和时间。

每次写入都做完整回读，最后核对 `library/index/<index_id>/sync.json`。查看 `work/logs/publish.log` 或 `work/logs/sync.log` 中的 `bucket`、`key`、`verified`（对象数）和 `readback`，以及 `work/base/state/sync.json` 中的 `archive`、`archive_readback`。失败时本地同步进度不前移。修复后重试同一命令，已有对象须与本地一致才会复用。

### 同机一键执行

在已获准访问 MySQL 和 COS 的服务器上运行。缺少系统依赖时才加 `--install-system`，它会调用 apt 安装 FFmpeg、tmux 和 python3-venv。脚本自动准备项目虚拟环境，无需手动激活。

```bash
cd /data/algo-xwsem
bash tools/run_phase1.sh all --install-system
```

已有系统依赖时运行 `bash tools/run_phase1.sh all` 即可。脚本依次准备环境、下载并检查模型、导出并校验清单、试跑 16 条、处理全部成片、建库并生成**一条成片对历史库的报告**。试跑校验通过就自动进入全量。首份报告路径会打印到终端和 `work/logs/phase1.log`。

交互执行时缺少凭证会提示输入。无人值守运行请提前配置 `XWSEM_DB_PASSWORD` 和所需存储凭证。不要在命令参数中写密码或密钥。

### 分阶段执行与续跑

以下命令按需选择。首次上机建议先停在试跑，查看第 5 步的结果后再继续。

```bash
# 从准备环境开始，完成试跑即停止
bash tools/run_phase1.sh all --to smoke

# 从全量向量化继续，直到生成报告
bash tools/run_phase1.sh resume --from full

# 首次建库流程中断后，自动识别已有进度
bash tools/run_phase1.sh resume

# 只读查询进度，可在另一个终端执行
bash tools/run_phase1.sh status
```

阶段顺序为 `setup → models → export → check → smoke → full → init → report`。每个名称都能单独执行，例如 `bash tools/run_phase1.sh full`。也可用 `--from full --to init` 指定闭区间。独立阶段需要已有上游产物。

- `resume` 专用于首次流程，默认从已有试跑、全量任务或已提交的全量快照接续。没有推理记录时从环境准备开始。传入起止阶段后按指定范围运行。
- 续跑时保留原始清单、摘要、权重、配置及 `work/`。有已完成分片就校验复用，失败分片重试。数据库导出中断时重新生成一致性快照。清单和摘要只剩一个或校验失败时，程序会停止，请恢复同批文件。
- 模型已离线搬运时加 `--offline-models`。使用本地原片镜像时加 `--local-media /mnt/video-root`。续跑时继续传入相同选项，过期凭证需重新注入。
- 建库成功后重复执行会保留当前增量进度。默认取当前有效库第一条成片，指定素材可运行 `bash tools/run_phase1.sh report --query-id 956012340000000001`，替换为实际 ID。相同索引、素材和报告配置会复用校验通过的报告。
- `work/logs/phase1.log` 记录阶段进度，`smoke.log` 和 `full.log` 记录推理输出。脚本失败时返回非零退出码。相同目录一次只允许一个脚本作业。

同机每天执行一次以下命令。失败后重试同一命令，调度方式见[每日同步手册](phase1-daily-sync.md)。

```bash
bash tools/run_phase1.sh daily
```

### 分机执行

内网机首次执行以下两条命令。把 `data/history.jsonl` 与 `data/history.summary.json` 一起传到 GPU 机同目录。

```bash
bash tools/run_phase1.sh setup-export
bash tools/run_phase1.sh export
```

GPU 机使用已传入的清单。加上 `--preexported` 后，缺文件会直接报错，GPU 机不会连接 MySQL。

```bash
bash tools/run_phase1.sh all --preexported
```

每日同步前，将 GPU 机最新的 `work/base/state/sync.json` 回传到内网机的 `data/state/sync.json`。在内网机运行 `bash tools/run_phase1.sh export-daily`。按输出提示传输同批次的两个文件，在 GPU 机执行打印出的 `bash tools/run_phase1.sh sync --batch 批次名`。失败时重试原批次，成功后回传新状态。文件传输沿用公司批准的渠道，脚本不自动跨机传输。

---

## 手动执行

## 1. 准备 GPU 机

安装系统依赖，启动独立终端会话。已有依赖可跳过安装，使用 root 时可省略 `sudo`。

```bash
sudo apt-get update
sudo apt-get install -y ffmpeg tmux python3-venv
tmux new -s xwsem
```

在新会话中执行后续命令。确认可见 0～7 共八张卡，磁盘能容纳权重、临时视频、缓存和两份完整快照。

```bash
cd /data/algo-xwsem
umask 077
mkdir -p data/daily work/logs weights
nvidia-smi --query-gpu=index,name,memory.free,driver_version --format=csv
df -h .
df -i .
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
uv venv --python 3.12
source .venv/bin/activate
uv pip install torch==2.9.1 torchvision==0.24.1 torchaudio==2.9.1 \
  --index-url https://download.pytorch.org/whl/cu128
uv pip install -e '.[gpu,cos,export]'
uv pip check
```

按 `Ctrl+B` 再按 `D` 可离开会话并保留任务。重新登录后执行 `tmux attach -t xwsem`。若另开 Bash，先回到项目目录，执行 `source .venv/bin/activate` 和 `umask 077`，再按需重新注入凭证。

## 2. 下载模型并检查八卡

```bash
python tools/stage_models.py
xwsem doctor
```

若 GPU 机无法访问 Hugging Face，可直接在 GPU 机加 `--source modelscope` 运行同一下载脚本（需 git-lfs，国内 CDN 实测 30~60 MB/s）；或先在可下载模型的机器上安装 `huggingface-hub>=0.34,<1` 运行下载脚本，将完整的 `weights/` 目录连同 `revisions.json` 复制到 GPU 机，再运行 `xwsem doctor`。

| GPU 编号 | 模型 | 任务 |
|---|---|---|
| 0～4 | Qwen3-VL-8B-Instruct | 视频内容理解 |
| 5～6 | Qwen3-VL-Embedding-2B | 视频与文本向量化 |
| 7 | Qwen3-ASR-1.7B | 补充语音转写 |

默认分配见 [推理配置](../configs/inference.json)。`doctor` 检查权重文件和八卡 BF16 运算，实际模型加载与推理在第 5 步验证。

## 3. 导出历史成片清单

在能访问 MySQL 的授权机器上操作。**同机运行跳过下方内网机安装命令。** 分机运行时，内网机需有同版本代码和 `uv`，首次执行以下命令。

```bash
cd /data/algo-xwsem
umask 077
mkdir -p data/state data/daily
uv venv --python 3.12
source .venv/bin/activate
uv pip install -e '.[export]'
```

[导出配置](../configs/export.example.json) 已填主机、端口、库名和只读账号。在导出机输入密码，分机时数据库密码只留在内网机。

```bash
{
  read -rsp 'MySQL 密码 ' XWSEM_DB_PASSWORD
  echo
  export XWSEM_DB_PASSWORD
}
```

检查全量和增量所需字段，预估成片数量。仅在有权访问当前数据源全部目标专辑时使用 `--all-albums`。如需限定范围，将本节和第 8B 步的 `--all-albums` 统一替换为 `--albums 12 13`，并填入实际专辑 ID。

```bash
python tools/export_snapshot.py --check-db --kind finished --incremental
python tools/export_snapshot.py --all-albums --kind finished --dry-run
```

确认数量与授权范围后正式导出一次。

```bash
python tools/export_snapshot.py --all-albums --kind finished \
  --output data/history.jsonl
```

**保留同一次导出的两个文件。** 分机时将两者原样传到 GPU 机项目的 `data/` 目录。

- `history.jsonl` 保存素材清单和 COS 对象路径。
- `history.summary.json` 保存行数、校验值和导出截止时间。建库和衔接增量都依赖它。

## 4. 在 GPU 机检查清单并配置 COS

以下步骤回到 GPU 机项目根目录执行。先核对清单与摘要，确认 `total` 大于零，`missing_key` 为零或未出现。

```bash
python - <<'PY' && xwsem inspect data/history.jsonl
import hashlib, json
from pathlib import Path

summary = json.loads(Path("data/history.summary.json").read_text())
with open("data/history.jsonl", "rb") as f:
    if hashlib.file_digest(f, "sha256").hexdigest() != summary["sha256"]:
        raise SystemExit("清单校验失败，请重新传输同一批次的两个文件")
print("清单校验通过，导出行数", summary["rows_written"])
PY
```

使用原片桶的临时只读凭证。已设置环境变量、本地配置或使用公开读取时跳过此段。原片桶和地域默认读取 [storage.example.json](../configs/storage.example.json)。手动调用底层命令走边车时，在同一终端执行 `export ZYB_CLUSTER_TYPE=docker`。手动使用公开读取时设置 `export XWSEM_COS_DOWNLOAD_MODE=public`。

```bash
{
  read -rsp 'COS SecretId ' XWSEM_COS_SECRET_ID
  echo
  read -rsp 'COS SecretKey ' XWSEM_COS_SECRET_KEY
  echo
  read -rsp 'COS 临时 Token ' XWSEM_COS_TOKEN
  echo
  export XWSEM_COS_SECRET_ID XWSEM_COS_SECRET_KEY XWSEM_COS_TOKEN
}
```

## 5. 先试跑 16 条

```bash
head -n 16 data/history.jsonl > data/smoke.jsonl
xwsem run --input data/smoke.jsonl --work work/smoke --cache work/cache &&
  xwsem verify --work work/smoke
```

校验通过后，抽查第一条内容理解和各路向量文件。

```bash
head -n 1 work/smoke/snapshot/part-000000/facts.jsonl | python -m json.tool
ls -lh work/smoke/snapshot/part-000000/*.npy
```

检查 `fields`、`script`、`asr_origin` 与原片是否相符。若样本都复用了已有口播，建议另选一条需要补转写的有声素材验证 ASR。出现失败先检查 `work/smoke/snapshot/part-000000/failures.jsonl`。

## 6. 全量向量化并建库

在 `tmux` 中执行。与试跑共享缓存，日志追加到 `work/logs/full.log`。

```bash
set -o pipefail
PYTHONUNBUFFERED=1 xwsem run --input data/history.jsonl \
  --config configs/inference.json --work work/full --cache work/cache \
  2>&1 | tee -a work/logs/full.log &&
  xwsem verify --work work/full
```

可在另一终端进入项目目录，用 `tail -f work/logs/full.log` 查看进度，用 `watch -n 2 nvidia-smi` 查看显存与利用率。

**中断或失败时**，查看 `work/full/snapshot/part-*/failures.jsonl`。临时凭证过期就重新执行第 4 步的凭证命令。修复后保持清单、代码、配置、权重和工作目录不变，重跑上方全量命令。已完成分片会复用，无需再次导出。

**全量校验成功后只建库一次。** 该操作会复制一份完整快照到 `work/base/`。

```bash
xwsem init-library --work work/full \
  --summary data/history.summary.json --library work/base &&
  xwsem verify-library --library work/base
```

保留整个 `work/base/`，其中的 `state/sync.json` 记录上次成功同步的位置。首次增量从全量导出截止时间衔接，覆盖推理期间发生的变更。

## 7. 生成第一份重复度报告

建库完成后，显式选择一条成片与库内其他素材比较。以下命令取清单第一条，复用已有向量在 CPU 上评测，并排除素材自身。也可将 `QID` 改为其他已入库成片 ID。

```bash
QID=$(python -c 'import json; print(json.loads(open("data/history.jsonl").readline())["asset_id"])')
REPORT="work/reports/check-$(date +%Y%m%d-%H%M%S)"
xwsem evaluate --history work/base --queries work/base \
  --query-id "$QID" --output "$REPORT" &&
  ls -lh "$REPORT"
```

每次评测使用新目录。将目录里的 **`business_report.html`** 下载到本地用浏览器打开。`business_summary.csv` 用于业务汇总，`details.jsonl` 用于核对技术明细。默认阈值仍需用真实样本校准。

## 8. 每日增量更新

按部署方式选择 A 或 B，每次命令执行一个批次。首次建库后即可执行一轮，补齐全量推理期间的变更。新登录时在各自机器上执行下方命令，并按第 3、4 步为导出机和 GPU 机分别配置有效凭证。

```bash
cd /data/algo-xwsem
source .venv/bin/activate
umask 077
```

### 8A. 同机运行

GPU 机能访问 MySQL 和 COS 时，每天在项目根目录执行以下命令。脚本自动沿用建库时的专辑范围和素材类型。

```bash
python tools/daily_sync.py --library work/base --cache work/cache --compare-daily
```

### 8B. 内网导出，GPU 机同步

1. 将 GPU 机最新的 `work/base/state/sync.json` 复制到内网机的 `data/state/sync.json`。
2. 在内网机执行下方命令，记下输出的批次名。

```bash
batch=$(date +%Y%m%d-%H%M%S)
python tools/export_snapshot.py --all-albums --kind finished \
  --incremental --state data/state/sync.json \
  --output "data/daily/${batch}.jsonl" &&
  echo "$batch"
```

3. 将该批次的 `.jsonl` 和同名 `.summary.json` 一起传到 GPU 机的 `data/daily/`。即使清单为空也要传输并同步。
4. 在 GPU 机输入同一批次名，执行同步。

```bash
read -rp '批次名（不含扩展名） ' batch &&
  xwsem sync --input "data/daily/${batch}.jsonl" \
    --library work/base --cache work/cache --compare-daily
```

成功后将新的 `work/base/state/sync.json` 回传内网机。失败时保留原批次文件，修复后重跑相同的 `sync` 命令。

### 查看日报

当输出中的 `stats.queries` 大于零时，按 `reports` 字段给出的相对路径，在 `work/base/` 下查看两份报告。

| 报告 | 文件路径 |
|---|---|
| 新增或特征变化的成片与有效历史对比 | `work/base/reports/<index_id>/history/business_report.html` |
| 本批成片内部互评 | `work/base/reports/<index_id>/within/business_report.html` |

没有待评成片时不生成空报告。需要自动调度时，参见[每日同步与定时任务](phase1-daily-sync.md)。手动命令默认只写本地，释放实例前请确认数据盘保留策略或完成备份。COS 暂存与恢复见[八卡回填手册](phase1-backfill.md)。
