# 一期特征组、独立版本与按需回填

> 5090 项目工作目录为 `/data/rd/dingqingguo01/algo-xwsem`，运行数据默认写入 `/data/xwsem`。生产批次请使用[统一入口](phase1-tencent-cloud-5090.md)及[正式库目录](library.md)。下文 `data/` 和 `work/` 是手动指定的独立作业示例，不能直接作为一键流程的分区批次。

默认任务名为 `base`，[内容理解 V2](understanding-v2.md) 产出七组 26 个字段、口播、可用分句时间和 10 路向量。新增的 `general`、`education` 可作为专项输入。首轮全量仍按[八卡手册](phase1-backfill.md)执行。新增能力用于后续单独提取专项特征。本次没有增加媒体审核字段、风险分或专项业务模型。

## 1. 先选输入和产出范围

日常 xwmis 变更优先用[每日同步](phase1-daily-sync.md)维护有效库，以下 `plan` 和 `run` 用于独立快照回填。已初始化的库目录也可作为 base 输入和 `FeatureReader` 的基础数据来源。

| 目的 | `--input` | `--existing` | 运行方式 |
|---|---|---|---|
| 首次全量 | 授权 JSONL | 省略 | 直接 `run` |
| 新一次导出含新增、换片或下架 | 新的完整授权 JSONL | 已提交的同组旧快照 | `plan --mode all` 后 `run --plan` |
| 从已冻结的 base 补专项 | 完整的 base 工作目录或其 snapshot 目录 | 同组已提交快照，首次可省略 | `missing` 或 `all` |
| 改专项版本或依赖值 | 目标 base 快照 | 专项旧快照 | `stale`，有新增时用 `all` |
| 原地恢复同一作业 | 原输入 | 沿用原参数 | 原命令、原工作目录，成功分片直接复用 |
| 在新目录只重试已登记的失败 | 同一冻结输入 | 未完成的工作目录 | `failed`，需要保留原工作目录中的 run.json 和分片 |

**正式库输入包含全部已回补成片。** `plan` 和 `run` 直接使用正式库的当前有效索引。普通 JSONL 和独立快照仍取输入与[创建日期设置](phase1-export.md#成片创建日期)的交集。范围外的成片在读取原视频前跳过，计划结果的 `skipped_by_date` 给出数量。执行计划或断点续跑时沿用相同来源和范围。

默认生成目标范围内的完整独立快照，把有效旧行复制到新分片，合入本次结果，按本次输入更新别名和业务元数据。旧快照保持只读。旧库里有而新清单没有的记录不会被带入。仅传 10 条增量清单就只会得到这 10 条。如需一份 1,010 条的新全量，请提供覆盖 1,010 条的目标输入，保留足够的磁盘空间。

- 已校验的 base 快照提供实际读取原片得到的 SHA-256 和口播。旧组的版本、授权域、专辑、内容及声明的上游输入全部一致时，直接读已有结果，跳过原片和 GPU。需要新推理时再读原片，并核对 SHA-256。专项即使只需一个新字段，也可能仍需全量读取视频。
- 原始 JSONL 中只有路径、业务版本或 MD5 时无法确认 COS 对象字节未变。命中同业务版本的行进入 `reverify`，重新读原片并探测，再按计算出的特征身份复用旧结果。自行提供的 `content_id` 只用作预期值。即使本地缓存缺失，校验后也能复用旧快照中的匹配特征。换片后更改合法 MD5、大小等信息应通过重新导出完成。
- 同一冻结作业的 `failed` 恢复可复用已验收的成功行。更换输入或需要重新确认线上对象时，用新清单和 `all`。没有开始处理的行属 `missing`。
- 上游负责授权和最新的撤权信息。按授权域分开保存清单、计划、缓存和快照，避免把删除记录、撤权记录和超出权限的专辑带到 GPU 机。计划含业务 ID，无媒体路径和口播正文。

## 2. 生成并执行计划

从项目根目录执行。以下示例使用已存在的 `work/full` 和重新导出的全量清单。每次使用新的计划文件名和工作目录。指定 `--existing` 时，`plan` 和 `run` 两次都传入相同的基线。

```bash
xwsem plan --feature base --input data/history-next.jsonl \
  --existing work/full --mode all --output work/plans/base-next.jsonl
head -n 3 work/plans/base-next.jsonl
xwsem run --feature base --input data/history-next.jsonl \
  --existing work/full --plan work/plans/base-next.jsonl \
  --work work/full-next --cache work/cache
xwsem verify --work work/full-next
```

计划阶段需要可读取的本地模型文件，用于计算权重摘要。无需加载 GPU、下载原片、访问 COS 或数据库。可用 `--feature-version` 传入预期摘要，防止选错模型或任务配置。执行时按同一组输入和参数重建计划并对比 SHA-256，拒绝误改计划、过期基线和变化的特征版本。更换推理配置时，两条命令都传对应的 `--config`。

首行固定目标组、特征版本、输入与基线摘要、模式和筛选条件，之后每行对应目标范围的一个业务版本。命令输出 `states` 和 `actions` 计数。每行只有一个状态。

| `state` | 含义 | 会选中该行的 `--mode` |
|---|---|---|
| `ready` | 已确认相同特征，可直接复用 | 无，默认按 `reuse` 带入 |
| `missing` | 没有可复用记录 | `missing`、`all` |
| `stale` | 任务版本或实际依赖字段变化 | `stale`、`all` |
| `content_changed` | 同一业务版本的内容摘要已变 | `stale`、`all` |
| `reverify` | 原始清单无法证明与旧结果同源 | `missing`、`stale`、`all` |
| `failed` | 失败分片中有已登记的失败记录 | `failed`、`all` |

`selected=true` 对应 `compute`，表示需要处理，实际可能在校验或缓存命中后省去推理。若同时有缺失和过期行，只选择一种模式会出现 `blocked`。默认拒绝把未覆盖范围发布为完整结果。可改为 `all`，或显式用 `--selected-only` 仅输出本次选中行的独立子集，未选行显示 `skip`。子集为空时无需运行。另可用可重复的 `--album-id`、`--asset-id` 或每行一个 ID 的 `--asset-list` 缩小目标范围。素材 ID 取并集，再与专辑条件取交集。不同授权域应使用各自的清单。

```bash
xwsem plan --input data/history-next.jsonl --existing work/full-next \
  --mode failed --output work/plans/retry.jsonl
xwsem run --input data/history-next.jsonl --existing work/full-next \
  --plan work/plans/retry.jsonl --work work/retry --cache work/cache
```

上例用于 `work/full-next` 有分片失败且未提交根清单的情形。如果原任务整片失败后提前退出，未尝试的后续行用 `all` 覆盖，或原目录续跑。

## 3. 以后如何增加一个专项

[基础任务声明](../configs/features/base.json)保留原有处理逻辑。系统只执行内置引擎，不加载用户代码。专项用单独 JSON 文件传给 `--feature`，同一个组的不同版本放在不同工作目录。以下为演示字段结构的测试示例，未作为业务任务启用。

```json
{
  "feature_group": "fixture",
  "schema_version": 1,
  "engine": "vl",
  "revision": "test-v1",
  "inputs": ["script", "fields.marketing.product"],
  "prompt": "请结合视频和提供的字段，只返回 JSON 对象，唯一键 label，值为简短字符串。",
  "retry_prompt": "检查唯一键 label 和字符串类型。",
  "schema": {
    "type": "object",
    "properties": {"label": {"type": "string"}},
    "required": ["label"],
    "additionalProperties": false
  }
}
```

| `engine` | 任务能力 | 配置约束 |
|---|---|---|
| `vl` | 画面和所选上游字段输入 VLM，输出专项 JSON。校验失败纠错一次 | `prompt`、`retry_prompt`、`schema`。无需 Embedding 和 ASR |
| `embedding` | 仅编码整片画面，事实行保留身份、采样和时长等元数据 | `inputs=[]`、`dimensions={"video":256}`。无需 VL、ASR 和提示词 |
| `vl_embedding` | 同一任务内先生成 JSON 再编码视频和选中的文本 | 在 VL 声明上增加 `dimensions={"video":256,"label":128}`。文本向量对应专项 JSON 同名顶层字符串字段，空项保留缺失标记 |

`inputs` 只允许 `script` 和明确的 `fields.组名.字段名`。非空时输入必须为已完成的 base 快照。传入的是键值对，原有空值保留，路径不存在则报错。专项不自行补转写。需要自己定义采样和 GPU 分配时，将 [inference.json](../configs/inference.json) 复制成独立配置，调整 `fps`、`long_edge`、对应角色的 `frame_limit` 和模型预算。只有本任务用到的角色会加载，例如纯 VL 任务可设 `"gpus":{"vl":[0,1,2,3,4,5,6,7]}`。默认沿用 VL 的 5 张卡。

假设上述测试声明另存为 `work/fixture.json`，首次执行和下次增量的命令如下。示例需真实模型与原片访问权限。

```bash
xwsem run --feature work/fixture.json --input work/full --work work/fixture-v1
xwsem plan --feature work/fixture.json --input work/full-next \
  --existing work/fixture-v1 --mode all --output work/plans/fixture-next.jsonl
xwsem run --feature work/fixture.json --input work/full-next \
  --existing work/fixture-v1 --plan work/plans/fixture-next.jsonl --work work/fixture-next
xwsem verify --work work/fixture-next
```

## 4. 版本与产物

| 标识 | 何时改变 |
|---|---|
| 业务键 | `(scope_id, kind, album_id, asset_id, version)` 任一项变化。缺省授权域为空字符串 |
| `content_id` | 原片 SHA-256 变化 |
| `feature_group` / `schema_version` | 任务语义分组和结构契约版本。结构不兼容时升级后者 |
| `feature_version` | 组名、结构版本、模型文件、提示词、校验约束、实际采样参数、输入声明或算法修订变化。GPU 编号、并发、分片大小和评分配置不参与 |
| `feature_id` | base 延续原理解和 Embedding 两级缓存。专项绑定组版本、授权域、专辑、原片摘要和实际消费字段的摘要 `dependency_id`。基础任务无关字段变化可复用旧专项 |
| `version` | 作业输入、谱系、计划、分片或特征规格变化。用于本地续跑和 COS 暂存 |
| `snapshot_id` | 已提交根 manifest 文件的 SHA-256，由 `verify` 返回。根清单记录 `source_snapshot_id`、`existing_snapshot_id` 和 `plan_id`，无对应来源时为空 |

快照格式为 `format_version=2`。每组独立的 `snapshot/part-*` 都有 metadata、facts、failures 和分片清单，按组声明增减 NPY 文件。`vectors` 沿用原统计口径，表示分片内去重的物理特征行数，纯 JSON 组也会有计数。计划子集用 `selected_only` 标明，`source_rows` 是源范围行数，`input_rows` 是该次应交付行数。分片提交、校验、COS 暂存恢复和发布对所有组一致。仅已通过校验的完整快照可发布。失败作业的分片集合摘要只用于续跑定位。

维度匹配的旧一期 10 路快照可继续校验、读取、作为回填基线和参加同版本评测。V1 原生结果不能复用为 V2 结果。V1 没有教育组时，声明教育组依赖的专项请使用已生成的 V2 快照。旧作业切到新代码请换工作目录，共用可信的本地缓存。旧九路格式仍不支持。代码修改涉及算法语义时，更新对应任务的 `revision`，或 [version.py](../src/xwsem/features/version.py) 中负责预处理和文本构造的修订号。初始修订号沿用旧版摘要，以便复用既有缓存。只改评分或文案时继续使用 `evaluate` 或 `business`。

## 5. 联合读取与校验

```python
from xwsem.features.reader import FeatureReader

reader = FeatureReader({"base": "work/full-next", "fixture": "work/fixture-next"})
result = reader.get(album_id="12", asset_id="10001", version="3",
                    scope_id="", kind="finished", groups=["base", "fixture"])
for group, item in result.items():
    print(group, item["status"])
```

可给构造器传 `expected_versions={"fixture": "预期的完整特征版本摘要"}` 固定目标版本。只有 `ready` 返回事实、向量和版本。其余状态为 `missing`、`failed`、`forbidden`、`source_mismatch`、`stale`。按完整业务键匹配，再对比内容和依赖。读取多个快照时须保持目录只读。索引占用随业务行数增长，事实和向量按分片读取，大规模作业建议按授权专辑拆分。

[自动测试](../tests/test_features.py)覆盖纯 JSON、整片向量、组合任务、跨域别名、版本变动、旧快照、局部失败、COS 模拟恢复和 1,000 条已有加 10 条新增的回填。测试模型和内存对象存储用于验证工程行为。吞吐量、模型质量和真实 COS 权限需要在租机实测。
