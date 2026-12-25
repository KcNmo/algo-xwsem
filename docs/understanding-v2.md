# 广告内容理解 V2 字段字典

UDA、MySQL 和 CSV 共用同一套基础模型与特征库。Qwen3-VL 在一次主推理中直接生成七组 26 个字段，包括摘要和关键词。输出格式校验失败时最多纠错一次。参考[完整示例](examples/understanding_v2.json)、[字段约束](../schemas/understanding_v2.json)和[事实行结构](../schemas/facts_v2.json)。

## 模型输入与证据

[通用提示词](../prompts/understanding_v2.txt)组合[教育行业规则](../prompts/education_v1.txt)以及 Schema 中的多选枚举。只有首次解析或校验失败才使用[纠错提示词](../prompts/retry_v2.txt)。输入包含均匀采样的画面、实测时长和可用口播。品牌、题干、公式、权益以能辨认的画面和口播为依据，不向模型提供业务 ID、文件路径或投放结果。

- 复用清单转写前检查素材及音频身份。有效分句按起止秒数和原文提供给模型。缺少时间、正文完整时使用全文。时间逆序、区间无效或结束超过实测时长 1 秒的记录不直接复用，有音轨时走本机补转写。
- `facts.jsonl` 中 `script` 保留无时间标记的口播正文，`asr_segments` 为有效上游分句数组或 null。每项含 `start_time`、`end_time` 和 `text`。口播时间不能用作画面镜头边界。补转写不生成虚构时间。无可用口播时按画面与可辨认文字提取。
- 加上时间标记导致输入超过预算时，改用完整正文重新编码。仍超限会记录 `context_limit`，不会截断结尾。分句仍保留在事实行中。推理参数见 [inference.json](../configs/inference.json)。

## 26 个字段

以下路径均相对于事实行的 `fields`。七个对象和全部键必填，缺乏证据的值为 JSON null。非教育素材应保留 `education` 的五个键，未知项填 null。除表中数组外均为字符串。枚举及长度以 Schema 为准。

| 字段 | 提取口径 |
|---|---|
| `marketing.audience` | 广告面向的人群。能看出关系时说明谁使用、谁决策 |
| `marketing.pain` | 具体情境中的障碍，如会背公式但不会做变式题 |
| `marketing.product` | 明示的品牌、产品或课程名称 |
| `marketing.feature` | 产品提供的具体功能或服务 |
| `marketing.benefit` | 广告所宣称的使用收益，保留适用条件与主张语气 |
| `creative.creative_idea` | 核心构思，如学生反过来教家长 |
| `creative.mechanism` | 功能如何解决用户的问题 |
| `creative.proof_method` | 论证手法，枚举数组，最多 4 项 |
| `creative.proof_case` | 实际演示的题目、条件、步骤、案例或数据 |
| `narrative.hook_type` | 开场手法，枚举数组，最多 4 项 |
| `narrative.hook_content` | 首先出现的具体画面或话语 |
| `narrative.story_structure` | 按顺序记录实际事件，数组，最多 10 项 |
| `presentation.creative_format` | 内容形式，枚举数组，最多 4 项 |
| `presentation.persona` | 出镜角色、关系与叙述视角 |
| `presentation.setting` | 物理场景 |
| `presentation.visual_style` | 画面风格、机位、板书或动画呈现 |
| `conversion.cta` | 要求用户执行的动作及去向，如进入直播间 |
| `conversion.offer` | 实付价格、赠品、数量、试听及领取条件 |
| `general.summary` | 一句话概括主要内容和呈现方式 |
| `general.keywords` | 可用于检索的短语数组，最多 8 项 |
| `general.product_type` | 主推产品的形态。仅有直播间引流证据时不推断为直播课 |
| `education.education_stage` | 学段枚举数组，如高中 |
| `education.grades` | 具体年级枚举数组，如高一、高二。没有明确依据时不由题目难度反推 |
| `education.subjects` | 学科枚举数组，如物理 |
| `education.knowledge_points` | 概念、定理或题型短语数组，最多 5 项，如斜面受力分析 |
| `education.teaching_methods` | 教学方法短语数组，最多 4 项，如分步画受力图 |

## 下游读取与版本

原有五组字段路径和[十路向量输入](../configs/embedding.json)保持不变。新增的 `general` 和 `education` 仅作为结构化数据，不额外向量化，不改变评分权重。字段缺失时请保留未知状态，避免将所有未知值当成同一类。

使用[正式库消费协议](library.md)定位某个有效业务版本的事实行。已接入 `FeatureReader` 的本地服务也可以按授权域、专辑、素材和版本读取。

```python
from xwsem.features.reader import FeatureReader

reader = FeatureReader({"base": "/data/xwsem/library"})
item = reader.get(album_id="12", asset_id="10001", version="3", scope_id="")["base"]
if item["status"] == "ready":
    fields = item["facts"]["fields"]
    summary = fields.get("general", {}).get("summary")
    subjects = fields.get("education", {}).get("subjects")
```

专项任务可按需声明 `fields.education.subjects`、`fields.general.summary` 等依赖。直接读取已有事实无需推理，新增视觉专项仍可能需要原片。V1 只含原五组字段，旧版事实没有分句时不能从拼接后的全文还原时间。

`evaluate` 直接展示 `general.summary`。其余两个通用字段和五个教育字段用于[候选对比和教育类型标注](phase1-evaluation.md#教育内容对比)，不增加向量通道，也不调整评分权重。业务总结由评测规则生成，单独保留。

基础结构版本为 2，发布清单协议仍为 1。提示词、纠错提示、字段约束、输入策略和模型版本共同决定理解版本。可复用的上游分句内容及时间参与缓存身份。V1 与 V2 不能混合评测或混写同一正式库。旧版库可按原版本读取，切换 V2 需要用同一版本重新生成目标范围。单纯整理分片不会升级内容理解。
