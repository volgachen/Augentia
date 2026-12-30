export type AgentType = "tool_use";

export type SessionStatus =
  | "INITIALIZING"
  | "RUNNING"
  | "WAITING_USER"
  | "WAITING_CONFIRM"
  // Waiting on the summarizer (turn / threshold / manual compression).
  | "COMPRESSING"
  | "COMPLETED"
  | "ERROR"
  // Reported (not stored) for an idle session in dispatch mode: each message
  // sent to it runs in a new branch whose result is joined back.
  | "DISPATCHING";

export type MessageRole = "system" | "user" | "agent" | "tool_call" | "tool" | "mark";

export type StreamEventType =
  | "text"
  | "assistant_message"
  | "tool_call"
  | "tool_confirm"
  | "tool_result"
  | "status"
  | "error"
  | "done"
  | "user"
  // Once per turn, just before "done": the turn's token footprint. Carries no
  // transcript content, so the console drops it instead of rendering it.
  | "usage"
  // Client-only: a compression_completed mark loaded from history.
  | "compression";

// GET /tools: one entry per selectable tool (built-in, or from a loaded plugin).
export interface ToolInfo {
  name: string;
  description: string;
  source: "builtin" | "plugin";
  plugin_id: string | null;
  plugin_name: string | null;
  // Default confirm policy; config.tool_approvals overrides it per agent.
  requires_approval: boolean;
}

export interface AgentTemplate {
  id: string;
  name: string;
  description: string;
  agent_type: AgentType;
  system_prompt: string;
  tool_names: string[];
  // Per-agent config bag. config.tool_approvals is a { toolName: requiresApproval }
  // map overriding each tool's backend default; other keys reserved for future use.
  config: {
    tool_approvals?: Record<string, boolean>;
    // Accept image input (the model must support vision).
    vision?: boolean;
    image_detail?: ImageDetail;
    // Extra request parameters merged into every model request as they are
    // (temperature, reasoning_effort, max_tokens, extra_body, ...; never
    // renamed between API formats).
    model_params?: Record<string, unknown>;
    // Summarizer-only replacement for model_params.
    compression_model_params?: Record<string, unknown>;
    // Summarizer wire format; unset follows the session's format.
    compression_api_format?: ApiFormat | null;
    // Append the runtime context block (OS, cwd, session start time, shell
    // notes) to the system prompt when a session starts. Defaults to true.
    append_runtime_context?: boolean;
    [key: string]: unknown;
  };
  openai_model: string;
  openai_base_url: string | null;
  openai_api_format: ApiFormat;
  created_at: string;
  // Where the template comes from: "db" (the agents table) or "file"
  // ({AUGENTIA_HOME}/agents/<id>/agent.yaml, hot-read from disk). A file-backed
  // template is read-only here: writes and deletes are refused with 409, so the
  // UI must offer neither. Optional because a backend older than the file
  // layer omits all four; treat a missing source as "db".
  source?: AgentSource;
  // agent.yaml (or the file the problem is in) for a file-backed template.
  path?: string | null;
  // "error" when the file could not be read: the object is a placeholder
  // carrying the reason, listed so the broken template stays visible, and
  // every single-template call refuses it with 422.
  state?: AgentState;
  error?: string | null;
}

// GET /agents always answers 200; a broken file comes back as a placeholder
// with state "error" rather than being hidden.
export type AgentSource = "db" | "file";
export type AgentState = "loaded" | "error";

/** True when a local file owns this template, so the UI must not offer to edit it. */
export function isFileBacked(agent: AgentTemplate | null | undefined): boolean {
  return agent?.source === "file";
}

/** True when the template could not be read from its file; it cannot start a session. */
export function isBrokenAgent(agent: AgentTemplate | null | undefined): boolean {
  return agent?.state === "error";
}

// Model endpoint wire format: /chat/completions or /responses.
export type ApiFormat = "chat" | "responses";

export type ImageDetail = "auto" | "low" | "high";

// A stored image reference attached to a user turn. Bytes live in the
// backend attachment store; ref is "att:<sha256>".
export interface ImageRef {
  ref: string;
  detail?: ImageDetail;
  // Interleaved content only: character offset in the message/tool result
  // text where the image sits. Absent = after all text.
  at?: number;
}

export function agentAcceptsImages(agent: AgentTemplate | null | undefined): boolean {
  if (!agent) return false;
  return agent.config.vision === true;
}

export type SessionCreateMode =
  | "use_existing_directory"
  | "duplicate_by_copy"
  | "git_worktree";

export interface Session {
  id: string;
  agent_id: string;
  title: string | null;
  working_dir: string | null;
  parent_session_id: string | null;
  // Set on a branch made by "diverge": the source session and the message the
  // branch was made at. Unlike parent_session_id (sub-agents) it only links.
  branched_from_session_id?: string | null;
  branched_from_message_id?: string | null;
  additional_prompt: string | null;
  additional_prompt_path: string | null;
  // The session's own model / request params / API format; null = the agent's.
  model?: string | null;
  model_params?: Record<string, unknown> | null;
  api_format?: ApiFormat | null;
  // Dispatch mode switch (PUT /sessions/{id}/dispatching).
  dispatch_mode?: boolean;
  // On a dispatched branch: the session its result is joined into, and the
  // joined row once it is (null while it still runs).
  join_into_session_id?: string | null;
  joined_message_id?: string | null;
  // On a dispatched branch: how its join went ("failed_acked" = a failure
  // someone acknowledged); null until joined.
  join_outcome?: "ok" | "dropped" | "failed" | "failed_acked" | null;
  // Dispatched branches of this session not joined back yet.
  pending_joins?: number;
  // Dispatched branches of this session that failed (kept out of its
  // context) and nobody acknowledged yet.
  failed_joins?: number;
  // Not stored: user turns waiting behind the running one, including console
  // messages the running turn accepted for its next step. 0 = nothing pending.
  // Lets the console tell "idle" from "another turn follows this one".
  queued_turns?: number;
  status: SessionStatus;
  created_at: string;
  updated_at: string;
  // created_at of the newest message; null for a session with no messages yet.
  last_message_at: string | null;
  deleted_at: string | null;
}

// GET /sessions/{id}/failed-joins: a dispatched branch that failed.
export interface FailedJoin {
  session_id: string;
  message_id: string;
  task: string;
  error: { type?: string; message?: string; step?: number };
  joined_at: string;
}

// GET/PUT /sessions/{id}/model: the session's values (null = not set) and
// what the next turn uses after falling back to the agent.
export interface SessionModelView {
  model: string | null;
  model_params: Record<string, unknown> | null;
  agent_model: string;
  agent_model_params: Record<string, unknown>;
  effective_model: string;
  effective_model_params: Record<string, unknown>;
  api_format: ApiFormat | null;
  agent_api_format: ApiFormat;
  effective_api_format: ApiFormat;
}

export interface Message {
  id: string;
  session_id: string;
  role: MessageRole;
  content: string;
  from_session_id: string | null;
  // User and tool rows may carry { images: ImageRef[] }.
  metadata?: { images?: ImageRef[]; [key: string]: unknown };
  created_at: string;
  deleted_at: string | null;
}

export interface ShareState {
  enabled: boolean;
  updated_at: string | null;
}

// Public read-only view of a shared session (GET /share/{id}).
export interface SharedSession {
  session: {
    id: string;
    title: string | null;
    agent_name: string | null;
    status: SessionStatus;
    created_at: string;
    last_message_at: string | null;
  };
  messages: Message[];
}

// Where a linked message sits on the share page (GET /share/{id}/locate/{mid}).
export interface SharedMessageLocation {
  message_id: string;
  role: Message["role"];
  // Summary ids to expand, outermost first, before the message is visible.
  expand: string[];
  // Removed with the delete button: visible only with "show deleted" on.
  deleted: boolean;
}

export interface CompressOptions {
  // Compress only the turns from this time on (ISO 8601), or from `hours`
  // ago; earlier history stays. Omit both for whole-history compression.
  since?: string;
  hours?: number;
  // Replaces the summarizer instruction.
  instruction?: string;
  // Compress exactly this span (multi-select). It must be whole completed
  // turns; otherwise the result is "skipped" with the reason.
  from_message_id?: string;
  through_message_id?: string;
  // Keep the summaries already in the history and compress only what follows
  // the last one. Exclusive with every option above. Result kind is "range";
  // "skipped" with reason "no completed turns after the last summary" when
  // there is nothing new to compress. A summary_kind string (e.g. "daily")
  // starts after the last summary carrying that kind instead.
  after_last_summary?: boolean | string;
  // Label for the range summary this call produces. Blank is rejected (422);
  // omitted, the new summary takes after_last_summary's kind.
  summary_kind?: string | null;
}

export interface CompressResult {
  status: "compressed" | "skipped" | "failed";
  kind?: "session" | "range";
  reason?: string;
  num_tokens_before?: number | null;
  num_tokens_after?: number | null;
  token_count_is_estimate?: boolean | null;
}

// One entry per configured summary-merge rule, showing how far the run of
// trailing summaries is from the next merge. Every configured rule is
// reported, including when it currently matches nothing (count 0).
export interface SummaryBreakdownItem {
  // The kind(s) this rule merges; null for the single-number mode, which
  // counts every kind. An array means the kinds are counted together.
  kind: string | string[] | null;
  // The kind the merged summary gets; null in the single-number mode. The
  // backend already resolves an omitted `into` (to kind, or its last element).
  into: string | null;
  count: number;
  tokens: number;
  token_threshold: number;
}

// GET /sessions/{id}/context-tokens: how many tokens the model would see on
// its next call (system prompt + enabled tool definitions + active messages
// and summaries). Counted with the same rule as the compression threshold.
export interface SessionContextTokens {
  context_tokens: number;
  // Session config overriding the agent template; null when neither sets it.
  compression_token_threshold: number | null;
  // The default counter estimates from UTF-8 JSON bytes / 3; show "≈".
  is_estimate: boolean;
  // Empty when the session configures neither summary_tiers nor
  // summary_token_threshold.
  summary_breakdown?: SummaryBreakdownItem[];
}

export interface StreamEvent {
  type: StreamEventType;
  data: string;
  message_id?: string;
  // On "user" events: images attached to that turn; on "tool_result" events:
  // images the tool returned.
  images?: ImageRef[] | null;
  // On "user" events for a console message: the client_id it was sent with,
  // so the console can match the saved row to the pending send it shows.
  // null on every other frame.
  client_id?: string | null;
  // Client-only: set on history rows the user deleted, shown only when
  // "显示已删除消息" is on.
  deleted?: boolean;
  // Client-only: in a branch, the id of the session that owns this row (the
  // branch borrows it, read-only: no delete, rewrite or compression there).
  borrowedFrom?: string;
  // Client-only: when the row's text was edited by hand (metadata.edited_at).
  editedAt?: string;
  // Client-only: when the row was created. History rows carry the server's
  // message.created_at; live rows carry the moment the frame arrived (the
  // stream carries no timestamp), so they can be off by the client clock.
  at?: string;
  // Client-only, on "compression" events loaded from history.
  compression?: CompressionInfo;
}

export interface CompressionInfo {
  // "session": whole-history compression (a compression_completed mark).
  // "turn": turn-scoped compression (a turn_summary user row). "range":
  // compress_session(since=...) (a range_summary user row). The rows a summary
  // replaced are soft-deleted with metadata.compressed_by = its id and are
  // fetched on demand (GET .../messages/{id}/compressed).
  // "branch": the result of a fork-dispatch branch joined back (a
  // branch_summary user row); expanding it shows that branch's turn.
  kind: "session" | "turn" | "range" | "branch";
  // How many rows a turn/range summary lists as replaced (a hint only).
  replacedCount?: number;
  // kind "branch": the branch it came from and the task it ran.
  branch?: { sessionId: string; task: string; ok: boolean };
}

export type TaskStatus = "pending" | "in_progress" | "completed";

// Mirror of backend app/models/domain.py::Task. The id is a per-list monotonic
// integer rendered as a string ("1", "2"); task_list_id is the session id.
export interface Task {
  id: string;
  task_list_id: string;
  subject: string;
  description: string;
  active_form: string | null;
  owner: string | null;
  status: TaskStatus;
  blocks: string[];
  blocked_by: string[];
  metadata: Record<string, unknown> | null;
  created_at: string;
  updated_at: string;
}

// ---- v2 plugin host (backend/app/plugins/README.md) ----

// A JSON Schema as written in plugin.json (config.global / config.session).
export type JsonSchema = Record<string, unknown>;

// GET /sessions/{id}/plugins: one plugin as seen from a session.
export interface SessionPluginInfo {
  id: string;
  name: string;
  description: string;
  state: "loaded" | "disabled" | "error";
  error: string | null;
  // Hooks and session services run only when enabled (tools do not depend on it).
  enabled: boolean;
  default_enabled: boolean;
  // Effective config: schema defaults applied, x-secret values masked.
  config: Record<string, unknown>;
  schema: JsonSchema | null;
  // The stored entry no longer matches the schema (e.g. after a plugin upgrade).
  config_errors: string[];
  tools: string[];
  hooks: string[];
  session_services: string[];
  actions: string[];
  // This session's service instances and the plugin's UI card for it.
  services: ServiceState[];
  ui: PluginUIState | null;
}

export type ServiceStatus =
  | "stopped"
  | "starting"
  | "running"
  | "stopping"
  | "exited"
  | "errored"
  | "backoff";

export interface ServiceState {
  plugin_id: string;
  service: string;
  session_id: string | null;
  scope: "global" | "session";
  restart: "never" | "on-failure" | "always";
  status: ServiceStatus;
  run_id: string | null;
  restart_count: number;
  error: string | null;
  next_restart_at: string | null;
  started_at: string | null;
}

export interface PluginUIAction {
  id: string;
  label: string;
  style?: "default" | "primary" | "danger";
  // Passed to the action as its data (merged with the input's text).
  data?: Record<string, unknown>;
  // A text box in front of the button; its text is sent as data[name].
  input?: { name: string; placeholder?: string; value?: string };
  // Shown but not clickable (e.g. "can't bind").
  disabled?: boolean;
}

// A sub-card inside a plugin card (e.g. one per account).
export interface PluginUISection {
  title: string | null;
  status: "idle" | "waiting" | "ok" | "error";
  message: string | null;
  link: string | null;
  qr: string | null;
  actions: PluginUIAction[];
}

// Status card a plugin pushes with ctx.ui.update (README §5.4).
export interface PluginUIState {
  plugin_id: string;
  session_id: string | null;
  status: "idle" | "waiting" | "ok" | "error";
  message: string | null;
  link: string | null;
  qr: string | null;
  actions: PluginUIAction[];
  sections?: PluginUISection[];
  updated_at: string;
}

export interface PluginLogEntry {
  id: number | null;
  plugin_id: string;
  run_id: string | null;
  session_id: string | null;
  ts: string;
  level: "debug" | "info" | "warning" | "error";
  line: string;
}

export interface PluginServiceRun {
  id: string;
  plugin_id: string;
  service: string;
  session_id: string | null;
  status: string;
  restart_count: number;
  started_at: string;
  running_at: string | null;
  exited_at: string | null;
  exit_code: number | null;
  error: string | null;
}

export interface PluginCapabilities {
  tools: { name: string; full_name: string; description: string; requires_approval: boolean }[];
  hooks: { event: string; priority: number; timeout: number; on_error: "skip" | "fail" }[];
  services: { name: string; scope: "global" | "session"; restart: string; autostart: boolean }[];
  actions: string[];
  http_routes: boolean;
}

// GET /plugins.
export interface PluginInfo {
  id: string;
  path: string;
  state: "loaded" | "disabled" | "error";
  enabled: boolean;
  error: string | null;
  missing_dependencies: string[];
  name: string | null;
  version: string | null;
  description: string;
  author: string;
  api_version: number | null;
  python_dependencies: string[];
  global_config_schema: JsonSchema | null;
  session_config_schema: JsonSchema | null;
  session_default_enabled: boolean;
  public_routes: string[];
  // Known only while loaded.
  capabilities: PluginCapabilities | null;
  services: ServiceState[];
  ui: PluginUIState | null;
}

// Frames of WS /plugins/stream.
export type PluginStreamFrame =
  | {
      type: "snapshot";
      data: {
        plugins: PluginInfo[];
        services: ServiceState[];
        ui: PluginUIState[];
        logs: PluginLogEntry[];
      };
    }
  | { type: "plugin"; data: PluginInfo }
  | { type: "service"; data: ServiceState }
  | { type: "ui"; data: PluginUIState }
  | { type: "log"; data: PluginLogEntry };
