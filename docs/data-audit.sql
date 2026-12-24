-- 玄武视频素材评测 · 数据核验模板。只读，按编号逐条在对应数据源执行。
-- 冒号开头为客户端命名绑定参数，请通过所用驱动绑定，不能把整份文件当成一条语句运行。
-- 仅使用服务端已授权的范围。若还有账户或文件夹权限，需在输入层叠加已有范围过滤。
-- Q1/Q2 的 :album_id 为已授权专辑，:start_s / :end_s 为 Unix 秒，左闭右开。
-- Q3/Q4 的 :start_day / :end_day 为业务时区日期 YYYY-MM-DD，左闭右开。
-- Q3 另绑定 :flow_team / :channel / :delivery_type。Q4 口径较粗，仅在权限和范围一致时对账。
-- Q5 使用方案中建议派生的单行权重表，不是现有线上表。

-- Q1 · MySQL · 当前仍可见且在指定时期创建的成片。按来源量化特征覆盖。
-- 旧空 file_type 按成片库兼容路径纳入。EXISTS 避免一对多的标签和片段将数量放大。
-- 非空 ASR 只是候选，仍需应用层 JSON 解码和区间校验。非空 MD5 同理。
SELECT v.album_id, v.source,
       COUNT(*) AS videos,
       SUM(CASE WHEN COALESCE(v.file_type, '') = '' THEN 1 ELSE 0 END) AS legacy_type,
       SUM(CASE WHEN TRIM(COALESCE(v.file_pid, '')) <> '' AND v.duration > 0
                THEN 1 ELSE 0 END) AS media_meta_present,
       SUM(CASE WHEN TRIM(COALESCE(v.file_md5, '')) <> '' AND v.file_size > 0
                THEN 1 ELSE 0 END) AS digest_present,
       SUM(CASE WHEN v.asr_status = 1 AND TRIM(COALESCE(v.asr_result, '')) NOT IN ('', '[]', 'null')
                THEN 1 ELSE 0 END) AS asr_candidate,
       SUM(CASE WHEN v.asr_status = 3 THEN 1 ELSE 0 END) AS no_audio,
       SUM(CASE WHEN v.asr_status = 2 THEN 1 ELSE 0 END) AS asr_failed,
       SUM(CASE WHEN TRIM(COALESCE(v.trace_codes, '')) <> '' THEN 1 ELSE 0 END) AS trace_hint,
       SUM(CASE WHEN EXISTS (
          SELECT 1 FROM tblXwFinishedVideoSegment s
          WHERE s.video_id = v.video_id AND s.deleted = 0
       ) THEN 1 ELSE 0 END) AS segment_linked,
       SUM(CASE WHEN EXISTS (
          SELECT 1 FROM tblXwMaterialTag t
          WHERE t.material_id = v.video_id AND t.material_type = 1 AND t.deleted = 0
       ) THEN 1 ELSE 0 END) AS tagged
FROM tblXwFinishedVideo v
WHERE v.album_id = :album_id AND v.deleted = 0
  AND COALESCE(v.file_type, '') IN ('video', '')
  AND v.create_time >= :start_s AND v.create_time < :end_s
GROUP BY v.album_id, v.source
ORDER BY v.album_id, v.source;

-- Q2 · MySQL · 来源为智能衍生的成片是否存在已入库结果记录。
-- 输出每条子片一行。多条结果、未知类型、复刻或多源任务须分流核查，禁止直接建父子边。
-- 不要求 task_id > 0。source_ref_id 只检查是否存在，不能统一拿来连成片表。
SELECT v.video_id, v.album_id,
       CASE WHEN TRIM(COALESCE(v.source_ref_id, '')) <> '' THEN 1 ELSE 0 END AS has_source_ref,
       COUNT(r.id) AS saved_rows,
       COUNT(DISTINCT CASE WHEN r.source_video_id > 0 AND r.source_video_id <> v.video_id
                           THEN r.source_video_id ELSE NULL END) AS distinct_source_candidates,
       MAX(CASE WHEN r.id IS NOT NULL AND COALESCE(r.task_type,0) IN (0,8,10,11)
                THEN 1 ELSE 0 END) AS needs_type_resolution,
       MAX(CASE WHEN r.source_video_id = v.video_id THEN 1 ELSE 0 END) AS self_link
FROM tblXwFinishedVideo v
LEFT JOIN tblXwVideoDerivedTaskResult r
  ON r.derived_video_id = v.video_id AND r.derived_video_id > 0
 AND r.deleted = 0 AND r.generate_status = 4
WHERE v.album_id = :album_id AND v.deleted = 0 AND v.source = 3
  AND COALESCE(v.file_type, '') IN ('video', '')
  AND v.create_time >= :start_s AND v.create_time < :end_s
GROUP BY v.video_id, v.album_id, v.source_ref_id
ORDER BY v.video_id;

-- Q3 · Doris · 投放日事实。保留占位行、已删标记和缺失计数以便核对权重。
-- 金额保留分。按返回 video_id 与允许访问的成片做一对一快照匹配。
-- 空 ID、-2、其他无效 ID 及版本不明分别进入未知桶，不进入家族排行。
-- 必须在足够长的观测区间寻找首个 show_cnt > 0 的自然日，不能只读报告周。
SELECT cost_dt, flow_team, album_id, channel, delivery_type, account, video_id,
       COALESCE(is_deleted, 0) AS deletion_flag,
       SUM(show_cnt) AS impressions, SUM(stat_cost) AS spend_fen,
       COUNT(*) - COUNT(show_cnt) AS missing_impression_rows,
       COUNT(*) - COUNT(stat_cost) AS missing_cost_rows
FROM view_ads_toufang_account_xwvideo_daily_stat_hf
WHERE album_id = :album_id AND flow_team = :flow_team
  AND channel = :channel AND delivery_type = :delivery_type
  AND cost_dt >= :start_day AND cost_dt < :end_day
GROUP BY cost_dt, flow_team, album_id, channel, delivery_type, account, video_id,
         COALESCE(is_deleted, 0);

-- Q4 · Doris · 另一视图仅供对账。该查询不区分账户、投放类型和业务线。
-- 若授权或筛选无法覆盖相同范围，跳过 Q4。不能与 Q3 相加，也不能据此补齐差额。
SELECT cost_date, album_id, channel, video_id,
       SUM(show_cnt) AS impressions, SUM(cost) AS spend_fen
FROM view_ads_toufang_xw_finishedvideo_list_df
WHERE album_id = :album_id AND channel = :channel AND deleted = 0
  AND cost_date <> '-1' AND cost_date >= :start_day AND cost_date < :end_day
GROUP BY cost_date, album_id, channel, video_id;

-- Q5 · 派生数据示例 · 任意支持 CTE 和窗口函数的分析库。
-- 输入 eval_stage_weight 需由评测服务生成。report_key 已锁定范围、时间、家族版本和快照。
-- 同一 report_key + stage + unit_id 只能一行，weight 非负且非空。
-- family_id 为空表示未归类。它参与覆盖率分母，不参与集中度。单位不能混用。
WITH grouped AS (
  SELECT stage, NULLIF(TRIM(family_id), '') AS family_id, SUM(weight) AS w
  FROM eval_stage_weight
  WHERE report_key = :report_key
  GROUP BY stage, NULLIF(TRIM(family_id), '')
), totals AS (
  SELECT stage, SUM(w) AS total_w,
         SUM(CASE WHEN family_id IS NOT NULL THEN w ELSE 0 END) AS known_w
  FROM grouped GROUP BY stage
), ranked AS (
  SELECT stage, family_id, w,
         ROW_NUMBER() OVER (PARTITION BY stage ORDER BY w DESC, family_id) AS rn
  FROM grouped WHERE family_id IS NOT NULL AND w > 0
), shares AS (
  SELECT t.stage, t.total_w, t.known_w, r.rn,
         1.0 * r.w / NULLIF(t.known_w, 0) AS p
  FROM totals t LEFT JOIN ranked r ON t.stage = r.stage
)
SELECT stage, total_w, known_w, COUNT(rn) AS active_families,
       1.0 * known_w / NULLIF(total_w, 0) AS coverage,
       MAX(p) AS top1,
       SUM(CASE WHEN rn <= 3 THEN p ELSE NULL END) AS top3,
       SUM(p * p) AS hhi,
       1.0 / NULLIF(SUM(p * p), 0) AS effective_families
FROM shares
GROUP BY stage, total_w, known_w
ORDER BY stage;
