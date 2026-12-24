-- UDA 任务 xwsem_finished_snapshot_df，Spark SQL。每天导出授权范围内全部有效成片元数据，保留一键衍生成片。
-- 仅用 dt 选择 ODS 全量分区。创建日期、回补和日常差异统一交给 5090。
-- {@date} 为北京时间业务日 yyyyMMdd。依赖两张 ODS 同日全量分区完成，并使用已授权的数据范围。
-- 同日只能有一个写入任务。只覆盖当日目录，输出 UTF-8 JSON Lines，GZIP 多分片。
-- 每行附带快照业务日和全量行数，供 5090 在筛选前核对分区完整性。不输出原片或签名 URL。
-- 清单含业务 ID 和 ASR 原文。启用调度前确认 xwsem/exports/ 禁止匿名读取。
-- 上游坏分区或不认识的 Key 会报错。5090 只消费带 _SUCCESS 且分片稳定的非空分区，异常缩量先停止切换。
-- 文件大小、时长缺失不丢行，负值改为 NULL。保留 ASR 原始字符串，原片与转写可用性由 5090 校验。
SET spark.sql.session.timeZone=Asia/Shanghai;

WITH album_day AS (
    SELECT id, `type` AS album_type, deleted, hive_item_valid
    FROM ods_rds.homework_zhibo_qudao_tblxwalbum
    WHERE dt = '{@date}'
),
finished_day AS (
    SELECT id, video_id, album_id, folder_id, version, source, source_ref_id,
           CAST(create_time AS BIGINT) AS create_time, CAST(update_time AS BIGINT) AS update_time,
           file_pid, file_md5, file_size, duration,
           asr_status, asr_result, deleted, hive_item_valid
    FROM ods_rds.homework_zhibo_qudao_tblxwfinishedvideo
    WHERE dt = '{@date}'
),
classified AS (
    -- 成片日表无媒体类型列。按已核实的原片 Key 后缀判断，保留 Key 原值。
    SELECT f.*,
           CASE
               WHEN a.id IS NULL THEN 'missing_album'
               WHEN a.deleted <> 0 OR a.hive_item_valid <> 0 THEN 'inactive'
               WHEN a.album_type IS NULL OR a.album_type <> 1 THEN 'unexpected_album'
               WHEN f.file_pid IS NULL OR TRIM(f.file_pid) = ''
                 OR f.file_pid <> TRIM(f.file_pid)
                 OR f.file_pid RLIKE r'[\x00-\x1F\\?#]|://|//|(^|/)\.{1,2}(/|$)' THEN 'bad_key'
               WHEN LOWER(f.file_pid) RLIKE '[.](mp4|mov)$' THEN 'video'
               WHEN LOWER(f.file_pid) RLIKE '[.](jpg|jpeg|png|gif|webp|bmp|heic|avif|svg|mp3|wav|aac|m4a|flac|ogg|srt|vtt|ass|txt|pdf)$'
                   THEN 'non_video'
               ELSE 'unknown_suffix'
           END AS row_state
    FROM finished_day f
    LEFT JOIN album_day a ON f.album_id = a.id
    WHERE f.deleted = 0 AND f.hive_item_valid = 0
),
-- 日快照约定每个 id 只有一行。若该约定失效或疑似漏数，让任务失败，避免静默覆盖有效库。
problems AS (
    SELECT 'xwsem: empty album partition, duplicate/null id or null validity' AS problem
    FROM album_day
    HAVING COUNT(*) = 0 OR COUNT(*) <> COUNT(DISTINCT id)
        OR COUNT(deleted) <> COUNT(*) OR COUNT(hive_item_valid) <> COUNT(*)

    UNION ALL

    SELECT 'xwsem: empty finished partition, duplicate/null id or null validity' AS problem
    FROM finished_day
    HAVING COUNT(*) = 0 OR COUNT(*) <> COUNT(DISTINCT id)
        OR COUNT(deleted) <> COUNT(*) OR COUNT(hive_item_valid) <> COUNT(*)

    UNION ALL

    SELECT CONCAT('xwsem: ', row_state, ', rows=', CAST(COUNT(*) AS STRING)) AS problem
    FROM classified
    WHERE row_state NOT IN ('video', 'non_video', 'inactive')
    GROUP BY row_state

    UNION ALL

    SELECT 'xwsem: no videos, invalid id/version, or duplicate (album_id, video_id)' AS problem
    FROM classified
    WHERE row_state = 'video'
    HAVING COUNT(*) = 0
        OR COUNT(*) <> COUNT(DISTINCT album_id, video_id)
        OR COUNT(create_time) <> COUNT(*) OR MIN(create_time) <= 0
        OR COUNT(CASE WHEN id <= 0 OR album_id <= 0 OR video_id <= 0 OR version IS NULL THEN 1 END) > 0
),
output_rows AS (
    SELECT NAMED_STRUCT(
        'kind',          'finished',
        'row_id',        CAST(id AS STRING),
        'asset_id',      CAST(video_id AS STRING),
        'album_id',      CAST(album_id AS STRING),
        'folder_id',     CAST(folder_id AS STRING),
        'version',       CAST(version AS STRING),
        'source',        source,
        'source_ref_id', source_ref_id,
        'create_time',   create_time,
        'update_time',   update_time,
        'file_type',     'video',
        'file_pid',      file_pid,
        'file_md5',      file_md5,
        'file_size',     CASE WHEN file_size >= 0 THEN file_size END,
        'duration_ms',   CASE WHEN duration >= 0 THEN duration END,
        'asr_status',    asr_status,
        'asr_result',    asr_result
    ) AS item
    FROM classified
    WHERE row_state = 'video'

    UNION ALL

    -- 此分支正常时为零行。即使输入分区为空也会触发检查，不向清单混入任何控制记录。
    SELECT RAISE_ERROR(problem) AS item FROM problems
)
INSERT OVERWRITE DIRECTORY 'cosn://zyb-toufang-1253445850/xwsem/exports/dt={@date}/'
USING JSON
OPTIONS (compression 'gzip', ignoreNullFields 'false', maxRecordsPerFile '25000')
SELECT /*+ COALESCE(32) */ item.*, '{@date}' AS snapshot_dt, totals.snapshot_rows
FROM output_rows
CROSS JOIN (SELECT COUNT(*) AS snapshot_rows FROM classified WHERE row_state = 'video') totals;
