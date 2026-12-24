# 一期每日增量更新

如需 DMP 归档，先按[腾讯云执行手册](phase1-tencent-cloud-5090.md)完成 COS 和 ZOS 回读验收。同机运行 `bash tools/run_phase1.sh daily --publish`，分机运行 `bash tools/run_phase1.sh sync --batch 批次名 --publish`。若本批已在本地提交且未归档，直接用 `bash tools/run_phase1.sh publish` 补传当前库。脚本默认设置 `ZYB_CLUSTER_TYPE=docker`。手动运行或使用 Cron 时，按实际路由注入集群变量、存储凭证或私有配置文件路径 `XWSEM_STORAGE_CONFIG`。

沿用免密原片读取时，给 `daily` 或 `sync` 加 `--public-media`，底层命令可设置 `XWSEM_COS_DOWNLOAD_MODE=public`。此设置只影响原视频读取，DMP 写入仍使用凭证。使用 SDK 时无需该选项。

已有 100 万条历史素材，今天新增 2,000 条时，正常任务只从 COS 下载新片和需要重新核验的原片。重复度报告仍会用 CPU 读取有效历史向量。每天生成一份有效索引，历史分片保持原样。当前实现采用 JSONL、NumPy 和本地文件锁，无需数据库服务来存储特征。

## 1. 首次建立有效库

下文使用正式成片 `--kind finished`。若基础库还要包含视频物料，首次及后续导出统一使用 `--kind all`。物料参与特征存储，重复度报告只评成片。

在授权导出机安装 [导出依赖并配置凭据](phase1-export.md)。有一份完整的全量快照及其原始导出摘要时，直接从 `init-library` 开始。

```bash
umask 077
python tools/export_snapshot.py --check-db --kind finished --incremental
python tools/export_snapshot.py --all-albums --kind finished --output data/history.jsonl
```

将 `data/history.jsonl` 和 **`data/history.summary.json`** 一并送到已按[八卡手册](phase1-backfill.md)准备好的 GPU 机。工作目录和素材库分开存放。

```bash
xwsem run --input data/history.jsonl --work work/full --cache work/cache
xwsem verify --work work/full
xwsem init-library --work work/full --summary data/history.summary.json --library work/base
xwsem verify-library --library work/base
```

- `init-library` 核对导出 SHA-256、行数、专辑范围、特征版本及分片。一次性复制快照白名单文件，不复制缓存和原视频，预留一份完整快照的空间。已初始化的库不会被覆盖。
- 每个 `(scope_id, kind, album_id, asset_id)` 只保留一个当前版本。建库时若一个业务素材存在多个版本，先整理当前版本清单。模拟数据、专项任务、仅选中行的子集和未完成快照不能建库。
- 旧导出摘要缺少 `selection` 时，按原摘要的分区专辑列表建立固定范围。之后使用对应的 `--albums`，同机入口会自动沿用。缺少原摘要时需要先核对并恢复可信的导出边界，不能以建库当天时间代替。
- 首次成功时间取全量**导出**的 `cutoff_s`。即使推理耗时多天，下次仍从导出时点衔接。初次导出可使用 `--albums 12 13` 固定范围。专辑、文件夹和租户访问权限由上游落实，不同授权域分别建库。

## 2. 日常运行方式

### A. 分机运行

推荐内网导出机和腾讯云 GPU 机分离。内网机只接收上一次成功提交的 `work/base/state/sync.json`。示例把它存为 `data/state/sync.json`。不要把数据库密码或带密码的导出配置送到 GPU 机。

```bash
# 内网机
batch=$(date +%Y%m%d-%H%M%S)
python tools/export_snapshot.py --all-albums --kind finished \
  --incremental --state data/state/sync.json \
  --output "data/daily/${batch}.jsonl"
```

将本批次的 JSONL 和同名的 `.summary.json` 一起传到 GPU 机，用相同的批次名运行。文件名只用于管理，实际窗口以摘要为准。

```bash
# GPU 机，替换为实际批次名
batch=20261224-020000
xwsem sync --input "data/daily/${batch}.jsonl" \
  --library work/base --cache work/cache --compare-daily
```

成功后把新的 `work/base/state/sync.json` 回传到内网机。失败时保留原输入和摘要，修复原因后重跑同一条 `sync`。没有新素材的日子也应传输空文件及其摘要，成功后正常推进时间。不要给原 `xwsem run` 直接传包含 `op=remove` 的增量清单。

### B. 同机运行和定时调度

只适合同时获准访问数据库、视频、模型和输出目录的机器。源码目录下安装导出及所需 GPU、COS 依赖。入口自动采用已提交的授权选择和素材类型，支持 `--export-config`、`--config`、`--local-media`、`--stage-prefix` 和 `--publish-prefix`。

```bash
python tools/daily_sync.py --library work/base --cache work/cache --compare-daily
```

下面为 Linux Cron 示例。替换部署目录，在调度器中配置时区、环境变量、FFmpeg 路径和凭据。示例按机器当地时间周一到周六凌晨 2 点执行增量，周日同一时刻执行对账。每月 1 日 12 点执行整理，应与同步错峰。作业锁冲突时会退出，交由调度器重试。

```cron
0 2 * * 1-6 cd /srv/algo-xwsem && .venv/bin/python tools/daily_sync.py --library work/base --cache work/cache --compare-daily >> work/daily.log 2>&1
0 2 * * 0 cd /srv/algo-xwsem && .venv/bin/python tools/daily_sync.py --library work/base --cache work/cache --reconcile >> work/reconcile.log 2>&1
0 12 1 * * cd /srv/algo-xwsem && .venv/bin/xwsem compact --library work/base >> work/compact.log 2>&1
```

同机入口只执行一次。若上次导出成功但同步失败，下一次调用会优先重试原批次，不会重新导出并覆盖它。重试成功后可再运行一次追到当前时间。Cron 示例不会由安装程序自动注册。

## 3. 每天如何找出变化

[Q6 和 Q7](history-manifest.sql) 在同一次只读一致性事务中按专辑、素材类型计数，并按 `(change_s, row_id)` 分页。成片取创建、更新、独立音频更新时间中的最大值，物料取创建和更新时间的最大值。区间左闭右开，同秒多行由行号区分。数据库实际扫描成本取决于生产表、索引和查询计划，正式调度前建议在只读副本评估。

- 使用 `--state` 时，从上次成功截止秒向前重叠 300 秒，可用 `--overlap-s` 调整。重叠用于接收短时延迟提交和回调。同一素材在当前索引中不会重复计数。
- 也可手动传 `--start-s` 和 `--cutoff-s`，单位为 Unix 秒。手动起点默认不重叠，实际提交时起点必须等于上次成功截止秒。首次出现的专辑用状态文件增量导出或执行全量对账，以覆盖专辑内较早的素材。
- 新批次校验前序批次、范围、时间、摘要、文件、各分区行数及业务键。重复提交当前已完成批次返回 `replay=true`。过期批次、跳过时间段和范围不一致均拒绝提交。
- `op=upsert` 代表新增或更新。软删除、视频改为其他类型时导出 `op=remove`，移除行只带定位信息。专辑失效时移除该专辑所有有效行。原表同一行移动至另一个已授权专辑时移除旧位置，在新专辑独立计算。
- 数据源必须反映当前授权。权限体系变更、移出可见范围或硬删除可能不会产生时间事件，遇到这些情况应及时运行对账。主动更换库的授权选择或种类需另建库，禁止用一个小范围清单覆盖原库。

| 变化 | 处理 |
|---|---|
| 新增、换片、文件身份不确定 | 读原片并校验，按实测 SHA-256、授权域、专辑、实际复用口播和版本查旧库及缓存。未命中再推理 |
| 仅审核版本、文件夹或其他元数据变化 | 文件和实际 ASR 输入符合下述条件时只更新索引，不下载原片 |
| ASR 有效输入变化 | 重新核验视频并计算受影响的 base 结果 |
| 移除或撤权 | 从当前索引移除，不参与本次报告。保留旧快照以便运维追溯，需另行执行保留期和权限管理 |
| 修改评分或业务展示 | 使用原有 `evaluate` 或 `business` |
| 修改基础特征版本 | 有推理任务时拒绝混入不同版本。以新版本另建库 |

**跳过原片下载的前提**为同一业务素材的旧快照已经验收，新旧 COS Key、有效 32 位 MD5 和正文件大小均一致，按旧实测时长与音轨计算的口播输入及特征身份一致。如提供新内容 SHA-256，也须一致。这个优化假设 xwmis 会在换片时同步更新文件信息。它无法发现绕过 xwmis 直接覆盖 COS 且所有元数据均未变的情况。可用 `--recheck-media` 强制重新读取本批所有有效原片，必要时和 `--reconcile` 组合全面核验。MD5 或大小缺失会增加下载量。

## 4. 报告和日常验收

`sync` 输出 `last_success_s`、`batch_id`、`index_id`、有效行数 `rows` 和变更统计。未出现的计数按 0 处理。

| 计数 | 含义 |
|---|---|
| `checked_media` | 进入原片核验流程的业务行数，可能在校验或缓存命中后跳过模型 |
| `added` / `updated` | 新业务行、特征变化的已有行 |
| `metadata` / `unchanged` | 只更新元数据、无实质变化的行 |
| `verified_same` | 读原片后确认可以保留原特征的行 |
| `removed` | 从有效库移出的原有行 |
| `queries` | 本次参加评测的新增或特征变化的成片数 |

当 `queries>0` 时，命令结果中的 `reports` 给出库内相对路径。打开 `history/business_report.html` 查看与有效历史的对比。比较范围排除了已删除行、被替换的旧版本与本批待评成片。新增 ID 即使命中旧文件缓存，仍会参加评测。加上 `--compare-daily` 后，另在 `within/` 输出同批互评报告。两份报告分别统计，不应直接相加。没有待评成片时不生成空报告。

原有评测命令以及 `FeatureReader`、专项任务的 `--input` 均可直接读取库目录。评测将按命令开始时确定的索引读取有效行。以下命令在提交后复查一条当前成片，查询范围包含本批其他已入库素材。

```bash
xwsem evaluate --history work/base --queries work/base \
  --query-id 956012340000000001 --output work/reports/recheck-01
```

## 5. 储存、对账与恢复

```text
work/base/
  state/sync.json                      唯一生效指针与成功时间
  full/<摘要>/snapshot/                 基础快照或整理后的新快照
  daily/<摘要>/snapshot/                需要媒体核验的批次分片
  index/<index_id>/current.jsonl        每个当前有效素材一行，含分片路径和 pos
  index/<index_id>/manifest.json        索引校验、版本、进度、来源快照与统计
  reports/<index_id>/history/           当批成片对比历史
  reports/<index_id>/within/            可选同批互评
  inbox/<前次批次摘要>/                 同机调度的冻结输入与摘要
```

- 每次提交都会读写当前元数据索引，内存和索引盘占用随素材总数增长。正式向量和原片不会每天全量复制。对账会查询完整授权范围并根据缺失记录移除已失效素材，只有需核验的原片进入处理。大库可按授权专辑拆分。
- 分机对账使用 `--reconcile` 替换增量导出的 `--incremental`，再执行同一条 `sync`。同机用 `python tools/daily_sync.py --library work/base --reconcile`。查询针对导出时的可见状态，不支持还原任意历史时刻的权限及文件。
- `xwsem verify-library --library work/base` 用于校验当前索引、来源分片、行映射和矩阵。每月执行 `xwsem compact --library work/base --part-rows 1024`，只用 CPU 将有效记录整理成单个正式快照，不推进时间。整理后再次校验。旧代和缓存不会自动删除，清理前核对在用索引的 `sources`、其他读取任务、备份及数据保留要求。
- 写入方持有库锁。模型、分片、报告、归档或校验失败时，原 `state/sync.json` 不变。只在全部成功后原子切换。失败时查看 `daily/*/snapshot/part-*/failures.jsonl`，修复后使用相同输入重试。不要手工修改时间或索引。原片已经变更导致原批次不可恢复时，保留失败证据，从上次有效状态重新导出一批完整衔接的变化。使用同机入口时先把受影响的待处理目录移到独立故障目录。
- 可选 `--stage-prefix` 用于单个增量作业的 COS 分片暂存。底层命令加 `--publish-prefix xwsem/phase1` 启用库级备份，建议建库、同步和整理时使用同一前缀，和 [storage.example.json](../configs/storage.example.json) 的 `output.prefix` 保持一致。首次上传所有引用快照，后续相同目标及回读方式只补传新引用的快照和新索引。最后写入并下载核验 `xwsem/phase1/library/index/<index_id>/sync.json`，全部通过后本地状态才更新 `archive` 和 `archive_readback`。业务报告、缓存和输入留在本机。来源快照可能含已失效的历史行，备份仅可写入具有对应权限的私有域。
- 换机恢复时按最后成功的 `index_id` 取回该代的 `current.jsonl`、`manifest.json` 和 `sync.json`。按索引清单的 `sources` 下载相应快照，保持 `library/` 下相对路径。在新目录把提交文件放到 `state/sync.json`，执行 `verify-library` 通过后再用于下一次同步。该步骤无需重新下载原视频。

## 6. 本地验证

运行 `python -m unittest discover -s tests -v`。[每日同步测试](../tests/test_sync.py) 用 SQLite 字典游标执行导出 SQL，模型和 COS 使用替身。覆盖新增 10 条与历史 1,000 条、同秒分页、跨专辑、删除、空批、同批互评、重试和 CPU 整理。上线前在内网只读副本和腾讯云 5090 上按小专辑做一次全量及两次增量试跑，核对 MySQL 查询计划、原片读量、实际 GPU 吞吐、报告和 COS 权限。
