from __future__ import annotations


CURRENT_SCHEMA_VERSION = 7


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS server_metadata (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS blobs (
  id TEXT PRIMARY KEY,
  path TEXT NOT NULL,
  mime_type TEXT NOT NULL DEFAULT 'text/plain; charset=utf-8',
  compression TEXT NOT NULL DEFAULT 'gzip',
  byte_size INTEGER NOT NULL,
  stored_size INTEGER NOT NULL,
  char_count INTEGER,
  created_at INTEGER NOT NULL,
  last_accessed_at INTEGER
);

CREATE TABLE IF NOT EXISTS pending_blob_reclaims (
  blob_id TEXT PRIMARY KEY REFERENCES blobs(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS conversations (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  root_node_id TEXT,
  current_node_id TEXT,
  project_id TEXT,
  provider_id TEXT,
  model_id TEXT,
  reasoning_effort TEXT,
  thinking_enabled INTEGER,
  multi_agent_mode TEXT NOT NULL DEFAULT 'explicit_request_only',
  workspace_json TEXT,
  settings_json TEXT,
  deleted_at REAL,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_conversations_deleted
  ON conversations(deleted_at, id) WHERE deleted_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS conversation_attachments (
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  filename TEXT NOT NULL,
  blob_id TEXT NOT NULL REFERENCES blobs(id),
  PRIMARY KEY (conversation_id, filename)
);
CREATE INDEX IF NOT EXISTS idx_conversation_attachments_blob
  ON conversation_attachments(blob_id);

CREATE TABLE IF NOT EXISTS nodes (
  id TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  parent_id TEXT REFERENCES nodes(id) ON DELETE CASCADE,
  child_order INTEGER NOT NULL DEFAULT 0,
  depth INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  UNIQUE(conversation_id, id),
  FOREIGN KEY (conversation_id, parent_id) REFERENCES nodes(conversation_id, id)
);

CREATE INDEX IF NOT EXISTS idx_nodes_conversation_parent
  ON nodes(conversation_id, parent_id, child_order);
CREATE INDEX IF NOT EXISTS idx_nodes_parent ON nodes(parent_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_nodes_single_root_per_conversation
  ON nodes(conversation_id)
  WHERE parent_id IS NULL;
CREATE INDEX IF NOT EXISTS idx_nodes_conversation_depth
  ON nodes(conversation_id, depth);

CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  journal_key TEXT NOT NULL,
  idempotency_key TEXT,
  request_fingerprint TEXT,
  created_at REAL NOT NULL,
  committed_at REAL,
  UNIQUE(conversation_id, id),
  UNIQUE(journal_key),
  CHECK (
    (idempotency_key IS NULL AND request_fingerprint IS NULL)
    OR
    (idempotency_key IS NOT NULL AND request_fingerprint IS NOT NULL)
  )
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_idempotency_key
  ON runs(idempotency_key)
  WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_runs_conversation_committed_created
  ON runs(conversation_id, committed_at, created_at);

CREATE TABLE IF NOT EXISTS node_runs (
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
  run_id TEXT NOT NULL UNIQUE REFERENCES runs(id) ON DELETE CASCADE,
  ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
  PRIMARY KEY (conversation_id, node_id, ordinal),
  FOREIGN KEY (conversation_id, node_id) REFERENCES nodes(conversation_id, id),
  FOREIGN KEY (conversation_id, run_id) REFERENCES runs(conversation_id, id)
);

CREATE INDEX IF NOT EXISTS idx_node_runs_conversation_node_ordinal
  ON node_runs(conversation_id, node_id, ordinal);

CREATE TABLE IF NOT EXISTS run_records (
  run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  record_index INTEGER NOT NULL CHECK (record_index >= 0),
  record_type TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  PRIMARY KEY (run_id, record_index)
);

CREATE INDEX IF NOT EXISTS idx_run_records_type_run_index
  ON run_records(record_type, run_id, record_index);

CREATE TABLE IF NOT EXISTS conversation_goals (
  conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
  goal_id TEXT NOT NULL UNIQUE,
  node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
  objective TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('active', 'paused', 'blocked', 'usage_limited', 'budget_limited', 'complete')),
  token_budget INTEGER CHECK(token_budget > 0),
  tokens_used INTEGER NOT NULL DEFAULT 0,
  time_used_seconds REAL NOT NULL DEFAULT 0,
  active_since REAL,
  revision INTEGER NOT NULL DEFAULT 0,
  no_progress_turns INTEGER NOT NULL DEFAULT 0,
  reason TEXT NOT NULL DEFAULT '',
  settings_json TEXT NOT NULL,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS queued_messages (
  ordinal INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT NOT NULL UNIQUE,
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  request_json TEXT NOT NULL,
  blocking_run_ids_json TEXT NOT NULL,
  request_fingerprint TEXT NOT NULL,
  dispatched_run_id TEXT REFERENCES runs(id) ON DELETE CASCADE,
  error TEXT
);
CREATE INDEX IF NOT EXISTS idx_queued_messages_conversation ON queued_messages(conversation_id, ordinal);

CREATE TABLE IF NOT EXISTS goal_run_usage (
  goal_id TEXT NOT NULL REFERENCES conversation_goals(goal_id) ON DELETE CASCADE,
  run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  record_index INTEGER NOT NULL DEFAULT -1,
  PRIMARY KEY(goal_id, run_id)
);

CREATE TABLE IF NOT EXISTS run_blob_refs (
  run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  blob_id TEXT NOT NULL REFERENCES blobs(id),
  PRIMARY KEY (run_id, blob_id)
);
CREATE INDEX IF NOT EXISTS idx_run_blob_refs_blob ON run_blob_refs(blob_id, run_id);

CREATE TABLE IF NOT EXISTS plans (
  id TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  status TEXT NOT NULL,
  entered_node_id TEXT REFERENCES nodes(id) ON DELETE SET NULL,
  entered_run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
  approved_run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
  question_tool_call_id TEXT,
  exit_tool_call_id TEXT,
  blocking_node_id TEXT REFERENCES nodes(id) ON DELETE SET NULL,
  blocking_run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
  previous_permission_mode TEXT NOT NULL DEFAULT 'modify_only',
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  approved_at INTEGER,
  rejected_at INTEGER,
  UNIQUE(conversation_id, id),
  FOREIGN KEY (conversation_id, entered_node_id)
    REFERENCES nodes(conversation_id, id),
  FOREIGN KEY (conversation_id, entered_run_id)
    REFERENCES runs(conversation_id, id),
  FOREIGN KEY (conversation_id, approved_run_id)
    REFERENCES runs(conversation_id, id),
  FOREIGN KEY (conversation_id, blocking_node_id)
    REFERENCES nodes(conversation_id, id),
  FOREIGN KEY (conversation_id, blocking_run_id)
    REFERENCES runs(conversation_id, id)
);

CREATE INDEX IF NOT EXISTS idx_plans_conversation_status
  ON plans(conversation_id, status, updated_at);

CREATE TABLE IF NOT EXISTS active_tasks (
  conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
  generation_id TEXT NOT NULL UNIQUE,
  revision INTEGER NOT NULL DEFAULT 0,
  title TEXT NOT NULL,
  detail_inline TEXT,
  detail_blob_id TEXT REFERENCES blobs(id),
  created_by_run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
  created_by_tool_call_id TEXT,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  UNIQUE(conversation_id, generation_id),
  FOREIGN KEY (conversation_id, created_by_run_id)
    REFERENCES runs(conversation_id, id)
);

CREATE TABLE IF NOT EXISTS active_task_steps (
  conversation_id TEXT NOT NULL REFERENCES active_tasks(conversation_id) ON DELETE CASCADE,
  position INTEGER NOT NULL CHECK (position > 0),
  title TEXT NOT NULL,
  detail_inline TEXT,
  detail_blob_id TEXT REFERENCES blobs(id),
  status TEXT NOT NULL CHECK (status IN ('pending', 'blocked', 'completed')),
  evidence_run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
  evidence_summary TEXT NOT NULL DEFAULT '',
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (conversation_id, position),
  FOREIGN KEY (conversation_id, evidence_run_id)
    REFERENCES runs(conversation_id, id)
);

CREATE INDEX IF NOT EXISTS idx_active_tasks_blob ON active_tasks(detail_blob_id);
CREATE INDEX IF NOT EXISTS idx_active_task_steps_blob ON active_task_steps(detail_blob_id);

CREATE TABLE IF NOT EXISTS active_task_step_stages (
  conversation_id TEXT NOT NULL,
  position INTEGER NOT NULL,
  stage TEXT NOT NULL,
  PRIMARY KEY (conversation_id, position),
  FOREIGN KEY (conversation_id, position)
    REFERENCES active_task_steps(conversation_id, position) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS task_run_bindings (
  run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  task_generation_id TEXT NOT NULL,
  step_position INTEGER NOT NULL CHECK (step_position > 0),
  base_revision INTEGER NOT NULL,
  created_at INTEGER NOT NULL,
  FOREIGN KEY (conversation_id, run_id) REFERENCES runs(conversation_id, id),
  FOREIGN KEY (conversation_id, task_generation_id)
    REFERENCES active_tasks(conversation_id, generation_id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_task_run_bindings_conversation
  ON task_run_bindings(conversation_id);

CREATE TABLE IF NOT EXISTS task_notifications (
  id TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  source_run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  source_run_kind TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL CHECK (
    status IN (
      'unbound',
      'bound',
      'delivering',
      'delivered',
      'delivery_failed',
      'delivery_cancelled'
    )
  ),
  summary TEXT NOT NULL DEFAULT '',
  content TEXT NOT NULL DEFAULT '',
  delivery_node_id TEXT REFERENCES nodes(id) ON DELETE SET NULL,
  delivery_run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  UNIQUE(conversation_id, id),
  FOREIGN KEY (conversation_id, source_run_id)
    REFERENCES runs(conversation_id, id),
  FOREIGN KEY (conversation_id, delivery_node_id)
    REFERENCES nodes(conversation_id, id),
  FOREIGN KEY (conversation_id, delivery_run_id)
    REFERENCES runs(conversation_id, id)
);

CREATE INDEX IF NOT EXISTS idx_task_notifications_conversation_status
  ON task_notifications(conversation_id, status, updated_at);
CREATE INDEX IF NOT EXISTS idx_task_notifications_delivery_node
  ON task_notifications(delivery_node_id, updated_at);

-- 物理删除按外键定位引用行，不能为每个运行扫描其他对话的业务表。
CREATE INDEX IF NOT EXISTS idx_node_runs_node ON node_runs(node_id);
CREATE INDEX IF NOT EXISTS idx_plans_entered_node ON plans(entered_node_id);
CREATE INDEX IF NOT EXISTS idx_plans_blocking_node ON plans(blocking_node_id);
CREATE INDEX IF NOT EXISTS idx_plans_entered_run ON plans(entered_run_id);
CREATE INDEX IF NOT EXISTS idx_plans_approved_run ON plans(approved_run_id);
CREATE INDEX IF NOT EXISTS idx_plans_blocking_run ON plans(blocking_run_id);
CREATE INDEX IF NOT EXISTS idx_active_tasks_created_run ON active_tasks(created_by_run_id);
CREATE INDEX IF NOT EXISTS idx_active_task_steps_evidence_run ON active_task_steps(evidence_run_id);
CREATE INDEX IF NOT EXISTS idx_task_notifications_source_run ON task_notifications(source_run_id);
CREATE INDEX IF NOT EXISTS idx_task_notifications_delivery_run ON task_notifications(delivery_run_id);

CREATE TABLE IF NOT EXISTS usage_stats (
  model_id TEXT NOT NULL,
  day TEXT NOT NULL,
  calls INTEGER NOT NULL DEFAULT 0,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  total_tokens INTEGER NOT NULL DEFAULT 0,
  cache_hit_tokens INTEGER NOT NULL DEFAULT 0,
  cache_context_tokens INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL,
  PRIMARY KEY (model_id, day)
);
"""
