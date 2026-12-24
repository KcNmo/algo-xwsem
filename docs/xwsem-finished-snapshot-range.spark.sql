-- UDA 手动任务 xwsem_finished_snapshot_range。复制到独立任务，保留每日全量 SQL 和调度。
-- 修改下面两个 SET，按北京时间成片创建日期筛选，含首尾日。结束日不设限时写 SET xwsem.end_date=;
-- {@date} 仍为两张 ODS 表同日已完成的全量分区 yyyyMMdd。仅导出该分区仍然有效的成片，含一键衍生。
-- 仅写入私有目录 xwsem/manual/，同一范围同一业务日重跑将覆盖该目录。确保上游已按授权限制数据。
-- 使用 Spark SQL 变量替换。输出带表头的 UTF-8 CSV，双引号转义，ASR 原文允许跨行。
-- 5090 通过 import --cos-prefix 使用清单，禁止将手动清单放入每日全量分区。
SET xwsem.start_date=2026-12-09;
SET xwsem.end_date=2026-12-23;
SET spark.sql.session.timeZone=Asia/Shanghai;

WITH params AS (
    SELECT '${xwsem.start_date}' AS start_day, NULLIF('${xwsem.end_date}', '') AS end_day
),
album_day AS (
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
    SELECT 'xwsem: invalid manual date range' AS problem
    FROM params
    WHERE TO_DATE(start_day) IS NULL OR CAST(TO_DATE(start_day) AS STRING) <> start_day
       OR (end_day IS NOT NULL AND (TO_DATE(end_day) IS NULL OR CAST(TO_DATE(end_day) AS STRING) <> end_day
           OR end_day < start_day))

    UNION ALL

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
    FROM classified CROSS JOIN params
    WHERE row_state = 'video'
      AND create_time >= UNIX_TIMESTAMP(start_day, 'yyyy-MM-dd')
      AND (end_day IS NULL OR create_time < UNIX_TIMESTAMP(DATE_ADD(TO_DATE(end_day), 1)))


    UNION ALL

    -- 此分支正常时为零行。即使输入分区为空也会触发检查，不向清单混入任何控制记录。
    SELECT RAISE_ERROR(problem) AS item FROM problems
)
INSERT OVERWRITE DIRECTORY 'cosn://zyb-toufang-1253445850/xwsem/manual/${xwsem.start_date}_${xwsem.end_date}/dt={@date}/'
USING CSV
OPTIONS (header 'true', encoding 'UTF-8', quote '"', escape '"', ignoreLeadingWhiteSpace 'false',
         ignoreTrailingWhiteSpace 'false', maxRecordsPerFile '25000')
SELECT /*+ COALESCE(32) */ item.*, '{@date}' AS snapshot_dt
FROM output_rows;
