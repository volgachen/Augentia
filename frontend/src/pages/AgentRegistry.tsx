import { useCallback, useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "../api/client";
import { errorText } from "../api/errors";
import type { AgentTemplate } from "../api/types";
import { isBrokenAgent, isFileBacked } from "../api/types";
import { useStore } from "../store/sessions";
import WorkingDirPicker from "../components/WorkingDirPicker";
import AgentDetailModal from "../components/AgentDetailModal";

const AGENT_TYPE_LABEL: Record<string, string> = {
  tool_use: "Tool Use",
};

// Same badge palette as the Plugins page (STATE_STYLE there), so a broken
// thing looks the same wherever it is listed.
const STATE_STYLE: Record<string, string> = {
  loaded: "bg-green-900 text-green-300",
  error: "bg-red-900 text-red-300",
};

const SOURCE_LABEL: Record<string, string> = {
  db: "db",
  file: "file",
};

export default function AgentRegistry() {
  const [agents, setAgents] = useState<AgentTemplate[]>([]);
  const [loading, setLoading] = useState(true);
  // Why the list itself could not be loaded (the backend is down, the address
  // is wrong). Kept apart from launchError, which is about one action.
  const [loadError, setLoadError] = useState<string | null>(null);
  const [launching, setLaunching] = useState<string | null>(null);
  const [launchError, setLaunchError] = useState<string | null>(null);
  const [pickerFor, setPickerFor] = useState<string | null>(null);
  // detail modal: undefined = closed, null = create, agent = edit
  const [editing, setEditing] = useState<AgentTemplate | null | undefined>(undefined);
  const launchSession = useStore((s) => s.launchSession);
  const setActive = useStore((s) => s.setActiveSession);
  const navigate = useNavigate();

  // A rejected list() used to leave the page on "Loading agents..." forever,
  // because loading was only cleared on success. Now every outcome ends the
  // spinner, and a failure says why and offers a retry.
  const reload = useCallback(async () => {
    try {
      setAgents(await api.agents.list());
      setLoadError(null);
    } catch (e) {
      setLoadError(errorText(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    // The state lands in the promise's callbacks, not in the effect body, so
    // this only starts the request; reload() swallows its own failures.
    void Promise.resolve().then(reload);
  }, [reload]);

  const handleDelete = async (agentId: string) => {
    if (!confirm("Delete this agent template?")) return;
    setLaunchError(null);
    try {
      await api.agents.delete(agentId);
      await reload();
    } catch (e) {
      setLaunchError(errorText(e));
    }
  };

  const activeAgent = agents.find((agent) => agent.id === pickerFor) ?? null;

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64 text-gray-400">
        Loading agents...
      </div>
    );
  }

  return (
    <div className="p-6">
      <div className="flex items-center justify-between mb-6">
        <h1 className="text-2xl font-semibold text-white">Agent Registry</h1>
        <button
          onClick={() => setEditing(null)}
          className="px-4 py-2 rounded-lg bg-indigo-600 hover:bg-indigo-500 text-white text-sm font-medium"
        >
          + New Agent
        </button>
      </div>
      {loadError && (
        <div className="mb-4 flex items-start gap-3 px-3 py-2 rounded-lg bg-red-900/40 border border-red-800 text-red-200 text-sm">
          <span className="font-mono break-all">{loadError}</span>
          <button
            type="button"
            data-testid="agents-retry"
            onClick={() => {
              setLoading(true);
              void reload();
            }}
            className="ml-auto shrink-0 rounded border border-red-700 px-2 py-0.5 text-xs hover:border-red-500"
          >
            Retry
          </button>
        </div>
      )}
      {launchError && (
        <div className="mb-4 px-3 py-2 rounded-lg bg-red-900/40 border border-red-800 text-red-200 text-sm font-mono">
          {launchError}
        </div>
      )}
      {!loadError && agents.length === 0 && (
        <p className="text-sm text-gray-500">No agent templates yet.</p>
      )}
      <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4">
        {agents.map((agent) => {
          const fileBacked = isFileBacked(agent);
          const broken = isBrokenAgent(agent);
          // A file owns this template, so the database cannot delete it (409)
          // and a broken one cannot start a session (422) — offer neither.
          const canDelete = !fileBacked;
          const canLaunch = !broken;
          return (
            <div
              key={agent.id}
              data-testid={`agent-card-${agent.id}`}
              className={`bg-gray-800 border rounded-xl p-5 flex flex-col gap-3 ${
                broken ? "border-red-800" : "border-gray-700"
              }`}
            >
              <div className="flex items-start justify-between gap-2">
                <h2 className="text-lg font-medium text-white">{agent.name}</h2>
                <span className="flex items-center gap-1.5">
                  <span
                    data-testid={`agent-source-${agent.id}`}
                    title={
                      fileBacked
                        ? "Read from a local file; edit the file, not this page"
                        : "Stored in the database"
                    }
                    className={`text-xs px-2 py-0.5 rounded-full whitespace-nowrap ${
                      fileBacked
                        ? "bg-amber-900/60 text-amber-300"
                        : "bg-gray-700 text-gray-300"
                    }`}
                  >
                    {SOURCE_LABEL[agent.source ?? "db"]}
                  </span>
                  <span className="text-xs px-2 py-0.5 rounded-full bg-indigo-900 text-indigo-300 whitespace-nowrap">
                    {AGENT_TYPE_LABEL[agent.agent_type] ?? agent.agent_type}
                  </span>
                  {broken && (
                    <span
                      data-testid={`agent-state-${agent.id}`}
                      className={`text-xs px-2 py-0.5 rounded-full whitespace-nowrap ${
                        STATE_STYLE[agent.state ?? "loaded"]
                      }`}
                    >
                      {agent.state}
                    </span>
                  )}
                </span>
              </div>
              <p className="text-sm text-gray-400 flex-1">{agent.description}</p>
              {fileBacked && agent.path && (
                <p
                  data-testid={`agent-path-${agent.id}`}
                  className="text-[11px] text-gray-500 font-mono truncate"
                  title={agent.path}
                >
                  {agent.path}
                </p>
              )}
              {broken && (
                <div
                  data-testid={`agent-error-${agent.id}`}
                  className="rounded border border-red-800 bg-red-950/50 px-3 py-2 text-xs text-red-200 break-words"
                >
                  {agent.error ?? "This agent file could not be read."}
                </div>
              )}

              <div className="flex items-center gap-3 text-xs">
                <button
                  data-testid={`agent-details-${agent.id}`}
                  onClick={() => setEditing(agent)}
                  className="text-indigo-400 hover:text-indigo-300"
                >
                  {fileBacked ? "Details" : "Edit / Details"}
                </button>
                {canDelete && (
                  <button
                    data-testid={`agent-delete-${agent.id}`}
                    onClick={() => handleDelete(agent.id)}
                    className="text-gray-500 hover:text-red-400"
                  >
                    Delete
                  </button>
                )}
              </div>

              <button
                data-testid={`agent-launch-${agent.id}`}
                onClick={() => {
                  setLaunchError(null);
                  setPickerFor(agent.id);
                }}
                disabled={!canLaunch || launching === agent.id}
                title={broken ? "Fix the agent file before starting a session" : undefined}
                className="w-full py-2 rounded-lg bg-indigo-600 hover:bg-indigo-500 disabled:opacity-50 disabled:cursor-not-allowed text-white text-sm font-medium transition-colors"
              >
                {launching === agent.id ? "Launching..." : "Launch"}
              </button>
            </div>
          );
        })}
      </div>

      <WorkingDirPicker
        open={pickerFor !== null}
        launching={launching === pickerFor}
        agentName={activeAgent?.name}
        onClose={() => {
          if (!launching) setPickerFor(null);
        }}
        onConfirm={async (value) => {
          if (!pickerFor) return;
          const agentId = pickerFor;
          setLaunching(agentId);
          setLaunchError(null);
          try {
            const sessionId = await launchSession(
              agentId,
              value.sourceDir,
              value.createMode,
              value.sessionName,
              value.additionalPrompt,
              value.additionalPromptPath,
            );
            setPickerFor(null);
            setActive(sessionId);
            navigate(`/console/${sessionId}`);
          } catch (e) {
            // A file that broke since the list was read fails here with 422;
            // errorText keeps the reason, not just "is invalid".
            setLaunchError(errorText(e));
          } finally {
            setLaunching(null);
          }
        }}
      />

      <AgentDetailModal
        open={editing !== undefined}
        agent={editing ?? null}
        onClose={() => setEditing(undefined)}
        onSaved={reload}
      />
    </div>
  );
}
