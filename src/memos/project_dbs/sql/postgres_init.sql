-- 项目记忆存储：PostgreSQL + pgvector，schema project_memory（按《项目记忆算法部分表结构评审》）
-- 幂等执行（各语句均带 IF NOT EXISTS 或存在性判断）
-- 扩展需由高权限账号预先安装，PostgresProjectDB 启动时检查，缺失时报错：
--   CREATE EXTENSION IF NOT EXISTS vector;       -- 向量列与 hnsw 索引
--   CREATE EXTENSION IF NOT EXISTS btree_gist;   -- episodes 区间不重叠约束
--   CREATE EXTENSION IF NOT EXISTS zhparser;     -- 使用 zhparser 分词时
-- 向量维度（规范为 1024）与中文分词配置两处占位符由 PostgresProjectDB 按配置替换

CREATE SCHEMA IF NOT EXISTS project_memory;

-- 中文分词配置：生产为 zhparser；本地测试可配置为 simple（COPY = simple）
{text_search_config}

-- 空间
CREATE TABLE IF NOT EXISTS project_memory.spaces (
    id              TEXT PRIMARY KEY,                       -- 对外 space_id
    project_id      TEXT NOT NULL,                          -- 开发者项目归属
    space_name      TEXT NOT NULL,                          -- 空间名称，不要求唯一
    instructions    TEXT,                                   -- 空间整理指令，未设置为 NULL
    create_time     TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    update_time     TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    clear_time      TIMESTAMPTZ,                            -- 最近一次清空记忆的时间；受理早于它的整理任务不再写回
    -- Add 内部列，由 Add 插件的存储读写
    resource_bindings   JSONB NOT NULL DEFAULT '[]'::JSONB, -- 登记的代码仓库、文档来源
    last_formation_time TIMESTAMPTZ,                        -- 最近一次 Formation 的时间
    formation_version   BIGINT NOT NULL DEFAULT 0           -- Formation 的并发版本号，每做一次加 1
);
-- 按项目列出空间
CREATE INDEX IF NOT EXISTS idx_spaces_project ON project_memory.spaces (project_id);

-- 主题
CREATE TABLE IF NOT EXISTS project_memory.topics (
    id                  TEXT PRIMARY KEY,                       -- 主题 ID，存储层生成，以 topic_ 开头
    space_id            TEXT NOT NULL,                          -- 所属空间
    topic_name          TEXT NOT NULL,                          -- 名称
    topic_summary       TEXT NOT NULL,                          -- 摘要
    topic_description   TEXT NOT NULL,                          -- 描述

    sources             JSONB NOT NULL DEFAULT '[]'::JSONB,     -- 来源会话数组：{conversation_id, user_id, agent_id}，只用于展示
    conversation_ids    TEXT[] NOT NULL DEFAULT '{}',           -- 由 sources 派生：非空 conversation_id，与 sources 同次写入

    extra               JSONB NOT NULL DEFAULT '{}'::JSONB,     -- 预留字段；Add 写入自己的字段（committed_at 等）
    embedding           vector({embedding_dimension}),          -- 主题检索向量
    version             BIGINT NOT NULL DEFAULT 1,              -- 乐观锁：主题或其条目每次变更加 1（update_decision 只加条目版本，见 base.py）
    search_tsv          TSVECTOR GENERATED ALWAYS AS (          -- 名称 + 摘要 + 描述的全文索引，数据库自动维护
        to_tsvector('project_memory.zh', topic_name || ' ' || topic_summary || ' ' || topic_description)
    ) STORED,
    first_chat_time     TIMESTAMPTZ NOT NULL,                   -- 第一个 Episode 第一条消息的 chat_time（会话时间）
    last_chat_time      TIMESTAMPTZ NOT NULL,                   -- 最近一个 Episode 最后一条消息的 chat_time（会话时间）
    create_time         TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,  -- 建行的服务器时间
    update_time         TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,  -- 最近一次写主题的服务器时间，每次写入刷新
    commit_time         TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,  -- 最近一次提交的服务器时间

    anchors             JSONB NOT NULL DEFAULT '[]'::JSONB,     -- 关联的锚点，结构待算法确定【尚未对齐】
    anchor_keys         TEXT[] NOT NULL DEFAULT '{}',           -- 由 anchors 派生的检索键，与 anchors 同次写入

    UNIQUE (space_id, id),                                      -- 供条目表做同空间外键
    FOREIGN KEY (space_id) REFERENCES project_memory.spaces (id) ON DELETE CASCADE   -- 删除空间时级联删除主题
);
-- 空间内按更新时间分页
CREATE INDEX IF NOT EXISTS idx_topics_space_updated ON project_memory.topics (space_id, update_time DESC, id);
-- 空间内按会话时间（last_chat_time）分页
CREATE INDEX IF NOT EXISTS idx_topics_space_last_chat   ON project_memory.topics (space_id, last_chat_time DESC, id);
-- 同会话召回、search 的 conversation_id 优先（conversation_ids @> ARRAY[:conversation_id]）
CREATE INDEX IF NOT EXISTS idx_topics_conversation_ids  ON project_memory.topics USING gin (conversation_ids);
-- 主题向量召回
CREATE INDEX IF NOT EXISTS idx_topics_embedding         ON project_memory.topics USING hnsw (embedding vector_cosine_ops);
-- 主题全文召回
CREATE INDEX IF NOT EXISTS idx_topics_search_tsv        ON project_memory.topics USING gin (search_tsv);
-- 锚点召回（待算法确定）
CREATE INDEX IF NOT EXISTS idx_topics_anchor_keys       ON project_memory.topics USING gin (anchor_keys);

-- 条目：决策、经验、演变轨迹各一行；决策的旧结论（status 1）与冲突项（status 2）为挂在所属决策下的子行。
-- 一条条目可以挂多个主题（同一个结论被多段工作引用），因此主题是数组，不是外键。
CREATE TABLE IF NOT EXISTS project_memory.project_entries (
    id                  TEXT PRIMARY KEY,                       -- 条目 ID，可单独读取
    topic_ids           TEXT[] NOT NULL DEFAULT '{}',           -- 所属主题；空表示还没有归入任何主题
    space_id            TEXT NOT NULL,                          -- 所属空间
    entry_type          TEXT NOT NULL CHECK (entry_type IN ('decision', 'experience', 'timeline')),
    status              SMALLINT NOT NULL DEFAULT 0 CHECK (status IN (0, 1, 2)),  -- 0 active / 1 archived / 2 conflict
    parent_decision_id  TEXT,                                   -- 决策的 archived、conflict 行：所属决策的 id
    content             TEXT NOT NULL,                          -- 经验存卡片生成的检索文本，展示摘要另由卡片生成
    chat_time           TIMESTAMPTZ NOT NULL,                   -- 发生时间，取自对应消息的 chat_time
    user_ids            TEXT[] NOT NULL DEFAULT '{}',           -- 相关成员
    extra               JSONB NOT NULL DEFAULT '{}'::JSONB,     -- 展示字段，结构见 item.py
    embedding           vector({embedding_dimension}),          -- 条目检索向量
    create_time         TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,  -- 创建时间
    update_time         TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,  -- 最近修改时间
    version             BIGINT NOT NULL DEFAULT 1,              -- 条目版本，每次修改加 1
    search_tsv          TSVECTOR GENERATED ALWAYS AS (          -- content 的全文索引，数据库自动维护
        to_tsvector('project_memory.zh', content)
    ) STORED,

    FOREIGN KEY (space_id)
        REFERENCES project_memory.spaces (id) ON DELETE CASCADE,                    -- 删除空间时级联删除条目
    FOREIGN KEY (parent_decision_id)
        REFERENCES project_memory.project_entries (id) ON DELETE CASCADE,            -- 子行随所属决策删除；父行须为 status = 0 的决策，由存储层保证
    CHECK (status <> 2 OR entry_type = 'decision'),                                 -- 只有决策有冲突项
    CHECK ((entry_type = 'decision' AND status <> 0) = (parent_decision_id IS NOT NULL))  -- 决策的旧结论、冲突项必须挂到所属决策
);
-- 按主题读取当前条目（`%s = ANY(topic_ids)`）与条目的主题归属
CREATE INDEX IF NOT EXISTS idx_entries_topic ON project_memory.project_entries USING gin (topic_ids);
-- 空间内按类型、状态、时间筛选（跨主题的条目召回与列表）
CREATE INDEX IF NOT EXISTS idx_entries_space_type ON project_memory.project_entries (space_id, entry_type, status, chat_time);
-- 读取一条决策的旧结论与冲突项
CREATE INDEX IF NOT EXISTS idx_entries_parent     ON project_memory.project_entries (parent_decision_id, status, chat_time) WHERE parent_decision_id IS NOT NULL;
-- 条目向量召回
CREATE INDEX IF NOT EXISTS idx_entries_embedding  ON project_memory.project_entries USING hnsw (embedding vector_cosine_ops);
-- 条目全文召回
CREATE INDEX IF NOT EXISTS idx_entries_search_tsv ON project_memory.project_entries USING gin (search_tsv);

-- 原文：一行保存一条消息某个字段的一个片段，多个 Space 共用一份；由 Add 插件的存储读写
CREATE TABLE IF NOT EXISTS project_memory.messages (
    id                  TEXT PRIMARY KEY,                       -- 行 ID
    project_id          TEXT NOT NULL,                          -- 租户
    conversation_key    TEXT NOT NULL,                          -- 会话 ID；没传时为 task:{task_id}
    message_id          TEXT NOT NULL,                          -- 调用方消息 ID，缺省由受理生成
    message_seq         BIGINT NOT NULL,                        -- 消息会话内序号，受理时分配
    turn_seq            BIGINT NOT NULL,                        -- 会话内 turn 序号，受理时分配
    chunk_seq           INT NOT NULL,                           -- 会话内行序号，按写入顺序分配
    role                TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'tool')),
    agent_id            TEXT,                                   -- 请求的 info.related_id；没传为空
    tool_name           TEXT,                                   -- 工具名
    tool_call_id        TEXT,                                   -- 工具调用 ID
    chunk_kind          TEXT NOT NULL CHECK (chunk_kind IN ('dialog', 'tool', 'code', 'attachment')),
    prefix              TEXT NOT NULL DEFAULT '',               -- 模板前缀：时间、role、工具名或路径
    source_path         TEXT NOT NULL,                          -- /content、/tool_calls/<i>/function/arguments、/attachments/<i>/text
    source_start        INT NOT NULL,                           -- 原字段码点区间起点（含）
    source_end          INT NOT NULL,                           -- 原字段码点区间终点（不含）
    content             TEXT NOT NULL,                          -- 片段正文：原字段切片；注入块已在受理时删除
    token_count         INT NOT NULL,
    attachment          JSONB,                                  -- 仅 attachment 行：附件元数据与解析状态
    embedding           vector({embedding_dimension}),          -- 本行向量
    embed_status        TEXT NOT NULL DEFAULT 'pending' CHECK (embed_status IN ('pending', 'done', 'failed', 'skipped')),
    embed_attempt       INT NOT NULL DEFAULT 0,
    turn_embedding      vector({embedding_dimension}),          -- 所属 turn 的向量，同 turn 各行相同
    turn_embed_status   TEXT NOT NULL DEFAULT 'pending' CHECK (turn_embed_status IN ('pending', 'done', 'failed')),
    turn_embed_attempt  INT NOT NULL DEFAULT 0,
    chat_time           TIMESTAMPTZ NOT NULL,                   -- RFC 3339 日期时间，存为 UTC
    accept_time         TIMESTAMPTZ NOT NULL,                   -- 首次受理时间
    task_id             TEXT NOT NULL,                          -- 首次受理它的 Task
    search_tsv          TSVECTOR GENERATED ALWAYS AS (          -- 前缀加正文的全文索引，数据库自动维护
        to_tsvector('project_memory.zh', prefix || ' ' || content)
    ) STORED,
    create_time         TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    update_time         TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    UNIQUE (project_id, conversation_key, chunk_seq),
    CHECK (source_start <= source_end),
    CHECK ((chunk_kind = 'attachment') = (attachment IS NOT NULL))
);
-- 按会话和消息序号区间判断 space 是否可读、按 Episode 区间取行
CREATE INDEX IF NOT EXISTS idx_messages_range          ON project_memory.messages (project_id, conversation_key, message_seq, chunk_seq);
-- 按 message_id 和字段路径回读原字段
CREATE INDEX IF NOT EXISTS idx_messages_message        ON project_memory.messages (project_id, conversation_key, message_id, source_path, source_start);
-- 按 turn 取消息、数 Episode 内的 turn
CREATE INDEX IF NOT EXISTS idx_messages_turn           ON project_memory.messages (project_id, conversation_key, turn_seq);
-- 行向量召回
CREATE INDEX IF NOT EXISTS idx_messages_embedding      ON project_memory.messages USING hnsw (embedding vector_cosine_ops);
-- turn 向量召回（同一 turn 的各行向量相同，命中后按 turn_seq 去重）
CREATE INDEX IF NOT EXISTS idx_messages_turn_embedding ON project_memory.messages USING hnsw (turn_embedding vector_cosine_ops);
-- 原文全文检索
CREATE INDEX IF NOT EXISTS idx_messages_search_tsv     ON project_memory.messages USING gin (search_tsv);
-- 后台补齐向量
CREATE INDEX IF NOT EXISTS idx_messages_pending        ON project_memory.messages (update_time)
    WHERE embed_status IN ('pending', 'failed') OR turn_embed_status IN ('pending', 'failed');

-- Episode：一个 Space 内同一会话一段连续消息，messages.message_seq 的闭区间；由 Add 插件的存储读写
CREATE TABLE IF NOT EXISTS project_memory.episodes (
    id                  TEXT PRIMARY KEY,                       -- Episode ID
    space_id            TEXT NOT NULL,                          -- 所属空间
    conversation_key    TEXT NOT NULL,                          -- 同 messages
    message_seq_start   BIGINT NOT NULL,                        -- 第一条消息的 message_seq
    message_seq_end     BIGINT NOT NULL,                        -- 最后一条消息的 message_seq
    previous_episode_id TEXT,                                   -- reopen 方案 B：同 Space、同会话的前一个 Episode
    topic_ids           TEXT[] NOT NULL DEFAULT '{}',            -- 归入的主题；空数组表示未归入（一段工作可以推进多个主题）
    episode_summary     TEXT,                                   -- M02 轨迹摘要
    content             TEXT,                                   -- 各 turn 的骨架，S1 写入（每个 turn 前加 [turn N]）；为空表示尚未写出
    first_chat_time     TIMESTAMPTZ NOT NULL,                   -- 第一条消息的 chat_time
    last_chat_time      TIMESTAMPTZ NOT NULL,                   -- 最后一条消息的 chat_time
    embedding           vector({embedding_dimension}),          -- 轨迹摘要向量
    search_tsv          TSVECTOR GENERATED ALWAYS AS (          -- 轨迹摘要的全文索引，数据库自动维护
        to_tsvector('project_memory.zh', COALESCE(episode_summary, ''))
    ) STORED,
    create_time         TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,  -- 建行时间

    FOREIGN KEY (space_id) REFERENCES project_memory.spaces (id) ON DELETE CASCADE,    -- 删除空间时级联删除 Episode
    FOREIGN KEY (previous_episode_id) REFERENCES project_memory.episodes (id) ON DELETE SET NULL,
    -- 主题删除后 Episode 保留；归属写在 topic_ids 里，由存储层在删主题时移除

    CHECK (message_seq_start <= message_seq_end),
    EXCLUDE USING gist (                                        -- 同 Space、同会话区间不重叠
        space_id WITH =, conversation_key WITH =,
        int8range(message_seq_start, message_seq_end, '[]') WITH &&
    )
);
-- reopen：取同 Space、同会话最近的前一个 Episode
CREATE INDEX IF NOT EXISTS idx_episodes_conversation ON project_memory.episodes (space_id, conversation_key, create_time DESC);
-- 按主题列出归入的 Episode
CREATE INDEX IF NOT EXISTS idx_episodes_topic        ON project_memory.episodes USING gin (topic_ids);
-- 删除 Episode 时外键 previous_episode_id（ON DELETE SET NULL）查找引用它的行；没有它清空、删除空间要逐行全表扫描
CREATE INDEX IF NOT EXISTS idx_episodes_previous     ON project_memory.episodes (previous_episode_id) WHERE previous_episode_id IS NOT NULL;
-- 摘要全文检索
CREATE INDEX IF NOT EXISTS idx_episodes_search_tsv   ON project_memory.episodes USING gin (search_tsv);
-- 摘要向量检索
CREATE INDEX IF NOT EXISTS idx_episodes_embedding    ON project_memory.episodes USING hnsw (embedding vector_cosine_ops);

-- Add 任务：一个 Episode 一行，记录它在 Add 各阶段（0 积累中、1 判段、2 抽取、3 主题、4 决策和经验、5 结束、6 失败）的处理状态，与 Episode 同时建行
CREATE TABLE IF NOT EXISTS project_memory.add_jobs (
    episode_id          TEXT PRIMARY KEY,                       -- 关联 episodes.id
    previous_episode_id TEXT REFERENCES project_memory.episodes (id) ON DELETE SET NULL,  -- 领取时的前序，S1 推进时校正拆分后的指向
    space_id            TEXT NOT NULL,                          -- 所属空间；租户经它关联 spaces.project_id 取得
    conversation_key    TEXT NOT NULL,                          -- 同 messages
    user_id             TEXT NOT NULL,                          -- 第一条消息的调用方
    task_ids            TEXT[] NOT NULL,                        -- 消息落在本 Episode 的全部 Task；get/status 按它查
    stage               SMALLINT NOT NULL DEFAULT 0,            -- 0 积累中、1 判段、2 抽取、3 主题、4 决策和经验、5 结束、6 失败；0-5 只增不减
    attempt             INT NOT NULL DEFAULT 0,                 -- 本步失败次数，推进到下一步清零；满 3 次 stage 记为 6
    failed_stage        SMALLINT,                               -- 失败所在步骤；与 stage = 6 同时写入，后继按它在同一会话内等该步及以上
    lease_token         TEXT,                                   -- 当前处理者标识；推进、失败时核对
    lease_until         TIMESTAMPTZ,                            -- 租约到期时间，过期后可被重新领取
    accept_time         TIMESTAMPTZ NOT NULL,                   -- 第一条消息的受理时间；领取顺序，提交时作为 TopicChangeSet.accept_time
    close_due_time      TIMESTAMPTZ,                            -- 积累中的关闭截止；关闭后为空
    next_retry_time     TIMESTAMPTZ,                            -- 可重试情况下的重投时间；为空表示随时可领
    drafts              JSONB NOT NULL DEFAULT '[]'::JSONB,     -- S2 的 Draft 数组，存储层不解析
    organize_result     JSONB,                                  -- 各阶段交接的处理数据，结构由算法维护，存储层不解析
    topic_ids           TEXT[] NOT NULL DEFAULT '{}',           -- 提交回执：写入或新建的主题；get/status 的 memory_ids
    stage_events        JSONB NOT NULL DEFAULT '[]'::JSONB CHECK (jsonb_typeof(stage_events) = 'array'),
    error               JSONB,                                  -- 最近一次错误（PipelineError）；stage = 6 时为最终错误
    update_time         TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,  -- 最近一次更新时间

    CONSTRAINT add_jobs_stage_check CHECK (stage BETWEEN 0 AND 6),
    FOREIGN KEY (episode_id) REFERENCES project_memory.episodes (id) ON DELETE CASCADE            -- Episode 删除时级联删除
);
-- 同 Space、同会话同时只有一个积累中的 Episode
CREATE UNIQUE INDEX IF NOT EXISTS uq_add_jobs_open        ON project_memory.add_jobs (space_id, conversation_key) WHERE stage = 0;
-- get/status：按 Task 找 Episode
CREATE INDEX IF NOT EXISTS idx_add_jobs_tasks             ON project_memory.add_jobs USING gin (task_ids);
-- 定时关段：到期的积累中 Episode
CREATE INDEX IF NOT EXISTS idx_add_jobs_close_due         ON project_memory.add_jobs (close_due_time) WHERE stage = 0;
-- 到期重投
CREATE INDEX IF NOT EXISTS idx_add_jobs_retry             ON project_memory.add_jobs (next_retry_time) WHERE next_retry_time IS NOT NULL;
-- 列出 Default Topic 中暂存的 Episode（已结束、没有归入主题、有 draft）
CREATE INDEX IF NOT EXISTS idx_add_jobs_staged            ON project_memory.add_jobs (space_id, accept_time) WHERE stage = 5 AND topic_ids = '{}' AND drafts <> '[]'::JSONB;
-- worker 领取：领取 SQL 里 stage 写成常量（每个线程池一份），用绑定参数时通用执行计划用不上这个部分索引。
-- 删除前序 Episode 时避免逐行扫描任务表
CREATE INDEX IF NOT EXISTS idx_add_jobs_previous          ON project_memory.add_jobs (previous_episode_id) WHERE previous_episode_id IS NOT NULL;
-- stage 1、3、4 领取时通过任务表自身的前序关系判断能否推进
CREATE INDEX IF NOT EXISTS idx_add_jobs_ready             ON project_memory.add_jobs (stage, accept_time, episode_id) WHERE stage BETWEEN 1 AND 4;
-- 每用户在途上限：领取时按 user_id 分组统计正在跑的段数；两列都在索引里，分组不必回表
CREATE INDEX IF NOT EXISTS idx_add_jobs_inflight          ON project_memory.add_jobs (user_id, lease_until) WHERE lease_until IS NOT NULL;
-- Formation 发现待恢复的空间，并按 episode_id 顺序读取空间内的计划
CREATE INDEX IF NOT EXISTS idx_add_jobs_formation_plan    ON project_memory.add_jobs (space_id, episode_id) WHERE organize_result ? 'formation_plan';
