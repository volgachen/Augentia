import { useEffect, useState } from "react";
import type { ReactNode } from "react";
import { api } from "../api/client";
import type { CreateAgentPayload } from "../api/client";
import { errorText } from "../api/errors";
import type { AgentTemplate, AgentType, ToolInfo } from "../api/types";
import { isBrokenAgent, isFileBacked } from "../api/types";
import ToolPicker from "./ToolPicker";
import AgentPluginDefaults from "./AgentPluginDefaults";

interface Props {
  open: boolean;
  // null => create mode; an agent => edit mode
  agent: AgentTemplate | null;
  onClose: () => void;
  onSaved: () => void;
}

const EMPTY: CreateAgentPayload = {
  name: "",
  description: "",
  agent_type: "tool_use",
  system_prompt: "",
  tool_names: [],
  openai_model: "gpt-4o",
  config: {},
  openai_base_url: null,
  openai_api_format: "chat",
};

// config.model_params is edited as JSON text; reserved keys mirror the backend
// (app/adapters/model_params.py), which rejects them at session start.
const RESERVED_PARAM_KEYS = [
  "model", "messages", "tools", "tool_choice", "functions", "function_call",
  "stream", "stream_options", "n", "input", "instructions",
];

const paramsToText = (value: unknown) =>
  value && typeof value === "object" && Object.keys(value).length > 0
    ? JSON.stringify(value, null, 2)
    : "";

// Returns the parsed object (undefined for empty text) or an error message.
function parseParams(text: string): { value?: Record<string, unknown>; error?: string } {
  if (!text.trim()) return {};
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch (e) {
    return { error: `Invalid JSON: ${(e as Error).message}` };
  }
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return { error: "Model params must be a JSON object." };
  }
  const reserved = Object.keys(value).filter((k) => RESERVED_PARAM_KEYS.includes(k));
  if (reserved.length > 0) {
    return { error: `Reserved keys are set by the engine: ${reserved.join(", ")}` };
  }
  return { value: value as Record<string, unknown> };
}

const inputClass =
  "w-full px-3 py-2 rounded-lg bg-gray-900 border border-gray-700 focus:border-indigo-500 outline-none text-sm text-gray-100";

const shellClass =
  "fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4";

export default function AgentDetailModal({ open, agent, onClose, onSaved }: Props) {
  if (!open) return null;
  // A file-backed template belongs to the disk: the backend refuses every
  // write and delete with 409, so there is no form here, only what the list
  // already read. That also means a broken file needs no second request —
  // the placeholder in the list already carries the reason, where a
  // GET /agents/{id} would answer 422 and show nothing.
  if (agent && isFileBacked(agent)) {
    return <FileAgentView agent={agent} onClose={onClose} />;
  }
  // Keyed by the template, so opening another one (or "+ New Agent") starts
  // from its own values instead of the previous one's. The form's state is
  // then plain initial state, with no effect resetting it on every change.
  return (
    <AgentForm
      key={agent?.id ?? "__new__"}
      agent={agent}
      onClose={onClose}
      onSaved={onSaved}
    />
  );
}

function AgentForm({
  agent,
  onClose,
  onSaved,
}: {
  agent: AgentTemplate | null;
  onClose: () => void;
  onSaved: () => void;
}) {
  const isEdit = agent !== null;
  const [form, setForm] = useState<CreateAgentPayload>(() =>
    agent
      ? {
          name: agent.name,
          description: agent.description,
          agent_type: agent.agent_type,
          system_prompt: agent.system_prompt,
          tool_names: agent.tool_names,
          config: agent.config ?? {},
          openai_model: agent.openai_model,
          openai_base_url: agent.openai_base_url,
          openai_api_format: agent.openai_api_format ?? "chat",
        }
      : EMPTY,
  );
  const [availableTools, setAvailableTools] = useState<ToolInfo[] | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [paramsText, setParamsText] = useState(() => paramsToText(agent?.config?.model_params));

  useEffect(() => {
    let cancelled = false;
    api.tools.list().then(
      (tools) => !cancelled && setAvailableTools(tools),
      () => !cancelled && setAvailableTools([]),
    );
    return () => {
      cancelled = true;
    };
  }, []);

  const isToolUse = form.agent_type === "tool_use";
  const paramsResult = parseParams(paramsText);

  const patch = (p: Partial<CreateAgentPayload>) => setForm((f) => ({ ...f, ...p }));

  const toggleTool = (name: string) =>
    patch({
      tool_names: form.tool_names.includes(name)
        ? form.tool_names.filter((t) => t !== name)
        : [...form.tool_names, name],
    });

  const handleSave = async () => {
    if (paramsResult.error) {
      setError(paramsResult.error);
      return;
    }
    setSaving(true);
    setError(null);
    // Empty text removes model_params; otherwise store the parsed object.
    const config = { ...(form.config ?? {}) };
    if (paramsResult.value) config.model_params = paramsResult.value;
    else delete config.model_params;
    try {
      if (isEdit && agent) {
        // agent_type is immutable after creation, so it is left out of the body.
        await api.agents.update(agent.id, {
          name: form.name,
          description: form.description,
          system_prompt: form.system_prompt,
          tool_names: form.tool_names,
          config,
          openai_model: form.openai_model,
          openai_base_url: form.openai_base_url,
          openai_api_format: form.openai_api_format,
        });
      } else {
        await api.agents.create({ ...form, config });
      }
      onSaved();
      onClose();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className={shellClass}>
      <div className="bg-gray-800 border border-gray-700 rounded-xl w-full max-w-lg max-h-[90vh] overflow-y-auto p-6 flex flex-col gap-4">
        <h2 className="text-xl font-semibold text-white">
          {isEdit ? "Edit Agent" : "New Agent"}
        </h2>

        {error && (
          <div className="px-3 py-2 rounded-lg bg-red-900/40 border border-red-800 text-red-200 text-sm font-mono break-words">
            {error}
          </div>
        )}

        <label className="flex flex-col gap-1 text-sm text-gray-300">
          Name
          <input
            className={inputClass}
            value={form.name}
            onChange={(e) => patch({ name: e.target.value })}
          />
        </label>

        <label className="flex flex-col gap-1 text-sm text-gray-300">
          Description
          <input
            className={inputClass}
            value={form.description}
            onChange={(e) => patch({ description: e.target.value })}
          />
        </label>

        <label className="flex flex-col gap-1 text-sm text-gray-300">
          Agent type
          {isEdit ? (
            <div className="px-3 py-2 rounded-lg bg-gray-900 border border-gray-800 text-sm text-gray-400">
              {form.agent_type} <span className="text-gray-600">(immutable)</span>
            </div>
          ) : (
            <select
              className={inputClass}
              value={form.agent_type}
              onChange={(e) => patch({ agent_type: e.target.value as AgentType })}
            >
              <option value="tool_use">Tool Use</option>
            </select>
          )}
        </label>

        <label className="flex flex-col gap-1 text-sm text-gray-300">
          System prompt
          <textarea
            className={`${inputClass} min-h-[80px] font-mono`}
            value={form.system_prompt}
            onChange={(e) => patch({ system_prompt: e.target.value })}
          />
        </label>

        {isToolUse && (
          <>
            <div className="flex flex-col gap-1 text-sm text-gray-300">
              Tools
              <div className="bg-gray-900 border border-gray-700 rounded-lg p-2">
                <ToolPicker
                  tools={availableTools}
                  selected={form.tool_names}
                  onToggle={toggleTool}
                />
              </div>
            </div>

            <label className="flex flex-col gap-1 text-sm text-gray-300">
              OpenAI model
              <input
                className={inputClass}
                value={form.openai_model}
                onChange={(e) => patch({ openai_model: e.target.value })}
              />
            </label>

            <label className="flex flex-col gap-1 text-sm text-gray-300">
              OpenAI base URL (optional)
              <input
                className={inputClass}
                value={form.openai_base_url ?? ""}
                onChange={(e) =>
                  patch({ openai_base_url: e.target.value || null })
                }
              />
            </label>

            <label className="flex flex-col gap-1 text-sm text-gray-300">
              API format
              <select
                className={inputClass}
                value={form.openai_api_format ?? "chat"}
                onChange={(e) =>
                  patch({ openai_api_format: e.target.value as "chat" | "responses" })
                }
              >
                <option value="chat">chat (/chat/completions)</option>
                <option value="responses">responses (/responses)</option>
              </select>
              <span className="text-xs text-gray-500">
                Default for this agent&apos;s sessions; a session can pick its own. Use the one the
                gateway serves for the model. Model params are sent as they are in either format.
              </span>
            </label>

            <label className="flex flex-col gap-1 text-sm text-gray-300">
              Model params (optional JSON)
              <textarea
                className={`${inputClass} min-h-[72px] font-mono`}
                placeholder={'{"temperature": 0.7, "reasoning_effort": "high"}'}
                value={paramsText}
                onChange={(e) => setParamsText(e.target.value)}
              />
              <span className={`text-xs ${paramsResult.error ? "text-red-400" : "text-gray-500"}`}>
                {paramsResult.error ??
                  "Merged into every model request. Provider-specific fields go under \"extra_body\". Applies to new sessions."}
              </span>
            </label>

            <div className="flex flex-col gap-1 text-sm text-gray-300">
              <label className="flex items-center gap-2 text-sm text-gray-200">
                <input
                  type="checkbox"
                  checked={form.config?.vision === true}
                  onChange={(e) =>
                    patch({ config: { ...form.config, vision: e.target.checked } })
                  }
                />
                Accept image input (vision)
              </label>
              <span className="text-xs text-gray-500">
                The model above must support image input.
              </span>
            </div>

            <div className="flex flex-col gap-1 text-sm text-gray-300">
              Plugin defaults
              <div className="bg-gray-900 border border-gray-700 rounded-lg p-2">
                <AgentPluginDefaults
                  value={form.config?.plugins}
                  onChange={(plugins) => {
                    const config = { ...(form.config ?? {}) };
                    if (plugins) config.plugins = plugins;
                    else delete config.plugins;
                    patch({ config });
                  }}
                />
              </div>
              <span className="text-xs text-gray-500">
                Copied into each new session of this agent. Existing sessions keep their settings.
              </span>
            </div>

            <div className="flex flex-col gap-1 text-sm text-gray-300">
              <label className="flex items-center gap-2 text-sm text-gray-200">
                <input
                  type="checkbox"
                  checked={form.config?.append_runtime_context !== false}
                  onChange={(e) =>
                    patch({
                      config: { ...form.config, append_runtime_context: e.target.checked },
                    })
                  }
                />
                Append runtime context
              </label>
              <span className="text-xs text-gray-500">
                Append OS, working directory and session start time to the system prompt
                when a session starts.
              </span>
            </div>
          </>
        )}

        <div className="flex justify-end gap-2 pt-2">
          <button
            onClick={onClose}
            className="px-4 py-2 rounded-lg bg-gray-900 border border-gray-600 hover:border-gray-400 text-sm text-gray-200"
          >
            Cancel
          </button>
          <button
            onClick={handleSave}
            disabled={saving || !form.name.trim() || !!paramsResult.error}
            className="px-4 py-2 rounded-lg bg-indigo-600 hover:bg-indigo-500 disabled:opacity-50 text-sm text-white font-medium"
          >
            {saving ? "Saving..." : "Save"}
          </button>
        </div>
      </div>
    </div>
  );
}

function ReadOnlyRow({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-1 text-sm text-gray-300">
      <span className="text-xs uppercase tracking-wide text-gray-500">{label}</span>
      {children}
    </div>
  );
}

// The read-only half of the modal: plain text and <pre> blocks, no inputs, no
// Save. Deliberately not the form with every field disabled — a file-backed
// template has no editable state here at all, and ToolPicker / SchemaForm /
// AgentPluginDefaults stay as they are for the editable case.
function FileAgentView({ agent, onClose }: { agent: AgentTemplate; onClose: () => void }) {
  const broken = isBrokenAgent(agent);
  const config = agent.config ?? {};
  return (
    <div className={shellClass}>
      <div
        data-testid="agent-file-view"
        className="bg-gray-800 border border-gray-700 rounded-xl w-full max-w-3xl max-h-[90vh] overflow-y-auto p-6 flex flex-col gap-4"
      >
        <h2 className="text-xl font-semibold text-white">{agent.name}</h2>

        <div className="rounded-lg border border-amber-800/60 bg-amber-950/30 px-3 py-2 text-xs text-amber-200">
          由本地文件热读托管，网页不能修改。请直接编辑该文件；移除目录即可退回数据库托管。
          {agent.path && (
            <div
              data-testid="agent-file-path"
              className="mt-1 font-mono break-all text-amber-300"
            >
              {agent.path}
            </div>
          )}
        </div>

        {broken ? (
          <div
            data-testid="agent-file-error"
            className="rounded border border-red-800 bg-red-950/50 px-3 py-2 text-xs text-red-200 break-words"
          >
            <div>{agent.error ?? "This agent file could not be read."}</div>
            {agent.path && <div className="mt-1 font-mono break-all">{agent.path}</div>}
          </div>
        ) : (
          <>
            <ReadOnlyRow label="id">
              <span className="font-mono text-gray-200 break-all">{agent.id}</span>
            </ReadOnlyRow>

            <ReadOnlyRow label="agent type">
              <span className="text-gray-200">{agent.agent_type}</span>
            </ReadOnlyRow>

            <ReadOnlyRow label="description">
              <span className="text-gray-200 whitespace-pre-wrap break-words">
                {agent.description || "—"}
              </span>
            </ReadOnlyRow>

            <ReadOnlyRow label="model">
              <span className="font-mono text-gray-200 break-all">
                {agent.openai_model}
                {" · "}
                {agent.openai_api_format ?? "chat"}
                {" · "}
                {agent.openai_base_url ?? "—"}
              </span>
            </ReadOnlyRow>

            <ReadOnlyRow label={`tools (${agent.tool_names.length})`}>
              {agent.tool_names.length === 0 ? (
                <span className="text-gray-500">—</span>
              ) : (
                <div data-testid="agent-file-tools" className="flex flex-wrap gap-1.5">
                  {agent.tool_names.map((name) => (
                    <span
                      key={name}
                      className="rounded border border-gray-700 bg-gray-900 px-2 py-0.5 font-mono text-xs text-gray-200"
                    >
                      {name}
                    </span>
                  ))}
                </div>
              )}
            </ReadOnlyRow>

            <ReadOnlyRow label="system prompt (prompt.md)">
              <pre
                data-testid="agent-file-prompt"
                className="max-h-96 overflow-auto whitespace-pre-wrap break-words rounded-lg border border-gray-700 bg-gray-900 p-3 font-mono text-xs text-gray-200"
              >
                {agent.system_prompt || "—"}
              </pre>
            </ReadOnlyRow>

            <ReadOnlyRow label="config">
              <pre
                data-testid="agent-file-config"
                className="max-h-64 overflow-auto whitespace-pre-wrap break-words rounded-lg border border-gray-700 bg-gray-900 p-3 font-mono text-xs text-gray-200"
              >
                {JSON.stringify(config, null, 2)}
              </pre>
            </ReadOnlyRow>
          </>
        )}

        <div className="flex justify-end pt-2">
          <button
            data-testid="agent-file-close"
            onClick={onClose}
            className="px-4 py-2 rounded-lg bg-gray-900 border border-gray-600 hover:border-gray-400 text-sm text-gray-200"
          >
            Close
          </button>
        </div>
      </div>
    </div>
  );
}
