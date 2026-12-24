-- 离线全量清单。MySQL 只读模板，Q1 为核对示例，Q2、Q3、Q5、Q6、Q7 由导出工具读取，Q4 仅手动核验。
-- 在同一静态导出或一致性快照内，每个授权 album_id 分别读取。若权限细到文件夹，
-- 先在受限视图或等价条件里落实所有权限。:cutoff_s 为 UTC Unix 秒，右开。
-- 成片创建时间另按北京时间起始日零点、结束日次日零点过滤。任一边界为 NULL 时该侧不限。
-- 由客户端按名称绑定参数，ID 出库后按十进制字符串保存，严禁转浮点。
-- Q1 先记快照内行号上界与预期行数。保留旧的空类型，探测真实文件后再分流。
SELECT 'finished' AS kind, COALESCE(MAX(id),0) AS max_id, COUNT(*) AS rows_expected
FROM tblXwFinishedVideo
WHERE album_id=:album_id AND deleted=0 AND create_time<:cutoff_s
  AND (:finished_start_s IS NULL OR create_time>=:finished_start_s)
  AND (:finished_end_s IS NULL OR create_time<:finished_end_s)
  AND COALESCE(file_type,'') IN ('video','')
UNION ALL
SELECT 'segment', COALESCE(MAX(id),0), COUNT(*)
FROM tblXwSegment
WHERE album_id=:album_id AND deleted=0 AND create_time<:cutoff_s
  AND (file_type='video' OR (COALESCE(file_type,'')='' AND segment_type IN (0,1,4)));

-- Q2 成片。按 Q1 的 kind 绑定 :max_id。每轮 :after_id 用上一页末行的 row_id，首轮 0。
-- 导出工具按每页末行推进游标，最终核对行数与摘要。建议 :page_size=1000。
SELECT 'finished' AS kind, id AS row_id, video_id AS asset_id, album_id, folder_id,
       version, source, source_ref_id, create_time, update_time,
       file_type, file_pid, file_md5, file_size, duration AS duration_ms,
       audio_source_md5, asr_status, asr_result
FROM tblXwFinishedVideo
WHERE album_id=:album_id AND deleted=0 AND create_time<:cutoff_s
  AND (:finished_start_s IS NULL OR create_time>=:finished_start_s)
  AND (:finished_end_s IS NULL OR create_time<:finished_end_s)
  AND COALESCE(file_type,'') IN ('video','')
-- PAGE
  AND id>:after_id AND id<=:max_id
ORDER BY id LIMIT :page_size;

-- Q3 视频片段及数字人视频。只作素材来源检索，不计入历史成片数。
SELECT 'segment' AS kind, id AS row_id, segment_id AS asset_id, album_id, folder_id,
       version, source, source_ref_id, create_time, update_time,
       file_type, segment_type, file_pid, file_md5, file_size, duration AS duration_ms,
       asr_status, asr_result
FROM tblXwSegment
WHERE album_id=:album_id AND deleted=0 AND create_time<:cutoff_s
  AND (file_type='video' OR (COALESCE(file_type,'')='' AND segment_type IN (0,1,4)))
-- PAGE
  AND id>:after_id AND id<=:max_id
ORDER BY id LIMIT :page_size;

-- Q4 已归档的旧版本线索。关联仍有权限的成片。按审核记录主键单独翻页，静态快照中读到空页。
-- 同一文件多次审核去重。审核时间不代表替换起点。不能确认可见时间的文件进旁库，不作历史回放证据。
SELECT r.id AS row_id, v.album_id, v.video_id AS asset_id, r.version,
       r.material_pid, r.create_time AS reviewed_s, v.file_pid AS current_pid
FROM tblXwMaterialReviewRecord r
JOIN tblXwFinishedVideo v ON v.video_id=r.material_id
WHERE r.material_type=1 AND r.deleted=0 AND v.deleted=0 AND v.album_id=:album_id
  AND r.create_time<:cutoff_s AND v.create_time<:cutoff_s
  AND COALESCE(v.file_type,'') IN ('video','')
  AND COALESCE(r.material_pid,'')<>'' AND r.id>:after_id
ORDER BY r.id LIMIT :page_size;

-- Q5 历史媒体审核。限定当前授权成片，保留原始审核记录粒度。当前视频版本不能证明送审文件版本。
SELECT r.id AS row_id, v.album_id, r.video_id AS asset_id, v.version AS current_version,
       r.push_record_id, r.channel, r.third_material_id, r.ad_id,
       r.result, r.comment, r.reviewed_at, r.create_time, r.update_time
FROM tblXwVideoAdReviewRecord r
JOIN tblXwFinishedVideo v ON v.video_id=r.video_id
WHERE v.album_id=:album_id AND v.deleted=0 AND v.create_time<:cutoff_s
  AND COALESCE(v.file_type,'') IN ('video','')
  AND r.deleted=0 AND r.create_time<:cutoff_s AND r.update_time<:cutoff_s
  AND COALESCE(r.reviewed_at,0)<:cutoff_s
-- PAGE
  AND r.id>:after_id AND r.id<=:max_id
ORDER BY r.id LIMIT :page_size;

-- Q6 成片每日变更。内层限定授权专辑，外层按变更秒和行号组成的游标翻页。
-- 保留软删除及转为非视频的记录，导出时只为它们写移除标识。
SELECT * FROM (
  SELECT 'finished' AS kind, id AS row_id, video_id AS asset_id, album_id, folder_id,
         version, source, source_ref_id, create_time, update_time, deleted,
         file_type, file_pid, file_md5, file_size, duration AS duration_ms,
         audio_source_md5, asr_status, asr_result,
         CASE WHEN COALESCE(audio_update_time,0)>update_time AND COALESCE(audio_update_time,0)>create_time
              THEN audio_update_time WHEN update_time>create_time THEN update_time ELSE create_time END AS change_s
  FROM tblXwFinishedVideo WHERE album_id=:album_id AND create_time<:cutoff_s
    AND (:finished_start_s IS NULL OR create_time>=:finished_start_s)
    AND (:finished_end_s IS NULL OR create_time<:finished_end_s)
    AND (:full_scan=1 OR create_time>=:since_s OR update_time>=:since_s OR audio_update_time>=:since_s)
) delta_rows
WHERE (:full_scan=1 OR (change_s>=:since_s AND change_s<:cutoff_s))
-- PAGE
  AND (change_s>:after_s OR (change_s=:after_s AND row_id>:after_id))
ORDER BY change_s,row_id LIMIT :page_size;

-- Q7 物料每日变更。保留与 Q3 一致的视频类型判定所需字段。
SELECT * FROM (
  SELECT 'segment' AS kind, id AS row_id, segment_id AS asset_id, album_id, folder_id,
         version, source, source_ref_id, create_time, update_time, deleted,
         file_type, segment_type, file_pid, file_md5, file_size, duration AS duration_ms,
         asr_status, asr_result, CASE WHEN update_time>create_time THEN update_time ELSE create_time END AS change_s
  FROM tblXwSegment WHERE album_id=:album_id AND create_time<:cutoff_s
    AND (:full_scan=1 OR create_time>=:since_s OR update_time>=:since_s)
) delta_rows
WHERE (:full_scan=1 OR (change_s>=:since_s AND change_s<:cutoff_s))
-- PAGE
  AND (change_s>:after_s OR (change_s=:after_s AND row_id>:after_id))
ORDER BY change_s,row_id LIMIT :page_size;
