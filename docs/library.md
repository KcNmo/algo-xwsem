# xwsem 特征库与消费协议

5090 的项目工作目录是 `/data/rd/dingqingguo01/algo-xwsem`。运行数据默认放在 `/data/xwsem`，可用绝对路径 `XWSEM_DATA_ROOT` 覆盖。原片仍从原片桶按需读取。每个独立授权范围使用独立数据根目录和 DMP 前缀。

## 目录与生命周期

```text
/data/xwsem/
  exports/dt=YYYYMMDD/<batch_id>.jsonl            原始输入，仅本机
  exports/dt=YYYYMMDD/<batch_id>.summary.json     窗口、范围、条数和摘要
  library/                                        与 COS 的 xwsem/library/ 同构
    features/base/<feature_version>/<part_id>/
      metadata.jsonl                              计算时业务映射
      facts.jsonl                                 内容理解、转写及来源
      <通道>.npy                                  十路 FP16 向量，合计 1536 维
      manifest.json                               分片文件摘要、行数和版本
    catalog/<index_id>/current.jsonl              每个有效业务键一行
    catalog/<index_id>/manifest.json              目录摘要、引用分片、维度、算法版本和进度
    changes/dt=YYYYMMDD/<release_id>.jsonl        有效变化，允许空文件
    releases/dt=YYYYMMDD/<release_id>.json        本次发布及前序指针
    schemas/*.json                                消费协议
    latest.json                                   最新完整发布的入口
  exports/dt=YYYYMMDD/finished.jsonl              UDA 全量元数据，按源业务日保存
  exports/dt=YYYYMMDD/uda/                       当日差异或历史回补清单及摘要
  imports/<batch_id>.jsonl                       手动 CSV 转换的变更清单，仅本机
  imports/<batch_id>.summary.json                手动批次摘要和校验值
  state/uda-pending.json                          UDA 或 CSV 未完成作业的参数与输入标识
  state/sync.json                                 本机成功进度，分机导出时回传
  reports/dt=YYYYMMDD/                            本机报告，另发布至 COS 的 xwsem/reports/
  logs/dt=YYYYMMDD/                               按启动日记录
  weights/                                        模型权重及 revisions.json
  cache/                                          可复用的推理缓存
  tmp/                                            试跑、初始化和增量作业的断点
```

首次全量、日常增量和全量对账共用 `exports/`。数据与报告按导出截止时间的北京时间分区。重试沿用原批次及日期，允许同日多批。分片按特征组、特征版本及分片 ID 组织。分片整理沿用已提交的 `batch_id` 和导出截止时间，但会生成新的 `release_id`，因此发布与变更文件使用发布 ID 命名。

原始清单、状态、临时文件、日志、模型和推理缓存不随特征库上传。每代目录仍需写一份完整业务映射。向量只增传未归档分片。初始化和整理要预留工作快照与正式分片的空间。完成发布且验收通过后，可按运维保留策略清理已完成的临时作业、旧输入和缓存。要继续首次流程的 `resume` 必须保留首次清单、摘要及 `tmp/bootstrap`。旧分片和发布文件不能只按日期过期，先检查当前目录、在读任务、未补发的批次、消费端进度和保留期。程序不会自动删除旧代。

### UDA 覆盖进度

`progress.finished_time_range` 保留初始配置，`finished_coverage` 是已提交日期区间的并集。旧库没有该字段时采用首次范围。`uda.source` 记录最近使用的完整分区、摘要和行数，`uda.daily_dt` 记录完成每日更新的业务日。每日截止秒为该业务日的次日北京时间零点。回补发布沿用 v1 的 `incremental` 模式，在 `progress.uda.operation` 标记 `backfill`，并记录 `last_backfill`、`backfill_batches`。回补更新批次和发布 ID，保持每日截止秒不变，因此按发布链消费，不根据截止时间去重。

### CSV 导入与每日进度

[CSV 导入](phase1-csv-import.md)首次建库用 v1 的 `export` 发布模式，后续追加用 `incremental`。只导过 CSV 时，`progress.last_success_s` 和发布清单的 `cutoff_s` 都为 `0`，表示每日同步尚未开始。此时发布目录使用 `progress.csv.import_dt` 分区。首次导入的 `finished_coverage` 为空，清单中的成片按 `row_id` 单独维护。

`progress.csv` 保存 `import_batches`、`last_import` 和 `import_dt`。旧版 UDA 库中的导入统计仍然可读。CSV 发布可以改变索引、发布 ID 和批次 ID，保留已有的每日截止、UDA 分区和覆盖区间。MySQL 库追加 CSV 时，`progress.mysql` 保留上次同步的批次和专辑列表，避免新专辑被误判为已扫描。下游按发布链消费。

评测与特征库发布分别维护指针和重试。报告只查询同一授权域的有效历史，允许跨专辑。[报告文件和查询索引](phase1-tencent-cloud-5090.md#从-cos-按批次或素材-id-读取)不属于正式库的恢复依赖。

## 下游如何读取

默认入口为 `cos://zyb-toufang-dmp-1253445850/xwsem/library/latest.json`。使用 COS 私有读权限或对应 ZOS 逻辑桶。所有清单内的相对路径均相对于 `library/`。每次任务只获取一次最新指针，固定本轮版本。

1. 按 `latest.release` 读取发布清单，校验文件的 SHA-256 等于 `latest.release_sha256`，核对 `release_id`、`index_id`、`batch_id`。检查支持的 `schema_version`、`feature_version`、`dtype` 和 `dims`。
2. 首次导入时，读取 `catalog/<index_id>/manifest.json` 并确认 SHA-256 等于 `index_id`。按发布清单的 `catalog` 路径加载有效行，校验 `catalog_sha256` 和 `rows`。全量导入后记录当前 `release_id`，无需再应用本次变更。
3. 增量消费时，沿 `previous_release` 中的路径和摘要向前查到自己上次的发布 ID，再从旧到新处理缺少的各批。校验每批 `previous_release_id` 和 `changes_sha256`。链断开、版本不兼容或历史已清理时，从当前有效目录重新构建。不要依赖分区列表或文件名排序。
4. 以 `(scope_id, kind, album_id, asset_id)` 作为当前业务键。ID 按字符串处理。对 `upsert` 去掉 `op` 和 `change` 后覆盖整条业务映射，对 `remove` 按业务键删除。整批成功后才记录消费进度。空批也要推进。重复消费同一发布不应新增重复记录。
5. 通过 `features/base/<feature_version>/<part_id>/` 访问数据。目录清单的 `sources` 给出分片清单 SHA-256，分片清单的 `checksums` 给出各文件摘要。用零基 `pos` 读取 `facts.jsonl` 及所需矩阵的同一行，核对 `feature_id` 和 `content_id`。多个素材可共用一行。缺失向量按 `missing` 跳过，不能将填充零值当成有效向量。

| change | 消费端处理 |
|---|---|
| added | 新增业务映射，按需导入尚未加载的特征 |
| updated | 换片或有效口播等输入变化，更新特征引用 |
| metadata | 仅更新业务属性，沿用特征 |
| relocated | 整理后更新物理位置，沿用特征身份 |
| removed | 删除旧业务映射，包括撤权、对账缺失、跨专辑移动的原位置 |

`metadata.jsonl` 是分片生成时的记录，可能包含已失效行，也可能缺少后来的业务属性。查询及建索引只信任当前有效目录。共享底层分片的服务必须具备完整授权域的读取权限。撤权时及时更新下游授权与缓存，按保留规则处理历史对象。不能将过滤后的索引当作 COS 访问控制。

结构定义见 [metadata](../schemas/metadata_v1.json)、[facts](../schemas/facts_v2.json)、[catalog](../schemas/catalog_v1.json)、[changes](../schemas/changes_v1.json)、[release](../schemas/release_v1.json) 和 [understanding](../schemas/understanding_v2.json)。[内容理解 V2](understanding-v2.md) 使用 `facts_v2.json` 和 `understanding_v2.json`，旧版使用对应的 v1 文件。按每次发布的 `schemas` 取文件并校验，不要从发布协议的 `schema_version=1` 推断内容理解版本。解析 JSON Schema 时从同一目录解析相对引用。

## 一致性、迁移与恢复

同一 COS 前缀只配置一台写入机。本地加锁，发布前后核对远端前序版本。先写私有不可变对象并回读，再更新唯一可变对象 `latest.json`。全部回读成功后才更新本地发布指针和进度。若指针写入后应答丢失，重试原批次即可核验同一版本。远端已前进到另一条发布链时拒绝覆盖。COS 首次读取最新指针需要能识别对象不存在，其他错误会中止发布。

下方目录迁移仅适用于向量维度与[当前配置](../configs/embedding.json)一致的旧版 `work/base`，不会转换向量维度。迁移到新目录时仅用 CPU 读取当前有效行，保留业务版本、内容与特征 ID、同步批次和截止时间。旧目录不变，新目录从独立发布链开始。旧的 COS 前缀也保留原状。先暂停旧写入任务，再执行以下操作。

```bash
cd /data/rd/dingqingguo01/algo-xwsem
source .venv/bin/activate
export XWSEM_DATA_ROOT=/data/xwsem
xwsem migrate-library --source work/base --library "$XWSEM_DATA_ROOT/library"
xwsem verify-library --library "$XWSEM_DATA_ROOT/library"
bash tools/run_phase1.sh publish
```

新机器恢复时先将最新指针、对应发布清单、变更文件、结构定义、该代目录及其引用分片下载到空的 `/data/xwsem/library/` 并保持相对路径。只读使用无需本机状态。继续同步前执行以下命令。

```bash
xwsem restore-state --library /data/xwsem/library
xwsem verify-library --library /data/xwsem/library
```

后续二期的 SQLite、FAISS 可在 CPU 主机 `indexes/` 下从同一发布构建。三期 OceanBase 可先导入有效目录，再沿同一发布链应用变化。检索索引不属于一期发布内容。
