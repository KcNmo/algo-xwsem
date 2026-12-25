# 一期每日增量更新

5090 项目工作目录为 `/data/rd/dingqingguo01/algo-xwsem`，数据根目录默认 `/data/xwsem`。下文的相对数据路径均相对于数据根目录。首次使用先按[腾讯云执行手册](phase1-tencent-cloud-5090.md)完成环境和存储验收。已经有旧版有效库时先[迁移存量](library.md)，无需重新推理。

如果已经用 [CSV](phase1-csv-import.md) 建库，继续使用同一数据目录即可。首次接入 UDA 或 MySQL 时会扫描配置范围，复用已有特征和缓存。之后追加 CSV 保留每日截止、已覆盖日期和原来的每日数据源。

## UDA 每日更新

先将[全量 SQL](xwsem-finished-snapshot-df.spark.sql)部署为 UDA 日任务。专辑表、成片表的同日 ODS 全量分区都就绪后再导出。5090 在导出成功后执行以下命令。

```bash
cd /data/rd/dingqingguo01/algo-xwsem
export XWSEM_DATA_ROOT=/data/xwsem
./tools/5090/uda.sh update
bash tools/run_phase1.sh status
```

- 默认选北京时间昨天的已完成分区。也可用 `--dt 20261223` 指定业务日。缺失时自动经签名 COS SDK 下载到 `exports/dt=20261223/finished.jsonl`，已下载时复用同一文件。开通读取全量元数据的权限，并在上游限制授权。即使授权专辑只占一部分，原始下载仍包含分区全部行。
- 首次按 [finished_time_range](phase1-export.md#成片创建日期) 过滤，默认范围为北京时间 2026-12-09 至 2026-12-23，含首尾两天。固定截止日不会自动后移。后续每日更新维护所有已覆盖区间和手动导入的成片，不会自动纳入 2026-12-24 及以后创建的新成片。元数据完全相同的行跳过，元数据变化时按原片和 ASR 身份判断是否需要重新计算。换片、晚到转写、删除和专辑撤权均纳入维护。无需逐日补跑缺失的中间分区，只反映最新快照的当前有效状态。
- `update` 默认发布至同一个 DMP 入口，首次只建库。之后与 `daily` 一样默认评测新增和特征变化的成片并上传日报。加 `--no-report` 可跳过评测。使用 `update --reconcile` 对整个覆盖范围重新比对，包含元数据未变的记录。加 `--local-only` 仅在本机提交，之后使用 `publish` 补发。仅使用 COS 回读时加 `--cos-only`。
- 旧版 MySQL 成片库可以在原目录切换。先提交旧的待处理批次，保持专辑授权和首次范围一致，使用截止时间不早于当前库的新 UDA 分区。切换成功后仅用 UDA 维护，防止旧的限时 MySQL 对账移除回补结果。成片和物料混合库继续用原 MySQL 流程。

## 历史回补

使用 `backfill` 补齐一整段日期。若只处理指定清单，用 [CSV 手动导入](phase1-csv-import.md)。已单独导入的成片继续由全量快照维护，回补同一天时只补其余缺失记录。

与每日更新共用模型、缓存、库写锁、正式索引和发布链。不调整 `configs/export.json`，也无需为不同月份修改 UDA SQL。下面几种回补方式按需选用。

```bash
# 先估算。可下载元数据，不读取原视频，不推理或提交
./tools/5090/uda.sh backfill --days 30 --dry-run

# 从当前连续覆盖段的起始日往前补 30 个自然日
./tools/5090/uda.sh backfill --days 30

# 或指定固定闭区间。再次执行相同区间会跳过已覆盖部分
./tools/5090/uda.sh backfill --start-date 2026-09-01 --end-date 2026-09-30

# 或按自然月从近到远补完全部更早的历史
./tools/5090/uda.sh backfill --all-history

bash tools/run_phase1.sh status
```

- 每次成功执行 `--days 30` 都会继续向前推进。首次从 2026-12-09 起时，第一批为 11-09 至 12-08，第二批为 10-10 至 11-08。可先补不相邻的月份，中间的空档不会视为已完成。`--all-history` 在最早有数据的月份提交后，将更早的空白日期也纳入后续维护，以接收晚到记录。
- `--dt` 指定**读取哪天的全量快照**，创建日期决定回补哪些成片。回补依据最新仍然有效的成片记录，无法恢复已经删除的原片或已被覆盖的旧版本。预估中的 `total`、`existing`、`new`、`check_media`、`size_gib`、`duration_hours` 统计请求范围，`pending` 只统计尚未覆盖部分。
- 回补仅追加缺失区间，默认逐批发布，可加 `--local-only`。已覆盖记录的更新和移除交给每日任务。每批成功才扩展 `finished_coverage`，每日截止时间 `last_success_s` 保持不变。已成功的月份无需重算。失败时查看 `status` 并重试原命令，程序从 `state/uda-pending.json` 恢复原业务日和批次，在同一作业目录复用完成的分片。
- 同日分区内容变更、旧分区、缺片、重复主键和版本回退都会停止提交。授权清单相比上次缩量超过 10%，或日常更新将移除超过当前库 10% 的成片时，先核实上游授权、分区和实际删除情况。确认确有这些变化后，在原命令上显式加 `--dt YYYYMMDD --allow-shrink`。该选项不放宽完整性和版本检查。

### 调度示例

按北京时间在 UDA 分区就绪后安排任务。以下示例假设 02:00 前已完成导出。脚本不自动安装定时任务，需配置运行账号的环境和凭证。

```cron
0 2 * * 1-6 cd /data/rd/dingqingguo01/algo-xwsem && ./tools/5090/uda.sh update
0 2 * * 0 cd /data/rd/dingqingguo01/algo-xwsem && ./tools/5090/uda.sh update --reconcile
```

## 旧版 MySQL 导出和交接

未切换 UDA 的库可直接执行 `./tools/5090/mysql.sh update` 或 `./tools/5090/mysql.sh daily --publish`。以下流程仅用于旧数据源。

数据库仅内网可达时在内网导出机运行以下命令。可为该机器单独设置 `XWSEM_DATA_ROOT`。数据库私有配置留在导出机。**5090 已通过 CSV 建库时，内网机只需执行 `setup-export`，跳过首次全量导出与 `update --preexported`，直接从回传 `state/sync.json` 开始。**

```bash
./tools/5090/mysql.sh setup-export
./tools/5090/mysql.sh export
```

把同一批的 `exports/dt=YYYYMMDD/<batch_id>.jsonl` 和同名 `.summary.json` 原样传到 5090。保留分区和文件名，先传清单再传摘要。仅在 5090 首次建库时执行以下命令。

```bash
cd /data/rd/dingqingguo01/algo-xwsem
./tools/5090/mysql.sh update --preexported
```

首次和每次增量成功后，将 5090 的 `state/sync.json` 回传给内网机的同名位置。内网执行 `./tools/5090/mysql.sh export-daily`，完整对账时加 `--reconcile`。仍然交接同一分区中的两个文件，即使清单为空也要交接。5090 按输出的批次 ID 运行以下命令。

```bash
read -rp '本次导出批次 ID ' batch
./tools/5090/mysql.sh sync --batch "$batch"
```

默认同时生成日报，加 `--no-report` 跳过。两个机器都使用同一套发布格式。不要把含删除事件的增量清单交给普通 `xwsem run`。首次使用底层命令建立成片和物料混合库时，后续导出维持相同种类和授权选择。只有成片参加重复度评测。

### MySQL 变更窗口

成片先按[固定创建日期](phase1-export.md#成片创建日期)筛选，再检查变更时间。结束日期之后发生的换片、ASR 更新和删除继续同步，只要原成片创建日期在范围内。调整 `--start-s`、`--cutoff-s` 或重叠秒数不会改变库的日期设置。批次摘要、`state/sync.json` 和发布清单的 `progress` 保留 `finished_time_range`。重试和对账须沿用原范围，配置变更时会停止，旧库与进度保留。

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

## 报告和日常验收

`sync` 输出 `last_success_s`、`batch_id`、`index_id`、有效行数 `rows` 和变更统计。未出现的计数按 0 处理。

| 计数 | 含义 |
|---|---|
| `checked_media` | 进入原片核验流程的业务行数，可能在校验或缓存命中后跳过模型 |
| `added` / `updated` | 新业务行、特征变化的已有行 |
| `metadata` / `unchanged` | 只更新元数据、无实质变化的行 |
| `verified_same` | 读原片后确认可以保留原特征的行 |
| `removed` | 从有效库移出的原有行 |
| `queries` | 本次参加评测的新增或特征变化的成片数 |

启用评测且 `queries>0` 时，命令结果中的 `reports` 给出本机绝对路径。打开 `history/business_report.html` 查看与有效历史的对比。比较范围排除了已删除行、被替换的旧版本与本批待评成片。新增 ID 即使命中旧文件缓存，仍会参加评测。只与同授权域历史库比较，覆盖域内所有已授权专辑。按[报告发布流程](phase1-tencent-cloud-5090.md#从-cos-按批次或素材-id-读取)独立上传报告。没有待评成片时不生成空报告。

原有评测命令以及 `FeatureReader`、专项任务的 `--input` 均可直接读取库目录。评测将按命令开始时确定的索引读取有效行。以下命令在提交后复查一条当前成片，查询范围包含本批其他已入库素材。

```bash
xwsem evaluate --history /data/xwsem/library --queries /data/xwsem/library \
  --query-id 956012340000000001 --output "/data/xwsem/reports/dt=$(TZ=Asia/Shanghai date +%Y%m%d)/recheck-01"
```

## 5. 存储、整理与恢复

```bash
cd /data/rd/dingqingguo01/algo-xwsem
source .venv/bin/activate
xwsem verify-library --library /data/xwsem/library
# 按需整理，使用与日常发布一致的前缀及回读方式
ZYB_CLUSTER_TYPE=docker xwsem compact --library /data/xwsem/library --part-rows 1024 --publish-prefix xwsem
```

整理只读取有效特征，由 CPU 合并分片。保留最后成功导出时间和批次，发布新的目录和位置变更。旧代、缓存及已完成的工作快照不会自动删除。COS 发布失败重试原批次，已在本地提交的批次可用 `bash tools/run_phase1.sh publish` 补发。详见[目录管理、数据消费和恢复说明](library.md)。

## 6. 本地验证

运行 `python -m unittest discover -s tests -v`。[每日同步测试](../tests/test_sync.py) 用 SQLite 字典游标执行导出 SQL，模型和 COS 使用替身。覆盖新增 10 条与历史 1,000 条、同秒分页、跨专辑、删除、空批、排除同批、重试和 CPU 整理。上线前在内网只读副本和腾讯云 5090 上按小专辑做一次全量及两次增量试跑，核对 MySQL 查询计划、原片读量、实际 GPU 吞吐、报告和 COS 权限。
