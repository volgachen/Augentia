// The Config tab of the console sidebar: this session's runtime settings.
//
// A session's config.json is the more specific scope: a key set here wins over
// the same key on its agent template, and a key left out follows the agent
// (app/core/session_runtime.py::_with_agent_keys). The backend validates the
// file on save (app/core/session_config_validation.py) and a running session
// picks the new values up on its next turn.
//
// This form covers the run-time keys only. tool_permissions keeps its own
// editor (the Permissions tab) and plugins theirs (the Plugins tab); both live
// in the same file, so saving here must send them back unchanged: the panel
// keeps the whole config it read and only replaces the keys below.
import { useEffect, useMemo, useState } from "react";
import { api } from "../api/client";
import type { Session } from "../api/types";

type Draft = Record<string, string>;

// Field specs: how a config value is shown as text and parsed back.
interface Spec {
  key: string;
  label: string;
  hint?: string;
  // Every kind treats an empty draft as "this session does not set it": the
  // key is deleted on save, so the agent template (or the engine default)
  // applies. The one null this panel can write is a zeroIsNull field.
  // "int": number; "text": string; "json": object; "json[]": array, both
  // rendered as pretty JSON; "enum": one of `options`; "bool": tri-state
  // (follow the agent / true / false).
  kind: "int" | "text" | "json" | "json[]" | "enum" | "bool";
  // Only for "int": "0" is shorthand for "no limit" and is saved as null,
  // which is how the backend spells it (cagent_adapter._max_steps). An
  // empty draft still deletes the key, so "follow the agent" is unchanged.
  zeroIsNull?: boolean;
  // For "enum": the accepted values, and what the engine does when neither
  // the session nor the agent sets the key.
  options?: { value: string; label: string }[];
  engineDefault?: string;
  rows?: number;
  group: string;
}

const SPECS: Spec[] = [
  {
    key: "turn_compression_instruction",
    label: "Turn compression instruction",
    hint: "一轮里工具调用达到下面的阈值后，用这段指令把这一轮压成一段摘要（替换 CAgent 的默认指令）。留空＝不设置，跟随 agent；agent 也没有则用默认。",
    kind: "text",
    rows: 4,
    group: "Turn compression",
  },
  {
    key: "turn_compression_tool_call_threshold",
    label: "Tool calls per turn",
    hint: "一轮内工具调用达到这个数就把这一轮压成摘要。留空＝不设置（跟随 agent，未设则不启用）。",
    kind: "int",
    group: "Turn compression",
  },
  {
    key: "turn_compression_marker",
    label: "Start marker",
    hint: "只在这条压缩请求里插入的用户消息，标记从哪里开始总结。留空＝跟随 agent，agent 也没有则不插入。",
    kind: "text",
    group: "Turn compression",
  },
  {
    key: "compression_turn_threshold",
    label: "Whole-history: turn threshold",
    hint: "累计完成的轮数达到这个值就压缩历史。留空＝跟随 agent。",
    kind: "int",
    group: "History compression",
  },
  {
    key: "compression_token_threshold",
    label: "Whole-history: token threshold",
    hint: "上下文 token 数超过这个值就压缩历史。留空＝跟随 agent。",
    kind: "int",
    group: "History compression",
  },
  {
    key: "compression_instruction",
    label: "Whole-history instruction",
    hint: "整段历史压缩（手动 Compress 与阈值触发）使用的指令。留空＝用 CAgent 默认。",
    kind: "text",
    rows: 3,
    group: "History compression",
  },
  {
    key: "compression_model",
    label: "Summarizer model",
    hint: "做摘要用的模型名，走 agent 的端点与 key。留空＝和 agent 用同一个模型。",
    kind: "text",
    group: "History compression",
  },
  {
    key: "compression_api_format",
    label: "Summarizer API format",
    hint: "摘要模型用的接口格式。不选＝不设置，跟随 agent；agent 也没有则跟会话的接口格式一致。",
    kind: "enum",
    options: [
      { value: "chat", label: "chat" },
      { value: "responses", label: "responses" },
    ],
    engineDefault: "跟会话的接口格式一致",
    group: "History compression",
  },
  {
    key: "compression_send_tools",
    label: "Send tools to the summarizer",
    hint: "做摘要时是否把工具定义也发给模型（tool_choice=\"none\"）。不选＝不设置，跟随 agent。",
    kind: "bool",
    group: "History compression",
  },
  {
    key: "summary_token_threshold",
    label: "Summary merge: token threshold",
    hint: "连续的多条增量摘要（至少 2 条）加起来的 token 数达到这个值时，自动把它们合并成一条。留空＝不设置（跟随 agent，未设则不启用）。",
    kind: "int",
    group: "History compression",
  },
  {
    key: "summary_tiers",
    label: "Summary merge: tiers",
    hint: '多级合并规则，JSON 数组，按顺序检查：[{"kind":"hourly","into":"daily","token_threshold":40000}]。kind＝被合并的摘要类型，可写单个字符串（如 "default"、"L1"），也可写数组（如 ["L1","L2"]，表示把它们合起来算阈值）；未指定类型的摘要默认标为 "default"。into＝合并后新摘要的类型（省略等于 kind，数组时取最后一个）。token_threshold＝加起来达到多少就合并。留空＝不设置（跟随 agent）。',
    kind: "json[]",
    rows: 4,
    group: "History compression",
  },
  {
    key: "max_steps",
    label: "Max steps per turn",
    hint: "一轮里最多几次模型调用。留空＝跟随 agent；填 0＝不限步数。",
    kind: "int",
    zeroIsNull: true,
    group: "Limits",
  },
  {
    key: "step_reminder_at",
    label: "Step reminder at",
    hint: "第几次模型调用起，给最后一个工具结果追加提醒。留空＝不启用。",
    kind: "int",
    group: "Limits",
  },
  {
    key: "step_reminder",
    label: "Step reminder text",
    hint: "上面那条提醒的文字。留空＝用 CAgent 默认。",
    kind: "text",
    rows: 2,
    group: "Limits",
  },
  {
    key: "tool_limit_at",
    label: "Tool limit at",
    hint: "第几次模型调用起不再执行工具，只把下面的话返回给模型。留空＝不限制。",
    kind: "int",
    group: "Limits",
  },
  {
    key: "tool_limit_message",
    label: "Tool limit message",
    hint: "达到工具上限后返回给模型的话，提示它收尾。留空＝用 CAgent 默认。",
    kind: "text",
    rows: 2,
    group: "Limits",
  },
  {
    key: "image_detail",
    label: "Image detail",
    hint: "送给模型前把图片降到的细节级别。不选＝不设置，跟随 agent；agent 也没有则不覆盖。",
    kind: "enum",
    options: [
      { value: "auto", label: "auto" },
      { value: "low", label: "low" },
      { value: "high", label: "high" },
    ],
    engineDefault: "不覆盖",
    group: "Images",
  },
  {
    key: "tool_image_limit",
    label: "Tool images kept per turn",
    hint: "工具返回的图片每轮最多重发几张（0 表示都不重发）。留空＝默认。",
    kind: "int",
    group: "Images",
  },
  {
    key: "tool_image_mode",
    label: "Tool image placement",
    hint: "inline＝放在工具结果里；user_message＝改写进一条用户消息。不选＝不设置，跟随 agent；agent 也没有则用引擎默认。",
    kind: "enum",
    options: [
      { value: "inline", label: "inline" },
      { value: "user_message", label: "user_message" },
    ],
    engineDefault: "inline",
    group: "Images",
  },
  {
    key: "vision",
    label: "Accept image input",
    hint: "模型是否接收图片输入（模型本身要支持 vision）。不选＝不设置，跟随 agent。",
    kind: "bool",
    group: "Images",
  },
  {
    key: "model_params",
    label: "Model params",
    hint: "原样并入每次模型请求（temperature、max_tokens、extra_body…）。留空＝不设置，跟随 agent。",
    kind: "json",
    rows: 4,
    group: "Model",
  },
  {
    key: "compression_model_params",
    label: "Summarizer params",
    hint: "摘要请求专用的参数，整个替换上面的 model_params。留空＝跟随 agent。",
    kind: "json",
    rows: 4,
    group: "Model",
  },
];

const GROUPS = [...new Set(SPECS.map((s) => s.group))];

// Config keys that belong to the Permissions / Plugins tabs; shown read-only.
const MANAGED_ELSEWHERE = ["tool_permissions", "tool_approvals", "plugins"];

// Turn "<status> {json body}" from request() into one line per problem.
function explainSaveError(message: string): string[] {
  const brace = message.indexOf("{");
  if (brace === -1) return [message];
  try {
    const body = JSON.parse(message.slice(brace)) as {
      detail?: string | { message?: string; errors?: string[] };
    };
    const detail = body.detail;
    if (typeof detail === "string") return [detail];
    if (detail && Array.isArray(detail.errors) && detail.errors.length) return detail.errors;
    if (detail && detail.message) return [detail.message];
  } catch {
    // not JSON — show it as it came
  }
  return [message];
}

function toText(spec: Spec, value: unknown): string {
  // A stored null is "not set" just like an absent key: an empty draft, which
  // deletes the key on save. On a zeroIsNull field a null means "no limit",
  // so it shows as the "0" that writes it and must not be read as blank.
  if (value === null && spec.zeroIsNull) return "0";
  if (value === undefined || value === null) return "";
  if (spec.kind === "json" || spec.kind === "json[]") return JSON.stringify(value, null, 2);
  if (spec.kind === "bool") return value === true ? "true" : value === false ? "false" : "";
  return String(value);
}

// Shape of one entry in summary_tiers, mirroring the backend's
// _check_summary_tiers: kind (a non-empty string, or a non-empty array of
// them, combined for the threshold) and token_threshold required, into and
// instruction optional, no other keys. An omitted into defaults to kind,
// or to the last element when kind is an array.
const TIER_KEYS = new Set(["kind", "into", "token_threshold", "instruction"]);

// null when `kind` is acceptable, else the problem with it.
function explainKind(kind: unknown): string | null {
  const blank = (v: unknown) => typeof v !== "string" || !v.trim();
  if (typeof kind === "string") return blank(kind) ? "kind 需为非空字符串" : null;
  if (!Array.isArray(kind)) return kind === undefined ? "缺少 kind" : "kind 需为字符串或字符串数组";
  if (kind.length === 0) return "kind 数组不能为空";
  const bad = kind.findIndex(blank);
  return bad === -1 ? null : `kind 数组第 ${bad + 1} 项需为非空字符串`;
}

function explainTier(entry: unknown, index: number): string | null {
  if (typeof entry !== "object" || entry === null || Array.isArray(entry)) {
    return `第 ${index + 1} 项不是对象`;
  }
  const tier = entry as Record<string, unknown>;
  const unknown = Object.keys(tier).filter((k) => !TIER_KEYS.has(k));
  if (unknown.length) return `第 ${index + 1} 项有未知字段：${unknown.join("、")}`;
  const kindProblem = explainKind(tier.kind);
  if (kindProblem) return `第 ${index + 1} 项的${kindProblem}`;
  if (tier.into !== undefined && (typeof tier.into !== "string" || !tier.into.trim())) {
    return `第 ${index + 1} 项的 into 需为非空字符串`;
  }
  const threshold = tier.token_threshold;
  if (typeof threshold !== "number" || !Number.isInteger(threshold) || threshold <= 0) {
    return `第 ${index + 1} 项的 token_threshold 需为正整数`;
  }
  if (tier.instruction !== undefined && typeof tier.instruction !== "string") {
    return `第 ${index + 1} 项的 instruction 需为字符串`;
  }
  return null;
}

// Draft text -> the value to store, or `undefined` to delete the key. An
// empty draft always deletes: the panel never writes an explicit null, so a
// key left blank follows the agent template instead of overriding it.
function fromText(spec: Spec, text: string): { value?: unknown; error?: string } {
  const trimmed = text.trim();
  if (!trimmed) return { value: undefined };
  if (spec.kind === "int") {
    const n = Number(trimmed);
    if (!Number.isInteger(n) || n < 0) return { error: `${spec.label} 需要非负整数` };
    // "0" is the shorthand for "no limit": saved as null, never as 0.
    if (spec.zeroIsNull && n === 0) return { value: null };
    return { value: n };
  }
  if (spec.kind === "enum") {
    // A value outside the list (hand-edited config) is kept as typed rather
    // than dropped, so the backend can report it instead of it vanishing.
    return { value: trimmed };
  }
  if (spec.kind === "bool") {
    if (trimmed === "true") return { value: true };
    if (trimmed === "false") return { value: false };
    return { error: `${spec.label} 需要选择开启或关闭` };
  }
  if (spec.kind === "json" || spec.kind === "json[]") {
    let parsed: unknown;
    try {
      parsed = JSON.parse(trimmed) as unknown;
    } catch (e) {
      return { error: `${spec.label} JSON 格式错误：${(e as Error).message}` };
    }
    if (spec.kind === "json") {
      if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
        return { error: `${spec.label} 需要 JSON 对象` };
      }
      return { value: parsed };
    }
    if (!Array.isArray(parsed)) return { error: `${spec.label} 需要 JSON 数组` };
    for (let i = 0; i < parsed.length; i += 1) {
      const problem = explainTier(parsed[i], i);
      if (problem) return { error: `${spec.label}：${problem}` };
    }
    return { value: parsed };
  }
  return { value: text };
}

export default function SessionConfigPanel({ session }: { session: Session }) {
  const [stored, setStored] = useState<Record<string, unknown> | null>(null);
  // The agent template's config: what a key left empty here falls back to.
  const [agentConfig, setAgentConfig] = useState<Record<string, unknown>>({});
  const [draft, setDraft] = useState<Draft>({});
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [errors, setErrors] = useState<string[]>([]);
  const [saved, setSaved] = useState(false);

  // The panel is keyed on the session id (LiveConsole), so a new session
  // mounts a fresh one with loading=true; no reset is needed here.
  useEffect(() => {
    let cancelled = false;
    api.agents
      .get(session.agent_id)
      .then((agent) => !cancelled && setAgentConfig((agent.config ?? {}) as Record<string, unknown>))
      .catch(() => {
        // Without it the fields just show "（跟随 agent）" with no value.
      });
    api.sessions
      .config(session.id)
      .then((config) => {
        if (cancelled) return;
        setStored(config);
        setDraft(Object.fromEntries(SPECS.map((s) => [s.key, toText(s, config[s.key])])));
      })
      .catch((e) => !cancelled && setErrors([(e as Error).message]))
      .finally(() => !cancelled && setLoading(false));
    return () => {
      cancelled = true;
    };
  }, [session.id, session.agent_id]);

  const elsewhere = useMemo(
    () => MANAGED_ELSEWHERE.filter((k) => stored != null && k in stored),
    [stored],
  );

  // The config this panel would send: the stored file with every field
  // replaced by its draft (an empty draft deletes the key), and the keys other
  // tabs own left exactly as they were. Also reports draft problems, so the
  // diff below and the save share one source of truth.
  const buildNext = (
    base: Record<string, unknown>,
    values: Draft,
  ): { next: Record<string, unknown>; problems: string[] } => {
    const problems: string[] = [];
    const next: Record<string, unknown> = { ...base };
    for (const spec of SPECS) {
      const result = fromText(spec, values[spec.key] ?? "");
      if (result.error) {
        problems.push(result.error);
        continue;
      }
      if (result.value === undefined) delete next[spec.key];
      else next[spec.key] = result.value;
    }
    return { next, problems };
  };

  // How many keys the pending save would change: added, removed (including a
  // redundant null left by an older client) or given a different value.
  const { next, problems } = useMemo(
    () => (stored == null ? { next: {}, problems: [] } : buildNext(stored, draft)),
    [stored, draft],
  );
  const changedCount = useMemo(() => {
    if (stored == null) return 0;
    const keys = new Set([...Object.keys(stored), ...Object.keys(next)]);
    let changed = 0;
    for (const k of keys) {
      if (JSON.stringify(stored[k]) !== JSON.stringify(next[k])) changed += 1;
    }
    return changed;
  }, [stored, next]);

  const save = async () => {
    if (stored == null || problems.length || changedCount === 0) return;
    setSaving(true);
    setErrors([]);
    setSaved(false);
    try {
      const updated = await api.sessions.updateConfig(session.id, next);
      setStored(updated);
      setDraft(Object.fromEntries(SPECS.map((s) => [s.key, toText(s, updated[s.key])])));
      setSaved(true);
    } catch (e) {
      // request() throws "<status> <body>"; the backend lists every bad key at
      // once in detail.errors.
      setErrors(explainSaveError((e as Error).message));
    } finally {
      setSaving(false);
    }
  };

  return (
    <section className="flex-1 flex flex-col min-h-0">
      <div className="shrink-0 flex items-center justify-between px-2 pb-1.5">
        <h2 className="text-xs font-semibold uppercase tracking-wide text-gray-400">Config</h2>
        <span className="text-[10px] text-gray-500 font-mono truncate max-w-[9rem]" title={session.id}>
          {session.id.slice(0, 8)}…
        </span>
      </div>

      <p className="shrink-0 px-2 pb-2 text-[11px] leading-4 text-gray-500">
        只影响这个会话，agent 模板不变。这里设的值优先于 agent 上同名的键；留空＝不设置，跟随
        agent。保存后下一轮生效。
      </p>

      {loading ? (
        <p className="px-2 text-xs text-gray-600">Loading session config…</p>
      ) : (
        <>
          <div className="flex-1 min-h-0 overflow-y-auto px-2 flex flex-col gap-3 pb-2">
            {GROUPS.map((group) => (
              <div key={group} className="flex flex-col gap-2">
                <div className="text-[10px] font-semibold uppercase tracking-wide text-gray-500">
                  {group}
                </div>
                {SPECS.filter((s) => s.group === group).map((spec) => {
                  const value = draft[spec.key] ?? "";
                  const hasDraft = value.trim() !== "";
                  const setValue = (v: string) => {
                    setDraft((d) => ({ ...d, [spec.key]: v }));
                    setSaved(false);
                    // A backend 400 box describes the save that just failed;
                    // editing means the user is addressing it, so drop it.
                    setErrors([]);
                  };
                  return (
                    <div key={spec.key} className="flex flex-col gap-1">
                      <div className="flex items-center gap-1.5">
                        <span className="min-w-0 flex-1 text-[11px] text-gray-300">{spec.label}</span>
                        {hasDraft && (
                          <button
                            type="button"
                            data-testid={`clear-${spec.key}`}
                            onClick={() => setValue("")}
                            title="恢复为跟随 agent（保存后删除这个键）"
                            className="shrink-0 rounded px-1 text-[10px] leading-4 text-gray-500 hover:bg-gray-800 hover:text-gray-300"
                          >
                            跟随 agent
                          </button>
                        )}
                      </div>
                      {spec.kind === "enum" || spec.kind === "bool" ? (
                        <select
                          data-testid={`field-${spec.key}`}
                          value={value}
                          onChange={(e) => setValue(e.target.value)}
                          className="w-full rounded border border-gray-700 bg-gray-950 px-1.5 py-1 text-[11px] text-gray-200 outline-none focus:border-indigo-500"
                        >
                          <option value="">
                            {spec.kind === "bool"
                              ? "（跟随 agent）"
                              : `（跟随 agent；未设则${spec.engineDefault}）`}
                          </option>
                          {spec.kind === "bool" ? (
                            <>
                              <option value="true">开启（true）</option>
                              <option value="false">关闭（false）</option>
                            </>
                          ) : (
                            (spec.options ?? []).map((o) => (
                              <option key={o.value} value={o.value}>
                                {o.label}
                              </option>
                            ))
                          )}
                          {/* A value outside the list (hand-edited config) stays
                              visible and selected instead of silently vanishing. */}
                          {value !== "" &&
                            spec.kind === "enum" &&
                            !(spec.options ?? []).some((o) => o.value === value) && (
                              <option value={value}>{value}（不在可选值内）</option>
                            )}
                        </select>
                      ) : spec.kind === "json" || spec.kind === "json[]" ? (
                        <textarea
                          data-testid={`field-${spec.key}`}
                          value={value}
                          rows={spec.rows}
                          spellCheck={false}
                          onChange={(e) => setValue(e.target.value)}
                          placeholder="（跟随 agent）"
                          className="w-full resize-y rounded border border-gray-700 bg-gray-950 px-1.5 py-1 font-mono text-[11px] leading-4 text-gray-200 outline-none focus:border-indigo-500 placeholder:text-gray-600"
                        />
                      ) : spec.kind === "text" ? (
                        <textarea
                          data-testid={`field-${spec.key}`}
                          value={value}
                          rows={spec.rows ?? 1}
                          spellCheck={false}
                          onChange={(e) => setValue(e.target.value)}
                          placeholder="（跟随 agent）"
                          className="w-full resize-y rounded border border-gray-700 bg-gray-950 px-1.5 py-1 font-mono text-[11px] leading-4 text-gray-200 outline-none focus:border-indigo-500 placeholder:text-gray-600"
                        />
                      ) : (
                        <input
                          data-testid={`field-${spec.key}`}
                          value={value}
                          inputMode="numeric"
                          onChange={(e) => setValue(e.target.value)}
                          placeholder="（跟随 agent）"
                          className="w-full rounded border border-gray-700 bg-gray-950 px-1.5 py-1 font-mono text-[11px] text-gray-200 outline-none focus:border-indigo-500 placeholder:text-gray-600"
                        />
                      )}
                      <EffectiveValue
                        spec={spec}
                        draft={value}
                        agentValue={agentConfig[spec.key]}
                        onCopy={() => setValue(toText(spec, agentConfig[spec.key]))}
                      />
                      {spec.hint && (
                        <span className="text-[10px] leading-3.5 text-gray-500">{spec.hint}</span>
                      )}
                    </div>
                  );
                })}
              </div>
            ))}

            {elsewhere.length > 0 && (
              <div className="border-t border-gray-800 pt-2 text-[10px] leading-4 text-gray-500">
                这个文件里还有 {elsewhere.join("、")}，原样保留；它们各自在{" "}
                {elsewhere.includes("plugins") ? "Plugins" : ""}
                {elsewhere.includes("plugins") &&
                (elsewhere.includes("tool_permissions") || elsewhere.includes("tool_approvals"))
                  ? " 和 "
                  : ""}
                {elsewhere.some((k) => k !== "plugins") ? "Permissions" : ""} 页签里改。
              </div>
            )}
          </div>

          <div className="shrink-0 px-2 pt-2 flex justify-end gap-2">
            <button
              type="button"
              data-testid="config-reset"
              onClick={() => {
                if (stored == null) return;
                setDraft(Object.fromEntries(SPECS.map((s) => [s.key, toText(s, stored[s.key])])));
                setErrors([]);
                setSaved(false);
              }}
              disabled={saving}
              className="rounded border border-gray-700 bg-gray-900 px-2.5 py-1 text-xs text-gray-300 hover:border-gray-500 disabled:opacity-50"
            >
              Reset
            </button>
            <button
              type="button"
              data-testid="config-save"
              onClick={save}
              disabled={saving || stored == null || changedCount === 0 || problems.length > 0}
              title={
                changedCount === 0
                  ? "没有改动"
                  : `将改动 ${changedCount} 个键（新增、删除或改值）`
              }
              className="rounded bg-indigo-600 px-2.5 py-1 text-xs font-medium text-white hover:bg-indigo-500 disabled:opacity-50"
            >
              {saving
                ? "Saving…"
                : changedCount === 0
                  ? "无改动"
                  : `Save（${changedCount} 项改动）`}
            </button>
          </div>

          {(problems.length > 0 || errors.length > 0) && (
            <div className="shrink-0 mx-2 mb-2 mt-1 rounded border border-red-800 bg-red-950/50 px-2 py-1.5 text-[11px] leading-4 text-red-200">
              {[...problems, ...errors].map((e) => (
                <div key={e} className="break-words">{e}</div>
              ))}
            </div>
          )}
          {saved && errors.length === 0 && (
            <div className="shrink-0 mx-2 mb-2 mt-1 rounded border border-green-800 bg-green-950/40 px-2 py-1.5 text-[11px] text-green-200">
              Saved; the next turn uses it.
            </div>
          )}
        </>
      )}
    </section>
  );
}

// Under a field: the value that actually applies once the session config is
// merged over the agent template, and where it comes from. Keeps the panel
// light — one line per field, no read-only preview block.
function EffectiveValue({
  spec,
  draft,
  agentValue,
  onCopy,
}: {
  spec: Spec;
  draft: string;
  agentValue: unknown;
  onCopy: () => void;
}) {
  const hasDraft = draft.trim() !== "";
  // On a zeroIsNull field a null is a real value ("no limit"), not "unset".
  const agentIsNoLimit = spec.zeroIsNull === true && agentValue === null;
  const hasAgent = agentIsNoLimit || (agentValue !== undefined && agentValue !== null);
  const shorten = (text: string) => (text.length > 80 ? `${text.slice(0, 80)}…` : text);

  if (hasDraft) {
    const shown = spec.zeroIsNull && draft.trim() === "0" ? "不限步数" : shorten(draft);
    return (
      <div className="flex items-start gap-1.5 text-[10px] leading-3.5 text-emerald-300/80">
        <span className="min-w-0 flex-1 break-words" title={draft}>
          生效：{shown}（来自本会话）
        </span>
      </div>
    );
  }
  if (hasAgent) {
    const text = toText(spec, agentValue);
    const shown = agentIsNoLimit ? "不限步数" : shorten(text);
    return (
      <div className="flex items-start gap-1.5 text-[10px] leading-3.5 text-sky-300/80">
        <span className="min-w-0 flex-1 break-words" title={text}>
          生效：{shown}（继承自 agent 模板）
        </span>
        <button
          type="button"
          data-testid={`copy-${spec.key}`}
          onClick={onCopy}
          className="shrink-0 rounded border border-gray-700 px-1 text-[10px] text-gray-300 hover:border-gray-500"
        >
          复制来改
        </button>
      </div>
    );
  }
  const fallback = spec.kind === "enum" || spec.kind === "bool"
    ? `引擎默认${spec.engineDefault ? `（${spec.engineDefault}）` : ""}`
    : "未设置";
  return (
    <div className="text-[10px] leading-3.5 text-gray-600">生效：{fallback}</div>
  );
}
