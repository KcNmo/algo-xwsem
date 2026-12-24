-- 历史九路原型，仅供后续迁移参考，不能直接导入现行十路快照。
-- 玄武离线语义查重。拟用 OceanBase MySQL 兼容租户。参考 V4.3.5/V4.4.2 语法。
-- 文档模板，未连接公司 OB。由导入工具逐段执行，:name 为客户端绑定变量。
-- 先在隔离小表核对版本、向量能力、NULL、维数、索引配额、执行计划和参数绑定。
-- 例中一行对应一个可见域内的业务版本。content_id 关联经核实的相同文件。
-- 查询前由服务按当前授权和历史可见版本生成 scope_id，示例为一个授权专辑。
-- 一张物理表对应一套模型、维度、模板及快照。v2_001 为演示代号。
SELECT VERSION();

CREATE TABLE sem_finished_v2_001 (
    row_id          BIGINT NOT NULL,
    scope_id        BIGINT NOT NULL,
    album_id        BIGINT NOT NULL,
    video_id        VARCHAR(64) NOT NULL,
    source_revision VARCHAR(96) NOT NULL,
    content_id      BIGINT NOT NULL,
    available_from  BIGINT NOT NULL,
    available_to    BIGINT NULL,
    revoked         TINYINT NOT NULL DEFAULT 0,
    fact_key        VARCHAR(512) NOT NULL,
    v_video         VECTOR(512),
    v_script        VECTOR(512),
    v_hook          VECTOR(256),
    v_story         VECTOR(256),
    v_pain          VECTOR(256),
    v_benefit       VECTOR(256),
    v_proof         VECTOR(256),
    v_persona       VECTOR(256),
    v_setting       VECTOR(256),
    PRIMARY KEY (row_id),
    UNIQUE KEY uk_snapshot (scope_id, album_id, video_id, source_revision),
    KEY idx_content (scope_id, album_id, content_id),
    KEY idx_history (scope_id, album_id, available_from)
);

-- 先按主键批量写新表，重试复用 row_id。缺证据的字段写 SQL NULL。
-- :v_* 为归一化后的向量，使用租户驱动支持的向量绑定或 '[...]' 序列化文本。
INSERT INTO sem_finished_v2_001
    (row_id, scope_id, album_id, video_id, source_revision, content_id,
     available_from, available_to, revoked, fact_key,
     v_video, v_script, v_hook, v_story, v_pain, v_benefit, v_proof, v_persona, v_setting)
VALUES
    (:row_id, :scope, :album, :video_id, :revision, :content_id,
     :visible_from, :visible_to, :revoked, :fact_key,
     :v_video, :v_script, :v_hook, :v_story, :v_pain, :v_benefit, :v_proof, :v_persona, :v_setting);

-- 完成批量导入与行数核验后再建四路索引。若 tenant 对索引数量有限制，按路拆表。
CREATE VECTOR INDEX ix_sem_video   ON sem_finished_v2_001(v_video)   WITH (distance=cosine, type=hnsw);
CREATE VECTOR INDEX ix_sem_script  ON sem_finished_v2_001(v_script)  WITH (distance=cosine, type=hnsw);
CREATE VECTOR INDEX ix_sem_pain    ON sem_finished_v2_001(v_pain)    WITH (distance=cosine, type=hnsw);
CREATE VECTOR INDEX ix_sem_proof   ON sem_finished_v2_001(v_proof)   WITH (distance=cosine, type=hnsw);

-- 一路 ANN 示例。另三路从白名单替换列名和对应的查询向量，缺失的通路跳过。
-- 新文件无业务 ID 时 :self 绑定空字符串。范围和时间由任务清单确定。
-- 用 EXPLAIN 核对带实际过滤条件的执行计划。对照查询删掉 APPROXIMATE。
SELECT row_id, video_id, content_id
FROM sem_finished_v2_001
WHERE scope_id=:scope AND album_id=:album AND revoked=0
  AND available_from<:cutoff_s AND (available_to IS NULL OR available_to>:cutoff_s)
  AND video_id<>:self AND v_video IS NOT NULL
ORDER BY cosine_distance(v_video, :q_video) APPROXIMATE LIMIT 30;

-- 同文件直查独立于向量召回。仅在可信 content_id 已知时执行。
SELECT row_id, video_id, content_id
FROM sem_finished_v2_001
WHERE scope_id=:scope AND album_id=:album AND revoked=0
  AND available_from<:cutoff_s AND (available_to IS NULL OR available_to>:cutoff_s)
  AND video_id<>:self AND content_id=:query_content;

-- 对四路并集精算九项。row_id 列表按批量大小展开独立参数。严禁拼接外部输入。
-- 示例中查询侧九项齐全。两侧任意一项无值时，该项返回 NULL 或由调用端省略该列表达式。
-- 入库与查询均已 L2 归一化，inner_product 得到原始余弦，分数标定在 CPU 上做。
SELECT row_id, video_id, content_id,
       inner_product(v_video,   :q_video)   AS s_video,
       inner_product(v_script,  :q_script)  AS s_script,
       inner_product(v_hook,    :q_hook)    AS s_hook,
       inner_product(v_story,   :q_story)   AS s_story,
       inner_product(v_pain,    :q_pain)    AS s_pain,
       inner_product(v_benefit, :q_benefit) AS s_benefit,
       inner_product(v_proof,   :q_proof)   AS s_proof,
       inner_product(v_persona, :q_persona) AS s_persona,
       inner_product(v_setting, :q_setting) AS s_setting
FROM sem_finished_v2_001
WHERE scope_id=:scope AND album_id=:album AND revoked=0
  AND available_from<:cutoff_s AND (available_to IS NULL OR available_to>:cutoff_s)
  AND video_id<>:self AND row_id IN (:id1, :id2, :id3);

-- 小范围穷举校准时把上面的 IN 换成主键游标分页，保持过滤条件不变。
-- 归并、计数、排序和打分仅对完整同一快照进行。更换维度时另建一代物理表。
