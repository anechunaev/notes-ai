export interface Citation {
  n: number;
  chunk_id: string;
  note_id: string;
  path: string;
  title: string;
  heading_path: string[];
  line_start: number;
  line_end: number;
  chunk_hash: string;
}

export interface Message {
  id: string;
  session_id: string;
  role: "user" | "assistant" | "tool" | "system";
  content: string;
  citations: Citation[] | null;
  meta: Record<string, unknown>;
  status: "queued" | "done" | "failed";
  run_id: string | null;
  created_at: string;
  feedback?: Rating | null;
}

export type Rating = "up" | "down";

export interface Session {
  id: string;
  title: string | null;
  origin_client_id: string | null;
  origin_kind?: string | null;
  kind?: "chat" | "tools";
  status: "active" | "archived";
  created_at: string;
  updated_at: string;
  active_run_id?: string | null;
  last_event_id?: number;
}

export interface Note {
  path: string;
  title: string;
  content: string;
  content_hash: string;
  mtime: string;
}

/** A session event from the WebSocket. Transient events (token deltas) have `id: null`. */
export interface SessionEvent {
  id: number | null;
  session_id: string;
  type: string;
  payload: Record<string, any>;
  created_at?: string;
}

/** What an approval card shows. Computed by the server from the real file, never by the LLM. */
export interface ApprovalPreview {
  tool: string;
  tier: string;
  path?: string;
  new_path?: string;
  paths?: string[];
  diff?: string;
  added?: number;
  removed?: number;
  content?: string;
  truncated?: boolean;
  bytes?: number;
  lines?: number;
  backlinks?: string[];
  action?: string;
  reason?: string;
}

export interface Approval {
  id: string;
  run_id: string;
  session_id: string;
  tool: string;
  args_hash: string;
  preview: ApprovalPreview;
  status: "pending" | "approved" | "rejected" | "expired" | "stale";
  requested_by_client: string | null;
  decided_by_client: string | null;
  decided_at: string | null;
  comment: string | null;
  created_at: string;
  expires_at: string;
}

/** An applied change as carried in `message.meta.changes`. */
export interface ChangeRef {
  tool: string;
  change_id: string;
  path: string;
  new_path?: string;
  undone?: string;
}

/** A row of the Activity feed (`GET /changes`). */
export interface Change {
  change_id: string;
  path: string;
  new_path: string | null;
  reason: "create" | "edit" | "move" | "delete" | "undo";
  run_id: string | null;
  session_id: string | null;
  approval_id: string | null;
  undone_by: string | null;
  created_at: string;
  bytes: number;
  client_name: string | null;
  client_kind: string | null;
}

export const SCOPES = ["read", "create", "modify", "delete", "approve", "sessions", "admin"] as const;
export type ScopeName = (typeof SCOPES)[number];

/** A client: the web UI or an MCP token. The token itself is only returned once, on create. */
export interface ApiClient {
  id: string;
  name: string;
  kind: "web" | "mcp" | "eval";
  scopes: ScopeName[];
  path_allow: string[];
  path_deny: string[];
  policy_overrides: Partial<Record<"create" | "modify", "auto" | "approve">>;
  created_at: string;
  revoked_at: string | null;
}

export type ClientInput = Pick<ApiClient, "name" | "scopes" | "path_allow" | "path_deny" | "policy_overrides">;

export type MetricsSlice = "route" | "model" | "prompt_version" | "tool";

export interface SliceRow {
  key: string;
  runs?: number;
  calls?: number;
  completion_rate?: number | null;
  resolved_rate?: number | null;
  success_rate?: number | null;
  conflict_rate?: number | null;
  tool_success_rate?: number | null;
  ttft_p95?: number | null;
  latency_p95?: number | null;
  gpu_seconds?: number;
}

export interface EvalGate {
  metric: string;
  value: number | null;
  threshold: number | null;
  baseline: number | null;
  passed: boolean;
  reason: string | null;
  warning?: boolean;
}

export interface MetricsSummary {
  window: { days: number; since: string };
  runs: {
    total: number;
    by_status: Record<string, number>;
    completion_rate: number | null;
    resolved_rate: number | null;
  };
  latency_ms: { ttft_p50: number | null; ttft_p95: number | null; total_p50: number | null; total_p95: number | null };
  usage: { tokens_in: number; tokens_out: number; cost_usd: number; gpu_seconds: number };
  tools: { calls: number; success_rate: number | null; conflict_rate: number | null };
  approvals: { decided: number; pending: number; reject_rate: number | null };
  changes: { applied: number; undone: number; undo_rate: number | null };
  answers: {
    total: number;
    citation_repair_rate: number | null;
    regenerated_rate: number | null;
    uncited_rate: number | null;
  };
  feedback: { up: number; down: number; weekly: { week: string; up: number; down: number }[] };
  slice: { by: MetricsSlice; rows: SliceRow[] };
  eval: {
    id: string;
    started_at: string;
    status: string;
    git_sha: string | null;
    prompt_version: string | null;
    passed: boolean | null;
    baseline: boolean;
    metrics: Record<string, number | null>;
    gates: EvalGate[];
  } | null;
}
