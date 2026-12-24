# 一期离线重复度评测

> 5090 项目工作目录为 `/data/rd/dingqingguo01/algo-xwsem`，运行数据默认写入 `/data/xwsem`。生产批次请使用[统一入口](phase1-tencent-cloud-5090.md)及[正式库目录](library.md)。下文 `data/` 和 `work/` 是手动指定的独立作业示例，不能直接作为一键流程的分区批次。

目标是回答指定新片在给定历史快照里有多少相似素材、对应多少个文件、相似在哪里，以及下一轮值得验证的变化。结果仅描述整片语义相似性。这里不判断具体镜头复用时长、逐字重复率、真实演员身份或平台拒审结论。

## 1. 输入与命令

[每日增量库](phase1-daily-sync.md)可直接传入 `--history` 和 `--queries`，程序读取已提交的当前索引。每日 `sync` 先将本批新增和有效特征变化的成片与其余有效历史对比，传入 `--compare-daily` 时另行生成同批互评。

从[八卡回填任务](phase1-backfill.md)取得已提交的历史和待评快照。双方均须为同一特征版本的 `base` 组，旧一期 10 路快照按原规格核对。专项结果通过[联合读取接口](phase1-features.md)查询，不参与当前计分。两者都可传工作目录或包含总 `manifest.json` 的快照目录。新片先与冻结的历史库比较，再决定何时加入下一版历史。评测进程不加载 CUDA、不访问业务库。仅安装基础依赖即可。

```bash
xwsem evaluate --history work/full --queries work/queries \
  --output work/reports/trial-01 --batch-size 16 --block-size 1024 --top-k 5
```

| 选项 | 处理方式 |
|---|---|
| `--query-id` | 选择一个业务 ID，可重复传入。同一快照自查强制指定，防止误跑全库两两互评。查询同一 ID 有多个版本时逐版本出报告 |
| `--cutoff-s` | 指定 UTC 秒级上界。有 `available_from` 的待评行自动采用其首次可见时间，若两者都有则取较早者 |
| `--rules` | 使用自定义评分 JSON。默认读取[试验规则](../configs/similarity.json)，可复制并改权重、标定点和阈值 |
| `--business-config` | 指定[业务报告配置](../configs/business.json)，可修改标题、每页行数、类型文案和测试建议 |
| `--top-k` | 两个综合模式及同文件各展示最多 K 个 ID，六个子项各展示最佳一条。计数始终在全部合格历史范围内完成 |
| `--write-pairs` | 额外保存每一个合格素材对的原始余弦和分数，仅建议人工标定的小批次开启。文件体积随待评数与历史数的乘积增长 |
| `--output` | 新目录。全部查询完成后才交付报告，已有目录不会被覆盖 |

**历史范围**　双方只保留 `kind=finished`、未删除、未撤权的行，要求相同 `album_id` 和 `scope_id`。两边均无 `scope_id` 时使用同一专辑。排除查询 ID 的全部版本，保留相同文件的其他业务 ID。任务只读取授权快照，运行前须在上游落实文件夹权限与最新撤权信息，不能靠评测程序判定实时授权。

- **冻结库模式**　没有时间上界时，只看冻结历史库中 `available_to` 为空的记录。适合先导出历史、再拿一批新片比较。用同快照加 `--query-id` 仅表示与当前其他成片对照，不能宣称历史时点回放。
- **历史时点模式**　需满足 `available_from < Tq`，且 `available_to` 为空或严格大于 `Tq`。历史行缺少 `available_from` 时计入 `unknown_time_rows` 并排除。现有 xwmis Q2/Q3 导出的是当前版本，`create_time` 不会自动用作版本起点。需从归档变更流水补齐有效期再做时点分析。
- **完整性**　读取双方的 SHA 校验、分片条数、向量范数和映射，拒绝未提交、损坏、旧九路格式或内容理解与向量版本不一致的快照。请保持两个输入目录只读且稳定。

## 2. 内容理解和向量

[输出示例](examples/understanding_v1.json)包含五组 18 个字段。分组和每个键都必填，未知值用 JSON null。禁止额外字段、重复键、空字符串、空数组及无有效信息的整条响应。`story_structure` 是有序事件数组。`proof_method`、`hook_type`、`creative_format` 是去重的多选数组，允许值来自 [Schema](../schemas/understanding_v1.json)。其余非空字段使用短文本。

| 分组 | 字段及分工 |
|---|---|
| marketing | `audience` 目标人群，`pain` 当前问题，`product` 具体产品，`feature` 产品能力，`benefit` 使用收益 |
| creative | `creative_idea` 创意构思，`mechanism` 解决机制，`proof_method` 论证手法，`proof_case` 具体题例或论据 |
| narrative | `hook_type` 开场手法，`hook_content` 具体开场事件，`story_structure` 叙事顺序 |
| presentation | `creative_format` 内容形式，`persona` 出镜角色，`setting` 场景环境，`visual_style` 视觉风格 |
| conversion | `cta` 行动引导，`offer` 价格、赠品或交易权益 |

[构造器](../src/xwsem/embedding/builder.py)按[配置](../configs/embedding.json)拼接组合字段，缺失子项跳过，完全缺失的向量写零占位并记录在 `missing`。整片视觉只输入视频，完整口播由已有 ASR 或补转写提供。总计 3072 维。

| 评分分项 | 同名向量对应输入 | 分项内部权重 | 综合权重 |
|---|---|---|---:|
| visual 画面 | video 整片视觉 | 1 | 25% |
| script 脚本 | script 完整 ASR | 1 | 25% |
| creative 创意 | creative_idea 核心构思，proof 具体案例 | 0.65 / 0.35 | 20% |
| marketing 营销 | pain 痛点，solution 功能与机制，benefit 利益 | 0.25 / 0.45 / 0.30 | 10% |
| narrative 叙事 | hook 开场内容，story 有序事件 | 0.40 / 0.60 | 15% |
| presentation 表现 | presentation 角色、环境和风格组合 | 1 | 5% |

另外独立比较人群、产品、开场手法、论证手法、表现形式、行动引导和优惠。文本去首尾空白后按字面比较，枚举按集合比较，缺失返回 `unknown`。这些字段不单独加权。即使优惠的结构化字段不计分，视频中说出或展示的价格依旧可能影响口播和视觉向量。

## 3. 如何看分数和统计

1. FP16 向量恢复 FP32，按行 L2 归一化，分块计算 `Q @ H.T`。缺项以不可比较处理。所有子项均来自同一对视频。
2. 每路余弦通过 `calibration` 的分段线性映射转到 [0,1] 后乘 100。点对分别是原始余弦和标定值，区间外取最近端点。默认仅截断到 [0,1]，尚未用业务数据拟合，分数没有概率含义。
3. 子项缺失时对剩余权重归一化。整组缺失时该组分数为 null，其他可用组在综合评分时重新归一化。`coverage` 是双方均可用的向量路数除以 10。使用未舍入结果判断阈值。
4. 有画面和脚本的配对进入 `overall`，默认至少 6 路可用。任一方缺脚本则进入 `visual_context`，默认至少 4 路，按其余分项计算。未达到要求时仍保留可用分项及同文件判断。两种模式单独统计与排序，不把缺口播的低覆盖分数混入标准排名。无有效整片向量的记录无法通过快照校验。
5. 历史计数按业务 ID 和文件摘要两个粒度分别去重。相同 ID 存在多个可见版本时，每项保留该 ID 最佳版本，任一版本达标即命中。分项之间和同文件集合会重叠，不得相加。综合排名只取每对素材的综合分。
6. 默认综合门槛均为 85，70 至 85 之间建议复核。对应的分项阈值以配置为准。有同文件优先提示同文件。无可比主模式时提示证据不足。有口播的待评片以 `overall` 为主，无口播则以 `visual_context` 为主。低分只代表已评范围。

分类输出可包含同文件、高度重复、同脚本重拍、同创意衍生、同卖点不同创意、同模板、同案例不同话术、转化策略变化。除同一字节文件外均为待复核的候选关系。具体组合见[分类实现](../src/xwsem/evaluation/classification.py)。

## 4. 交付物和复现

| 文件 | 内容 |
|---|---|
| `business_report.html` | [业务选片报告](business-report.md)，单文件离线打开，含批次分布、筛选、同一条历史片的字段对照和修改方向 |
| `business_summary.csv` | 中文选片表，每个待评版本一行，含相似历史素材数、去重文件数、测试建议和范围说明 |
| `summary.csv` | 每个待评版本一行。主评分模式、最高分、风险、建议、各维度可评、达标 ID 和不同文件数。用文本列导入大整数 ID |
| `details.jsonl` | 六分项、两个综合模式和同文件的统计，以及排名样例、字段内容、标签差异、原始余弦、覆盖率和版本信息 |
| `manifest.json` | 输入快照摘要、三层版本、评分规则全文、输出校验值、业务配置与版本、等级和建议计数，模拟数据标记 `simulation=true` |
| `pairs.jsonl` | 仅加 `--write-pairs` 生成，便于小样标注和重放。可能包含业务内容，使用与输入相同的访问范围 |

`eligible_ids` 为可见历史 ID 数，`metrics.<指标>.evaluated_ids` 为该指标实际可比数。`high_ids` 和 `high_files` 是超过或等于阈值的业务数和去重文件数。`missing_ids` 为该模式未覆盖的合格 ID，含分流到其他模式的记录。`exhaustive` 表示该指标完整覆盖已给定范围，`partial` 表示有不可比较或无法确认时间的历史行。没有可评记录时最高分为 null。

```bash
python tools/demo_snapshot.py work/example
xwsem evaluate --history work/example/history --queries work/example/queries \
  --output work/example/report --top-k 1 --block-size 1 --write-pairs
```

模拟查询 Q 只与 5 条合格历史 ID 比较。A 与 A2 对应一个文件，均达综合阈值，B 属于同脚本换表现候选，C 无口播，D 相似度较低。因此标准模式已评 4 个 ID，达标 2 个 ID、1 个不同文件，另一个 ID 在无口播模式评分。`--top-k 1` 仅限制展示。

业务文案由同一批次的技术明细逐条生成。修改文案或页面后，可运行 `xwsem business --report work/example/report --output work/example/business-02`。输入目录需要原评测清单和通过校验的明细。如果修改了评分阈值，需运行 `evaluate` 重新计算。

## 5. 500 条业务试点和消融

1. 在真实授权库分层抽取约 500 条，按母片家族与时间切开标定和留出验证集。覆盖人工重拍、爆款衍生、AI 生成、拒审修复、静音及同卖点不同创意。保留随机对与难负例。先检查 VLM 字段质量、输出截断及空值比例。
2. 用 `--write-pairs` 生成待复核的配对。在副本中人工增加顶层 `"duplicate": 1` 或 `"duplicate": 0`，不确定时留空或用 null。标注尽量盲评，避免用线上来源标签直接代替结论。仅用于小样，原始报告和校验值保持不动。
3. 使用下面的工具按两种评分模式分别计算精确率、召回率、候选阈值与八路文本特征的逐项消融，单独统计消融后失去可评资格的数量。画面和脚本决定模式，故固定。该工具衡量的是已标注配对，不代表整库业务质量。
4. 有分项标注时在标定集拟合各路单调映射，写入试验规则副本。用 `--rules` 对冻结快照重评，在留出集上核对误报与漏报，再决定是否发布新规则。工具不会自动把试验阈值写回正式配置。

```bash
python tools/ablation.py work/labeled.jsonl --thresholds 75 80 85 90 95 > work/ablation.json
xwsem evaluate --history work/full --queries work/queries --rules work/trial-rules.json \
  --output work/reports/trial-02
```

## 6. 资源和边界

每个待评批次遍历一次历史分片。矩阵块按需读取，计数使用全库 ID 和文件的紧凑下标与位标记。位标记约占 `8 × 批大小 × 历史业务行数` 字节，另计 ID 字典、模型输出 JSON、操作系统页缓存和矩阵计算工作区。百万行、批大小 16 时标记本身约 128 MB。内存有限可调低 `--batch-size`，临时矩阵较大时调低 `--block-size`。不要把全量两两配对作为默认评测。
