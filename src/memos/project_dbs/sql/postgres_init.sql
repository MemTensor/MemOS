-- Project memory storage in PostgreSQL with pgvector, following the project memory schema review.
-- Statements are idempotent through IF NOT EXISTS or explicit existence checks.
-- A privileged account must install these extensions first. PostgresProjectDB checks at startup.
--   CREATE EXTENSION IF NOT EXISTS vector;       -- Vector columns and HNSW indexes
--   CREATE EXTENSION IF NOT EXISTS btree_gist;   -- Non-overlapping Episode ranges
--   CREATE EXTENSION IF NOT EXISTS zhparser;     -- Required only for zhparser tokenization
-- PostgresProjectDB substitutes the vector dimension (normally 1024) and text search configuration.

CREATE SCHEMA IF NOT EXISTS project_memory;

-- Chinese tokenization uses zhparser in production. Local tests can use COPY = simple.
{text_search_config}

-- Spaces
CREATE TABLE IF NOT EXISTS project_memory.spaces (
    id              TEXT PRIMARY KEY,                       -- Public space_id
    project_id      TEXT NOT NULL,                          -- Developer project that owns the Space
    space_name      TEXT NOT NULL,                          -- Display name, not necessarily unique
    instructions    TEXT,                                   -- Optional instructions for organizing this Space
    create_time     TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    update_time     TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    clear_time      TIMESTAMPTZ,                            -- Last clear time. Jobs accepted earlier cannot write back.
    -- Internal columns managed by the Add plugin
    resource_bindings   JSONB NOT NULL DEFAULT '[]'::JSONB, -- Registered repositories and document sources
    last_formation_time TIMESTAMPTZ,                        -- Most recent Formation time
    formation_version   BIGINT NOT NULL DEFAULT 0           -- Legacy counter incremented only when clearing the Space
);
-- List Spaces by project
CREATE INDEX IF NOT EXISTS idx_spaces_project ON project_memory.spaces (project_id);

-- Topics
CREATE TABLE IF NOT EXISTS project_memory.topics (
    id                  TEXT PRIMARY KEY,                       -- Storage-generated Topic ID with a topic_ prefix
    space_id            TEXT NOT NULL,                          -- Owning Space
    topic_name          TEXT NOT NULL,                          -- Name
    topic_summary       TEXT NOT NULL,                          -- Summary
    topic_description   TEXT NOT NULL,                          -- Description

    sources             JSONB NOT NULL DEFAULT '[]'::JSONB,     -- Display-only list of {conversation_id, user_id, agent_id}
    conversation_ids    TEXT[] NOT NULL DEFAULT '{}',           -- Nonempty conversation IDs derived and saved with sources

    extra               JSONB NOT NULL DEFAULT '{}'::JSONB,     -- Extension fields written by Add, including committed_at
    embedding           vector({embedding_dimension}),          -- Topic retrieval vector
    version             BIGINT NOT NULL DEFAULT 1,              -- Optimistic lock incremented on Topic or entry changes. update_decision bumps only the entry version (see base.py).
    search_tsv          TSVECTOR GENERATED ALWAYS AS (          -- Database-maintained full-text index of name, summary and description
        to_tsvector('project_memory.zh', topic_name || ' ' || topic_summary || ' ' || topic_description)
    ) STORED,
    first_chat_time     TIMESTAMPTZ NOT NULL,                   -- First message time in the first Episode
    last_chat_time      TIMESTAMPTZ NOT NULL,                   -- Last message time in the latest Episode
    create_time         TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,  -- Server time at insertion
    update_time         TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,  -- Server time refreshed on every Topic write
    commit_time         TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,  -- Server time at the last commit

    anchors             JSONB NOT NULL DEFAULT '[]'::JSONB,     -- Associated anchors (structure pending algorithm review)
    anchor_keys         TEXT[] NOT NULL DEFAULT '{}',           -- Retrieval keys derived and saved with anchors

    UNIQUE (space_id, id),                                      -- Allows a same-Space foreign key from entries
    FOREIGN KEY (space_id) REFERENCES project_memory.spaces (id) ON DELETE CASCADE   -- Deleting a Space removes its Topics.
);
-- Page through a Space by update time
CREATE INDEX IF NOT EXISTS idx_topics_space_updated ON project_memory.topics (space_id, update_time DESC, id);
-- Page through a Space by last_chat_time
CREATE INDEX IF NOT EXISTS idx_topics_space_last_chat   ON project_memory.topics (space_id, last_chat_time DESC, id);
-- Recall from the same conversation and prioritize conversation_id in search (conversation_ids @> ARRAY[:conversation_id])
CREATE INDEX IF NOT EXISTS idx_topics_conversation_ids  ON project_memory.topics USING gin (conversation_ids);
-- Topic vector retrieval
CREATE INDEX IF NOT EXISTS idx_topics_embedding         ON project_memory.topics USING hnsw (embedding vector_cosine_ops);
-- Topic full-text retrieval
CREATE INDEX IF NOT EXISTS idx_topics_search_tsv        ON project_memory.topics USING gin (search_tsv);
-- Anchor retrieval (pending algorithm review)
CREATE INDEX IF NOT EXISTS idx_topics_anchor_keys       ON project_memory.topics USING gin (anchor_keys);

-- One row per decision, experience or timeline event. Archived decisions (status 1) and conflicts (status 2) are child rows.
-- Multiple Topics may cite the same conclusion, so topic_ids is an array rather than a single foreign key.
CREATE TABLE IF NOT EXISTS project_memory.project_entries (
    id                  TEXT PRIMARY KEY,                       -- Entry ID for direct lookup
    topic_ids           TEXT[] NOT NULL DEFAULT '{}',           -- Assigned Topics, empty until filed
    space_id            TEXT NOT NULL,                          -- Owning Space
    entry_type          TEXT NOT NULL CHECK (entry_type IN ('decision', 'experience', 'timeline')),
    status              SMALLINT NOT NULL DEFAULT 0 CHECK (status IN (0, 1, 2)),  -- 0 active / 1 archived / 2 conflict
    parent_decision_id  TEXT,                                   -- Parent ID for archived or conflicting decisions
    content             TEXT NOT NULL,                          -- Experience cards generate separate retrieval text and display summaries.
    chat_time           TIMESTAMPTZ NOT NULL,                   -- Event time from the corresponding message
    user_ids            TEXT[] NOT NULL DEFAULT '{}',           -- Members involved
    extra               JSONB NOT NULL DEFAULT '{}'::JSONB,     -- Display fields defined in item.py
    embedding           vector({embedding_dimension}),          -- Entry retrieval vector
    create_time         TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,  -- Creation time
    update_time         TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,  -- Last modification time
    version             BIGINT NOT NULL DEFAULT 1,              -- Incremented on each change
    search_tsv          TSVECTOR GENERATED ALWAYS AS (          -- Database-maintained full-text index of content
        to_tsvector('project_memory.zh', content)
    ) STORED,

    FOREIGN KEY (space_id)
        REFERENCES project_memory.spaces (id) ON DELETE CASCADE,                    -- Deleting a Space removes its entries.
    FOREIGN KEY (parent_decision_id)
        REFERENCES project_memory.project_entries (id) ON DELETE CASCADE,            -- Children follow parent deletions. Storage requires a status 0 parent decision.
    CHECK (status <> 2 OR entry_type = 'decision'),                                 -- Only decisions can have conflicts.
    CHECK ((entry_type = 'decision' AND status <> 0) = (parent_decision_id IS NOT NULL))  -- Archived and conflicting decisions require a parent.
);
-- Read current entries by Topic (%s = ANY(topic_ids)) and look up Topic membership
CREATE INDEX IF NOT EXISTS idx_entries_topic ON project_memory.project_entries USING gin (topic_ids);
-- Retrieve or list entries across Topics by type, status and time within a Space
CREATE INDEX IF NOT EXISTS idx_entries_space_type ON project_memory.project_entries (space_id, entry_type, status, chat_time);
-- Read archived conclusions and conflicts for a decision
CREATE INDEX IF NOT EXISTS idx_entries_parent     ON project_memory.project_entries (parent_decision_id, status, chat_time) WHERE parent_decision_id IS NOT NULL;
-- Entry vector retrieval
CREATE INDEX IF NOT EXISTS idx_entries_embedding  ON project_memory.project_entries USING hnsw (embedding vector_cosine_ops);
-- Entry full-text retrieval
CREATE INDEX IF NOT EXISTS idx_entries_search_tsv ON project_memory.project_entries USING gin (search_tsv);

-- Add stores one chunk of a message field per row. Spaces share the source rows.
CREATE TABLE IF NOT EXISTS project_memory.messages (
    id                  TEXT PRIMARY KEY,                       -- Row ID
    project_id          TEXT NOT NULL,                          -- Tenant
    conversation_key    TEXT NOT NULL,                          -- Conversation ID or task:{task_id} if omitted
    message_id          TEXT NOT NULL,                          -- Caller-supplied ID or one generated at acceptance
    message_seq         BIGINT NOT NULL,                        -- Message sequence in this conversation, assigned at acceptance
    turn_seq            BIGINT NOT NULL,                        -- Turn sequence in this conversation, assigned at acceptance
    chunk_seq           INT NOT NULL,                           -- Row sequence in conversation write order
    role                TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'tool')),
    agent_id            TEXT,                                   -- Request info.related_id if supplied
    tool_name           TEXT,                                   -- Tool name
    tool_call_id        TEXT,                                   -- Tool call ID
    chunk_kind          TEXT NOT NULL CHECK (chunk_kind IN ('dialog', 'tool', 'code', 'attachment')),
    prefix              TEXT NOT NULL DEFAULT '',               -- Template prefix with time, role, tool name or path
    source_path         TEXT NOT NULL,                          -- /content, /tool_calls/<i>/function/arguments, /attachments/<i>/text
    source_start        INT NOT NULL,                           -- Inclusive start offset in source code points
    source_end          INT NOT NULL,                           -- Exclusive end offset in source code points
    content             TEXT NOT NULL,                          -- Source slice after removing injected blocks at acceptance
    token_count         INT NOT NULL,
    attachment          JSONB,                                  -- Attachment metadata and parsing status for attachment rows only
    embedding           vector({embedding_dimension}),          -- Row vector
    embed_status        TEXT NOT NULL DEFAULT 'pending' CHECK (embed_status IN ('pending', 'done', 'failed', 'skipped')),
    embed_attempt       INT NOT NULL DEFAULT 0,
    turn_embedding      vector({embedding_dimension}),          -- Turn vector shared by all rows in the Turn
    turn_embed_status   TEXT NOT NULL DEFAULT 'pending' CHECK (turn_embed_status IN ('pending', 'done', 'failed')),
    turn_embed_attempt  INT NOT NULL DEFAULT 0,
    chat_time           TIMESTAMPTZ NOT NULL,                   -- RFC 3339 timestamp stored in UTC
    accept_time         TIMESTAMPTZ NOT NULL,                   -- First acceptance time
    task_id             TEXT NOT NULL,                          -- Task that first accepted this message
    search_tsv          TSVECTOR GENERATED ALWAYS AS (          -- Database-maintained full-text index of prefix and content
        to_tsvector('project_memory.zh', prefix || ' ' || content)
    ) STORED,
    create_time         TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    update_time         TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    UNIQUE (project_id, conversation_key, chunk_seq),
    CHECK (source_start <= source_end),
    CHECK ((chunk_kind = 'attachment') = (attachment IS NOT NULL))
);
-- Check Space access by conversation and message range and fetch rows by Episode range
CREATE INDEX IF NOT EXISTS idx_messages_range          ON project_memory.messages (project_id, conversation_key, message_seq, chunk_seq);
-- Reconstruct a source field by message_id and field path
CREATE INDEX IF NOT EXISTS idx_messages_message        ON project_memory.messages (project_id, conversation_key, message_id, source_path, source_start);
-- Fetch Turn messages and count Turns within an Episode
CREATE INDEX IF NOT EXISTS idx_messages_turn           ON project_memory.messages (project_id, conversation_key, turn_seq);
-- Row vector retrieval
CREATE INDEX IF NOT EXISTS idx_messages_embedding      ON project_memory.messages USING hnsw (embedding vector_cosine_ops);
-- Turn vector retrieval. Deduplicate identical Turn vectors by turn_seq after retrieval.
CREATE INDEX IF NOT EXISTS idx_messages_turn_embedding ON project_memory.messages USING hnsw (turn_embedding vector_cosine_ops);
-- Full-text search over source messages
CREATE INDEX IF NOT EXISTS idx_messages_search_tsv     ON project_memory.messages USING gin (search_tsv);
-- Fill missing vectors in the background
CREATE INDEX IF NOT EXISTS idx_messages_pending        ON project_memory.messages (update_time)
    WHERE embed_status IN ('pending', 'failed') OR turn_embed_status IN ('pending', 'failed');

-- Add stores each Episode as an inclusive range of messages.message_seq in one Space and conversation.
CREATE TABLE IF NOT EXISTS project_memory.episodes (
    id                  TEXT PRIMARY KEY,                       -- Episode ID
    space_id            TEXT NOT NULL,                          -- Owning Space
    conversation_key    TEXT NOT NULL,                          -- Same key as messages
    message_seq_start   BIGINT NOT NULL,                        -- First message_seq
    message_seq_end     BIGINT NOT NULL,                        -- Last message_seq
    previous_episode_id TEXT,                                   -- Reopen option B links the previous Episode in the same Space and conversation.
    topic_ids           TEXT[] NOT NULL DEFAULT '{}',            -- Assigned Topics. An Episode can advance multiple Topics or remain unassigned.
    episode_summary     TEXT,                                   -- M02 timeline summary
    content             TEXT,                                   -- S1 Turn skeletons prefixed with [turn N], empty until written
    first_chat_time     TIMESTAMPTZ NOT NULL,                   -- First message time
    last_chat_time      TIMESTAMPTZ NOT NULL,                   -- Last message time
    embedding           vector({embedding_dimension}),          -- Timeline summary vector
    search_tsv          TSVECTOR GENERATED ALWAYS AS (          -- Database-maintained full-text index of the timeline summary
        to_tsvector('project_memory.zh', COALESCE(episode_summary, ''))
    ) STORED,
    create_time         TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,  -- Row creation time

    FOREIGN KEY (space_id) REFERENCES project_memory.spaces (id) ON DELETE CASCADE,    -- Deleting a Space removes its Episodes.
    FOREIGN KEY (previous_episode_id) REFERENCES project_memory.episodes (id) ON DELETE SET NULL,
    -- Episodes survive Topic deletion. Storage removes the deleted ID from topic_ids.

    CHECK (message_seq_start <= message_seq_end),
    EXCLUDE USING gist (                                        -- Disallow overlapping ranges in a Space and conversation.
        space_id WITH =, conversation_key WITH =,
        int8range(message_seq_start, message_seq_end, '[]') WITH &&
    )
);
-- Reopen the latest preceding Episode in the same Space and conversation
CREATE INDEX IF NOT EXISTS idx_episodes_conversation ON project_memory.episodes (space_id, conversation_key, create_time DESC);
-- List Episodes by assigned Topic
CREATE INDEX IF NOT EXISTS idx_episodes_topic        ON project_memory.episodes USING gin (topic_ids);
-- Find previous_episode_id references for ON DELETE SET NULL without a full scan per Episode during Space deletion or clearing
CREATE INDEX IF NOT EXISTS idx_episodes_previous     ON project_memory.episodes (previous_episode_id) WHERE previous_episode_id IS NOT NULL;
-- Full-text search over summaries
CREATE INDEX IF NOT EXISTS idx_episodes_search_tsv   ON project_memory.episodes USING gin (search_tsv);
-- Summary vector retrieval
CREATE INDEX IF NOT EXISTS idx_episodes_embedding    ON project_memory.episodes USING hnsw (embedding vector_cosine_ops);

-- Add creates one job per Episode at insertion and tracks its processing stage.
CREATE TABLE IF NOT EXISTS project_memory.add_jobs (
    episode_id          TEXT PRIMARY KEY,                       -- Associated episodes.id
    previous_episode_id TEXT REFERENCES project_memory.episodes (id) ON DELETE SET NULL,  -- Predecessor at claim time, corrected by S1 after a split
    space_id            TEXT NOT NULL,                          -- Owning Space, linked to the tenant through spaces.project_id
    conversation_key    TEXT NOT NULL,                          -- Same key as messages
    user_id             TEXT NOT NULL,                          -- Caller for the first message
    task_ids            TEXT[] NOT NULL,                        -- All Tasks contributing messages to the Episode, used by get/status
    stage               SMALLINT NOT NULL DEFAULT 0,            -- 0 accumulating, 1 segmentation, 2 extraction, 3 Topics, 4 decisions and experiences, 5 done, 6 failed. Stages 0-5 advance monotonically.
    attempt             INT NOT NULL DEFAULT 0,                 -- Failures in this stage. Reset on advancement and mark stage 6 after three failures.
    failed_stage        SMALLINT,                               -- Set with stage 6 so successors in the conversation wait at this stage and above.
    lease_token         TEXT,                                   -- Worker token checked on advancement or failure
    lease_until         TIMESTAMPTZ,                            -- Expiration time after which the job can be reclaimed
    accept_time         TIMESTAMPTZ NOT NULL,                   -- First message acceptance time for claim ordering and TopicChangeSet.accept_time
    close_due_time      TIMESTAMPTZ,                            -- Close deadline while accumulating, cleared on closure
    next_retry_time     TIMESTAMPTZ,                            -- Retry time, null when immediately claimable
    drafts              JSONB NOT NULL DEFAULT '[]'::JSONB,     -- Opaque array of S2 drafts
    organize_result     JSONB,                                  -- Opaque data passed between stages and managed by the algorithm
    topic_ids           TEXT[] NOT NULL DEFAULT '{}',           -- Written or created Topics returned as memory_ids by get/status
    stage_events        JSONB NOT NULL DEFAULT '[]'::JSONB CHECK (jsonb_typeof(stage_events) = 'array'),
    error               JSONB,                                  -- Most recent PipelineError, final at stage 6
    update_time         TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,  -- Last update time

    CONSTRAINT add_jobs_stage_check CHECK (stage BETWEEN 0 AND 6),
    FOREIGN KEY (episode_id) REFERENCES project_memory.episodes (id) ON DELETE CASCADE            -- Deleting an Episode removes its job.
);
-- Only one accumulating Episode per Space and conversation
CREATE UNIQUE INDEX IF NOT EXISTS uq_add_jobs_open        ON project_memory.add_jobs (space_id, conversation_key) WHERE stage = 0;
-- Find Episodes by Task for get/status
CREATE INDEX IF NOT EXISTS idx_add_jobs_tasks             ON project_memory.add_jobs USING gin (task_ids);
-- Find accumulating Episodes due for closure
CREATE INDEX IF NOT EXISTS idx_add_jobs_close_due         ON project_memory.add_jobs (close_due_time) WHERE stage = 0;
-- Find retries that are due
CREATE INDEX IF NOT EXISTS idx_add_jobs_retry             ON project_memory.add_jobs (next_retry_time) WHERE next_retry_time IS NOT NULL;
-- List staged Episodes in the default Topic (finished with drafts but no assigned Topic)
CREATE INDEX IF NOT EXISTS idx_add_jobs_staged            ON project_memory.add_jobs (space_id, accept_time) WHERE stage = 5 AND topic_ids = '{}' AND drafts <> '[]'::JSONB;
-- Worker claims use a constant stage per thread pool so generic parameterized plans can use this partial index.
-- Avoid scanning every job when deleting a predecessor
CREATE INDEX IF NOT EXISTS idx_add_jobs_previous          ON project_memory.add_jobs (previous_episode_id) WHERE previous_episode_id IS NOT NULL;
-- Stages 1, 3 and 4 check job predecessors before advancing.
CREATE INDEX IF NOT EXISTS idx_add_jobs_ready             ON project_memory.add_jobs (stage, accept_time, episode_id) WHERE stage BETWEEN 1 AND 4;
-- Count running Episodes per user at claim time. Both columns are covered for index-only grouping.
CREATE INDEX IF NOT EXISTS idx_add_jobs_inflight          ON project_memory.add_jobs (user_id, lease_until) WHERE lease_until IS NOT NULL;
-- Find Spaces awaiting Formation recovery and read their plans in episode_id order
CREATE INDEX IF NOT EXISTS idx_add_jobs_formation_plan    ON project_memory.add_jobs (space_id, episode_id) WHERE organize_result ? 'formation_plan';
