import { create } from "zustand";
import type { ApiFormat, CompressOptions, CompressResult, ImageRef, Message, Session, SessionCreateMode, SessionStatus, StreamEvent, Task } from "../api/types";
import { api, createSessionSocket } from "../api/client";
import { useToastStore } from "./toasts";

interface PendingConfirm {
  call_id: string;
  name: string;
  args: unknown;
}

// A message this client sent that the backend has not turned into a row yet.
// The console shows it as a chip under the transcript until the real USER
// frame (tagged with its client_id) arrives; a full history reload clears
// whatever is still unaccounted for.
export interface PendingSend {
  clientId: string;
  content: string;
  images?: ImageRef[];
  // "sending" until the backend's receipt says what it did with it.
  status: "sending" | "injected" | "queued";
}

// The backend's answer to a console message, delivered as a STATUS frame whose
// data is the JSON string {"injection": {...}}.
interface InjectionReceipt {
  status: "injected" | "queued";
  client_id?: string | null;
  queued_turns?: number;
}

interface SessionEntry {
  session: Session;
  events: StreamEvent[];
  socket: WebSocket | null;
  tasks: Task[];
  // True when this background session newly needs user attention and has not
  // been opened since that state change.
  attentionUnread: boolean;
  // Tool calls awaiting a human approve/deny decision (see TOOL_CONFIRM).
  pendingConfirms: PendingConfirm[];
  // Whether history includes rows the user deleted (shown greyed out).
  showDeleted?: boolean;
  // Messages sent from here that have not become rows yet (see PendingSend).
  pendingSends: PendingSend[];
  // User turns waiting behind the running one, as last reported by the backend
  // (session_state, GET /sessions/{id} or a receipt). > 0 means the session is
  // not idle whatever a single frame says.
  queuedTurns: number;
  // The most recent receipt, for the composer's one-line hint. Cleared when
  // that message's row arrives.
  sendNotice: { clientId: string; status: "injected" | "queued" } | null;
}

const IDLE_STATUSES: ReadonlySet<SessionStatus> = new Set<SessionStatus>([
  "WAITING_USER",
  "COMPLETED",
]);

// Write a session snapshot into an entry without letting it read as idle while
// work is still pending. A snapshot can be taken in the instant between two
// turns, when the stored status already says idle although the next turn is
// about to start; queuedTurns comes from the snapshot when the endpoint
// reports it (session_state, GET /sessions/{id}) and from what is already
// known otherwise (the list endpoint does not report it).
function applySnapshot(
  entry: SessionEntry,
  next: Session,
  queuedTurns: number,
): { session: Session; queuedTurns: number } {
  const busy = queuedTurns > 0 || entry.pendingSends.length > 0;
  return {
    session: busy && IDLE_STATUSES.has(next.status)
      ? { ...next, status: "RUNNING" as const }
      : next,
    queuedTurns,
  };
}

// Plain status payloads ("session_changed", "compressing"…) are not JSON
// objects, so the leading brace keeps them out of this path.
function parseInjectionReceipt(data: unknown): InjectionReceipt | null {
  if (typeof data !== "string" || !data.startsWith("{")) return null;
  try {
    const injection = (JSON.parse(data) as { injection?: InjectionReceipt }).injection;
    if (injection && (injection.status === "injected" || injection.status === "queued")) {
      return injection;
    }
  } catch {
    // not JSON — an ordinary status payload
  }
  return null;
}

// Unique per message: the backend echoes it on the receipt and on the saved
// row's USER frame, which is how a pending send is matched to its row.
let clientSeq = 0;
function newClientId(): string {
  clientSeq += 1;
  const rand = typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
    ? crypto.randomUUID()
    : Math.random().toString(36).slice(2);
  return `${Date.now().toString(36)}-${clientSeq}-${rand}`;
}

// Map a persisted Message into the StreamEvent shape the console renders, so
// REST-loaded history and live WS events share one render path.
function shouldMarkAttentionUnread(
  previous: SessionStatus,
  next: SessionStatus,
): boolean {
  return (
    previous !== next && (next === "WAITING_USER" || next === "WAITING_CONFIRM")
  );
}

// Field-by-field equality of two session snapshots (values are JSON: strings,
// numbers, booleans, null, and plain objects such as model_params). Every
// field counts, not just updated_at: computed fields like pending_joins and
// the DISPATCHING status change without touching the timestamp.
export function sameSession(a: Session, b: Session): boolean {
  return sameJson(a, b);
}

function sameJson(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (typeof a !== "object" || typeof b !== "object" || a === null || b === null) {
    return false;
  }
  if (Array.isArray(a) !== Array.isArray(b)) return false;
  const ak = Object.keys(a as object);
  const bk = Object.keys(b as object);
  if (ak.length !== bk.length) return false;
  const bo = b as Record<string, unknown>;
  return ak.every(
    (k) => Object.prototype.hasOwnProperty.call(bo, k)
      && sameJson((a as Record<string, unknown>)[k], bo[k]),
  );
}

function sessionDisplayName(session: Session): string {
  return session.title?.trim() || `Session ${session.id.slice(0, 8)}…`;
}

function toastTitle(session: Session): string {
  return `${sessionDisplayName(session)} · ${session.status}`;
}

function notifyWaitingUser(session: Session): void {
  useToastStore.getState().upsertToast({
    id: `${session.id}:WAITING_USER:${session.updated_at || session.last_message_at || Date.now()}`,
    sessionId: session.id,
    title: toastTitle(session),
    message: "完成本轮回复，点击查看",
    status: "WAITING_USER",
  });
}

function notifyWaitingConfirm(
  session: Session,
  confirm: PendingConfirm,
): void {
  useToastStore.getState().upsertToast({
    id: `${session.id}:confirm:${confirm.call_id}`,
    sessionId: session.id,
    title: toastTitle({ ...session, status: "WAITING_CONFIRM" }),
    message: `请求调用 ${confirm.name} 工具，点击查看`,
    status: "WAITING_CONFIRM",
    confirm: {
      callId: confirm.call_id,
      toolName: confirm.name,
      args: confirm.args,
    },
  });
}

function dismissSessionToasts(sessionId: string): void {
  useToastStore.getState().dismissSessionToasts(sessionId);
}

function isViewingSession(sessionId: string): boolean {
  if (typeof window === "undefined") return false;
  return window.location.pathname === `/console/${sessionId}`;
}

function toolMessageToEventData(content: string): string {
  try {
    const obj = JSON.parse(content);
    if (obj && typeof obj === "object") {
      if ("name" in obj && "result" in obj) {
        return content;
      }
      if (obj.role === "tool") {
        return JSON.stringify({
          call_id: typeof obj.tool_call_id === "string" ? obj.tool_call_id : undefined,
          name: "tool",
          result: obj.content ?? "",
        });
      }
    }
  } catch {
    // Legacy/plain tool output.
  }
  return JSON.stringify({ name: "tool", result: content });
}

// Summaries are recognized by metadata.cagent_name. Older CAgent versions
// stored them with these prefixes; strip one if present (newer rows have none).
const SUMMARY_PREFIXES: Record<string, { kind: "turn" | "range"; prefix: string }> = {
  turn_summary: { kind: "turn", prefix: "Summary of an earlier turn:\n" },
  range_summary: { kind: "range", prefix: "Summary of earlier messages:\n" },
};

// STATUS payload the backend sends after a turn that compressed history.
const HISTORY_COMPRESSED = "history_compressed";
// STATUS payload sent when a fork-dispatch branch's result was appended.
const HISTORY_JOINED = "history_joined";
// STATUS payload: the reported status may have changed outside a turn
// (fork-dispatch started or its last result joined); refetch the session.
const SESSION_CHANGED = "session_changed";
// STATUS payloads around a summarizer call: the session is COMPRESSING in
// between (the backend stores it; these keep the live view in step).
const COMPRESSING_STARTED = "compressing";
const COMPRESSING_ENDED = "compressing_done";

export function messageToEvent(m: Message): StreamEvent {
  let event = rowToEvent(m);
  // Only the delete button counts: compressed originals also have deleted_at,
  // but they are ordinary content shown when their summary is expanded.
  if (m.metadata?.deleted_by === "user") event = { ...event, deleted: true };
  const editedAt = m.metadata?.edited_at;
  if (typeof editedAt === "string" && editedAt) event = { ...event, editedAt };
  const owner = m.metadata?.borrowed_from;
  if (typeof owner === "string" && owner) event = { ...event, borrowedFrom: owner };
  // History rows: the server's own timestamp (exact).
  if (typeof m.created_at === "string" && m.created_at) event = { ...event, at: m.created_at };
  return event;
}

function rowToEvent(m: Message): StreamEvent {
  switch (m.role) {
    case "user": {
      const joined = m.metadata?.joined_from as
        | { session_id?: string; task?: string; ok?: boolean }
        | undefined;
      if (m.metadata?.cagent_name === "branch_summary" && joined?.session_id) {
        return {
          type: "compression",
          data: m.content,
          message_id: m.id,
          compression: {
            kind: "branch",
            branch: { sessionId: joined.session_id, task: joined.task ?? "", ok: joined.ok !== false },
          },
        };
      }
      const summaryKind = SUMMARY_PREFIXES[String(m.metadata?.cagent_name ?? "")];
      if (summaryKind) {
        return {
          type: "compression",
          data: m.content.startsWith(summaryKind.prefix)
            ? m.content.slice(summaryKind.prefix.length)
            : m.content,
          message_id: m.id,
          compression: {
            kind: summaryKind.kind,
            replacedCount: Array.isArray(m.metadata?.replaced_message_ids)
              ? m.metadata.replaced_message_ids.length
              : undefined,
          },
        };
      }
      return {
        type: "user",
        data: m.content,
        message_id: m.id,
        images: m.metadata?.images?.length ? m.metadata.images : undefined,
      };
    }
    case "tool_call":
      return { type: "tool_call", data: m.content, message_id: m.id };
    case "tool":
      return {
        type: "tool_result",
        data: toolMessageToEventData(m.content),
        message_id: m.id,
        images: m.metadata?.images?.length ? m.metadata.images : undefined,
      };
    case "system":
      return { type: "status", data: m.content, message_id: m.id };
    case "agent":
      return { type: "assistant_message", data: m.content, message_id: m.id };
    case "mark": {
      // Only compression_completed marks are served; data is the summary.
      let summary = "";
      try {
        summary = String(JSON.parse(m.content)?.content ?? "");
      } catch {
        // malformed mark — show an empty summary
      }
      return {
        type: "compression",
        data: summary,
        message_id: m.id,
        compression: { kind: "session" },
      };
    }
    default:
      return { type: "text", data: m.content, message_id: m.id };
  }
}

interface Store {
  sessions: Record<string, SessionEntry>;
  activeSessionId: string | null;

  setActiveSession: (id: string | null) => void;
  hydrateSessions: () => Promise<void>;
  openSession: (sessionId: string) => Promise<void>;
  launchSession: (
    agentId: string,
    sourceDir: string,
    createMode?: SessionCreateMode,
    title?: string | null,
    additionalPrompt?: string | null,
    additionalPromptPath?: string | null,
  ) => Promise<string>;
  // False when nothing could be sent (no live socket): the caller must then
  // keep the text in the composer instead of clearing it.
  sendMessage: (sessionId: string, content: string, images?: ImageRef[]) => boolean;
  cancelGeneration: (sessionId: string) => void;
  retryMessage: (sessionId: string, messageId: string, content: string) => Promise<void>;
  divergeFromMessage: (sessionId: string, messageId: string) => Promise<string>;
  deleteMessage: (sessionId: string, messageId: string) => Promise<void>;
  deleteMessages: (sessionId: string, messageIds: string[]) => Promise<void>;
  editMessage: (sessionId: string, messageId: string, content: string) => Promise<void>;
  setShowDeleted: (sessionId: string, show: boolean) => Promise<void>;
  compressSession: (sessionId: string, options?: CompressOptions) => Promise<CompressResult>;
  resolveConfirm: (sessionId: string, callId: string, approved: boolean, message?: string) => void;
  disconnectSession: (sessionId: string) => void;
  closeSession: (sessionId: string) => Promise<void>;
  renameSession: (sessionId: string, title: string) => Promise<void>;
  unlinkParent: (sessionId: string) => Promise<void>;
  reparentSession: (sessionId: string, parentSessionId: string | null) => Promise<Session>;
  setDispatchMode: (sessionId: string, enabled: boolean) => Promise<void>;
  ackFailedJoins: (sessionId: string) => Promise<void>;
  updateWorkingDir: (
    sessionId: string,
    workingDir: string,
    updatePrompt: boolean,
  ) => Promise<{ prompt_updated: boolean }>;
  updateModel: (
    sessionId: string,
    model: string | null,
    modelParams: Record<string, unknown> | null,
    apiFormat: ApiFormat | null,
  ) => Promise<void>;
  refreshSession: (sessionId: string) => Promise<void>;
  fetchTasks: (sessionId: string) => Promise<void>;
}

export const useStore = create<Store>((set, get) => {
  // Open a WS for a session and wire its frames into the store. Shared by
  // launchSession (sessions we start here) and openSession (sessions started
  // elsewhere — e.g. spawned by a subagent — that we're now viewing).
  const reloadHistory = async (sessionId: string) => {
    const messages = await api.sessions.messages(sessionId, !!get().sessions[sessionId]?.showDeleted);
    set((s) => {
      const cur = s.sessions[sessionId];
      if (!cur) return s;
      return {
        sessions: {
          ...s.sessions,
          // The whole transcript is replaced, so a send we were still waiting
          // for is either in it now (the chip would double it) or will arrive
          // as its own USER frame; either way it must not linger.
          [sessionId]: {
            ...cur,
            events: messages.map(messageToEvent),
            pendingSends: [],
            sendNotice: null,
          },
        },
      };
    });
  };

  const attachSocket = (sessionId: string): WebSocket => {
    const socket = createSessionSocket(sessionId);

    socket.onmessage = (e) => {
      const frame = JSON.parse(e.data);
      if (frame.type === "usage") {
        // The turn's token footprint: not a transcript row, so it must never
        // reach entry.events (it would render as a line of raw JSON).
        return;
      }
      if (frame.type === "status") {
        const receipt = parseInjectionReceipt(frame.data);
        if (receipt) {
          set((s) => {
            const entry = s.sessions[sessionId];
            if (!entry) return s;
            const queuedTurns = receipt.queued_turns ?? entry.queuedTurns;
            const clientId = receipt.client_id;
            const pendingSends = clientId
              ? entry.pendingSends.map((p) =>
                  p.clientId === clientId ? { ...p, status: receipt.status } : p)
              : entry.pendingSends;
            return {
              sessions: {
                ...s.sessions,
                [sessionId]: {
                  ...entry,
                  pendingSends,
                  queuedTurns,
                  sendNotice: clientId ? { clientId, status: receipt.status } : entry.sendNotice,
                },
              },
            };
          });
          return;
        }
      }
      if (frame.type === "status" && frame.data === SESSION_CHANGED) {
        void get().refreshSession(sessionId).catch(() => {});
        return;
      }
      if (frame.type === "status" && (frame.data === COMPRESSING_STARTED || frame.data === COMPRESSING_ENDED)) {
        if (frame.data === COMPRESSING_STARTED) {
          set((s) => {
            const entry = s.sessions[sessionId];
            if (!entry) return s;
            return {
              sessions: {
                ...s.sessions,
                [sessionId]: { ...entry, session: { ...entry.session, status: "COMPRESSING" } },
              },
            };
          });
        } else {
          // Back to whatever it was (still RUNNING inside a turn, idle after a
          // manual compression): ask the backend.
          void get().refreshSession(sessionId).catch(() => {});
        }
        return;
      }
      if (frame.type === "status" && (frame.data === HISTORY_COMPRESSED || frame.data === HISTORY_JOINED)) {
        // A summary just replaced rows this client still shows; they are now
        // soft-deleted server-side, so reload the transcript.
        void reloadHistory(sessionId);
        return;
      }
      set((s) => {
        const entry = s.sessions[sessionId];
        if (!entry) return s;
        if (frame.type === "session_state") {
          const snapshot = frame.data as Session;
          // session_state comes straight from the live runner, so its
          // queued_turns is authoritative (unlike the list endpoint's).
          const applied = applySnapshot(entry, snapshot, snapshot.queued_turns ?? 0);
          const becameWaiting = shouldMarkAttentionUnread(
            entry.session.status,
            applied.session.status,
          );
          const isCurrent = s.activeSessionId === sessionId || isViewingSession(sessionId);
          if (!isCurrent && becameWaiting && applied.session.status === "WAITING_USER") {
            notifyWaitingUser(applied.session);
          }
          return {
            sessions: {
              ...s.sessions,
              [sessionId]: {
                ...entry,
                session: applied.session,
                queuedTurns: applied.queuedTurns,
                attentionUnread: isCurrent
                  ? false
                  : entry.attentionUnread || becameWaiting,
              },
            },
          };
        }
        const isTerminal = frame.type === "done" || frame.type === "error";
        const isUser = frame.type === "user";
        // A USER frame tagged with a client_id is the row one of our pending
        // sends became: the chip has done its job. The frame still goes into
        // the transcript like any other.
        const clientId = isUser ? (frame.client_id ?? null) : null;
        const pendingSends = clientId
          ? entry.pendingSends.filter((p) => p.clientId !== clientId)
          : entry.pendingSends;
        const sendNotice = clientId && entry.sendNotice?.clientId === clientId
          ? null
          : entry.sendNotice;
        // What is still ahead of this session. A "done" only means idle when
        // nothing follows it: a message queued behind the running turn (or one
        // of ours not accounted for yet) means the next turn starts right
        // after, and showing "waiting for you" for that instant would flicker.
        const busyAhead = pendingSends.length > 0 || entry.queuedTurns > 0;
        const inferredStatus: SessionStatus | null =
          frame.type === "tool_confirm"
            ? "WAITING_CONFIRM"
            : frame.type === "done"
              ? busyAhead
                ? "RUNNING"
                // An idle session in dispatch mode reports DISPATCHING.
                : entry.session.dispatch_mode
                  ? "DISPATCHING"
                  : "WAITING_USER"
              : frame.type === "error"
                ? "ERROR"
                : isUser || frame.type === "tool_result"
                  ? "RUNNING"
                  : null;
        const nextSession = inferredStatus
          ? { ...entry.session, status: inferredStatus }
          : entry.session;
        const isCurrent = s.activeSessionId === sessionId || isViewingSession(sessionId);
        const becameWaiting = shouldMarkAttentionUnread(
          entry.session.status,
          nextSession.status,
        );
        // A turn ended with work still ahead: hold the busy look, then ask the
        // backend what is really pending (it may be another client's message,
        // and an accepted injection may have been re-queued as its own turn).
        if (frame.type === "done" && busyAhead) {
          void get().refreshSession(sessionId).catch(() => {});
        }

        // A tool_confirm frame carries {call_id,name,args}: enqueue an
        // interactive approve/deny card without adding an extra session log row.
        let pendingConfirms = entry.pendingConfirms;
        let shouldAppendEvent = true;
        if (frame.type === "tool_confirm") {
          try {
            const obj = JSON.parse(frame.data);
            const confirm = { call_id: obj.call_id, name: obj.name, args: obj.args };
            pendingConfirms = [...pendingConfirms, confirm];
            shouldAppendEvent = false;
            if (!isCurrent && confirm.call_id) {
              notifyWaitingConfirm(nextSession, confirm);
            }
          } catch {
            // malformed — leave the queue as-is
          }
        } else if (frame.type === "tool_result") {
          // The gate cleared (approved-and-ran or denied): drop the oldest
          // pending card for this tool name. We match by name because the
          // result frame carries {name,result} but not call_id.
          try {
            const obj = JSON.parse(frame.data);
            const idx = pendingConfirms.findIndex((p) => p.name === obj.name);
            if (idx !== -1) {
              pendingConfirms = pendingConfirms.filter((_, i) => i !== idx);
            }
          } catch {
            // ignore
          }
        } else if (isTerminal) {
          pendingConfirms = [];
        }

        if (!isCurrent && becameWaiting && nextSession.status === "WAITING_USER") {
          notifyWaitingUser(nextSession);
        }

        return {
          sessions: {
            ...s.sessions,
            [sessionId]: {
              ...entry,
              session: nextSession,
              events: shouldAppendEvent
                ? // The stream frame carries no timestamp: stamp it with the
                  // client clock as it arrives. Better an approximate time than
                  // a live row with no time at all; a later history reload
                  // replaces it with the server's created_at.
                  [...entry.events, { ...(frame as StreamEvent), at: new Date().toISOString() }]
                : entry.events,
              pendingConfirms,
              pendingSends,
              sendNotice,
              attentionUnread: isCurrent
                ? false
                : entry.attentionUnread || becameWaiting,
            },
          },
        };
      });
    };

    socket.onclose = () => {
      // Drop the dead socket from the store so the page re-renders and shows
      // the session as disconnected (the dot by the title turns gray) even
      // when the backend is unreachable and the refresh below fails. Only if
      // it is still this socket: reloadAround closes one and attaches the next.
      set((s) => {
        const entry = s.sessions[sessionId];
        if (!entry || entry.socket !== socket) return s;
        return { sessions: { ...s.sessions, [sessionId]: { ...entry, socket: null } } };
      });
      // Refresh session status from server on disconnect
      get().refreshSession(sessionId).catch(() => {});
    };

    return socket;
  };

  // Run a history change that makes the backend rebuild the live runner
  // (delete, edit), which closes this socket: drop it first, then reload the
  // session and its history and reconnect, whether or not the change worked.
  const reloadAround = async (sessionId: string, change: () => Promise<unknown>) => {
    get().sessions[sessionId]?.socket?.close();
    try {
      await change();
    } finally {
      const [session, messages] = await Promise.all([
        api.sessions.get(sessionId),
        api.sessions.messages(sessionId, !!get().sessions[sessionId]?.showDeleted),
      ]);
      const socket = attachSocket(sessionId);
      set((s) => {
        const cur = s.sessions[sessionId];
        if (!cur) return s;
        // A fresh transcript replaces everything we held, so any send we were
        // still waiting for is in it now (or will arrive as its own frame).
        const applied = applySnapshot(cur, session, session.queued_turns ?? 0);
        return {
          sessions: {
            ...s.sessions,
            [sessionId]: {
              ...cur,
              session: applied.session,
              queuedTurns: applied.queuedTurns,
              events: messages.map(messageToEvent),
              socket,
              pendingSends: [],
              sendNotice: null,
            },
          },
        };
      });
    }
  };

  return {
    sessions: {},
    activeSessionId: null,

    setActiveSession: (id) =>
      set((s) => {
        if (!id) return { activeSessionId: id };
        dismissSessionToasts(id);
        const entry = s.sessions[id];
        if (!entry) return { activeSessionId: id };
        return {
          activeSessionId: id,
          sessions: {
            ...s.sessions,
            [id]: { ...entry, attentionUnread: false },
          },
        };
      }),

    // Pull every session the gateway knows about and merge any we don't already
    // track into the store as display-only entries (no live socket). Sessions we
    // launched in this tab keep their socket/events untouched; we only refresh
    // their session metadata. Lets the dashboard show the full derivation tree
    // even across a page reload.
    hydrateSessions: async () => {
      const remote = await api.sessions.list();
      set((s) => {
        const remoteIds = new Set(remote.map((session) => session.id));
        const next = Object.fromEntries(
          Object.entries(s.sessions).filter(([id]) => remoteIds.has(id)),
        ) as Record<string, SessionEntry>;
        // Whether anything differs from the current store. When nothing does,
        // the current state is returned as is: zustand compares by identity,
        // so a fresh object here would re-render every subscriber of
        // `sessions` on every poll even though no session changed.
        let changed = Object.keys(next).length !== Object.keys(s.sessions).length;
        for (const session of remote) {
          const existing = next[session.id];
          if (existing) {
            const becameWaiting = shouldMarkAttentionUnread(
              existing.session.status,
              session.status,
            );
            const isCurrent = s.activeSessionId === session.id || isViewingSession(session.id);
            if (!isCurrent && becameWaiting) {
              if (session.status === "WAITING_USER") {
                notifyWaitingUser(session);
              } else if (session.status === "WAITING_CONFIRM") {
                useToastStore.getState().upsertToast({
                  id: `${session.id}:WAITING_CONFIRM:${session.updated_at || Date.now()}`,
                  sessionId: session.id,
                  title: toastTitle(session),
                  message: "请求工具调用确认，点击查看",
                  status: "WAITING_CONFIRM",
                });
              }
            }
            const attentionUnread = isCurrent
              ? false
              : existing.attentionUnread || becameWaiting;
            // The list endpoint reports no queued_turns, so what we already
            // know about pending work is all there is: never let a poll read
            // as "idle" while a turn is still queued behind the running one.
            const queuedTurns = existing.queuedTurns;
            const applied = applySnapshot(existing, session, queuedTurns);
            // Unchanged session and flag: keep the entry object itself.
            if (attentionUnread === existing.attentionUnread
                && queuedTurns === existing.queuedTurns
                && sameSession(existing.session, applied.session)) {
              continue;
            }
            changed = true;
            next[session.id] = {
              ...existing,
              session: applied.session,
              queuedTurns,
              attentionUnread,
            };
          } else {
            changed = true;
            next[session.id] = {
              session,
              events: [],
              socket: null,
              tasks: [],
              attentionUnread: false,
              pendingConfirms: [],
              pendingSends: [],
              queuedTurns: session.queued_turns ?? 0,
              sendNotice: null,
            };
          }
        }
        return changed ? { sessions: next } : s;
      });
    },

    // Open a session for viewing: backfill its message history from REST, and
    // attach a live WS if one isn't already connected. Used when navigating to
    // a session we didn't launch in this tab (subagent-spawned, another tab,
    // post-reload) — those arrive via hydrateSessions with events:[] socket:null
    // and would otherwise render an empty console.
    openSession: async (sessionId) => {
      const existing = get().sessions[sessionId];
      // Already live in this tab (launched here / mid-stream / opened a moment
      // ago): don't clobber the in-memory buffer or open a second socket. The
      // socket is written synchronously below before any await, so React
      // StrictMode's double-invoke (and rapid re-navigation) hits this guard on
      // the second call instead of racing to create a duplicate stream.
      if (existing?.socket) {
        set((s) => {
          const entry = s.sessions[sessionId];
          return {
            activeSessionId: sessionId,
            sessions: entry
              ? {
                  ...s.sessions,
                  [sessionId]: { ...entry, attentionUnread: false },
                }
              : s.sessions,
          };
        });
        return;
      }

      // Synchronously claim the slot: attach the socket and store it before the
      // first await. zustand's set is synchronous, so a concurrent call now sees
      // socket != null above and bails out.
      const socket = attachSocket(sessionId);
      set((s) => {
        const entry = s.sessions[sessionId];
        return {
          activeSessionId: sessionId,
          sessions: {
            ...s.sessions,
            [sessionId]: entry
              ? // Drop the stale buffer: after a disconnect this entry still
                // holds the events from before it, and the backfill below
                // prepends fresh history to whatever is here. Keeping them
                // would splice that old copy after the new history (a summary
                // from days ago appearing under today's messages). From now
                // until the history lands, this holds only frames the new
                // socket delivers. The same goes for sends we were waiting on:
                // the backfill either contains them or their frame is still
                // to come, so keeping the chips could only strand them.
                {
                  ...entry,
                  events: [],
                  socket,
                  attentionUnread: false,
                  pendingSends: [],
                  sendNotice: null,
                }
              // Placeholder until we fetch the record below; status is provisional.
              : {
                  session: {
                    id: sessionId,
                    agent_id: "",
                    title: null,
                    working_dir: null,
                    parent_session_id: null,
                    additional_prompt: null,
                    additional_prompt_path: null,
                    status: "INITIALIZING",
                    created_at: "",
                    updated_at: "",
                    last_message_at: null,
                    deleted_at: null,
                  },
                  events: [],
                  socket,
                  tasks: [],
                  attentionUnread: false,
                  pendingConfirms: [],
                  pendingSends: [],
                  queuedTurns: 0,
                  sendNotice: null,
                },
          },
        };
      });

      // Backfill: fetch the session record (if we lacked it) and history, then
      // merge in without disturbing the socket or any live events the WS may
      // have already appended.
      const needsSession = !existing?.session;
      const [fetchedSession, messages] = await Promise.all([
        needsSession ? api.sessions.get(sessionId) : Promise.resolve(null),
        api.sessions.messages(sessionId, !!get().sessions[sessionId]?.showDeleted),
      ]);
      const history = messages.map(messageToEvent);

      set((s) => {
        const entry = s.sessions[sessionId];
        if (!entry) return s;
        // A frame can arrive while the history request is in flight and be
        // part of that same history once it lands (a message that finished
        // persisting just as we asked). Drop such duplicates by message_id;
        // frames without one (streaming deltas, done, error…) are kept.
        const historyIds = new Set(
          history.flatMap((e) => (e.message_id ? [e.message_id] : [])),
        );
        const liveEvents = entry.events.filter(
          (e) => !e.message_id || !historyIds.has(e.message_id),
        );
        return {
          sessions: {
            ...s.sessions,
            [sessionId]: {
              ...entry,
              session: fetchedSession ?? entry.session,
              // History first, then events the live socket delivered that the
              // history does not already contain.
              events: [...history, ...liveEvents],
            },
          },
        };
      });
    },

    launchSession: async (
      agentId,
      sourceDir,
      createMode = "use_existing_directory",
      title = null,
      additionalPrompt = null,
      additionalPromptPath = null,
    ) => {
      const session = await api.sessions.create(
        agentId,
        sourceDir,
        createMode,
        title,
        additionalPrompt,
        additionalPromptPath,
      );
      const socket = attachSocket(session.id);

      set((s) => ({
        sessions: {
          ...s.sessions,
          [session.id]: {
            session,
            events: [],
            socket,
            tasks: [],
            attentionUnread: false,
            pendingConfirms: [],
            pendingSends: [],
            queuedTurns: 0,
            sendNotice: null,
          },
        },
      }));

      return session.id;
    },

    sendMessage: (sessionId, content, images) => {
      const entry = get().sessions[sessionId];
      // Nothing to send on: say so, so the composer keeps the text instead of
      // clearing it and losing what was typed.
      if (!entry?.socket || entry.socket.readyState !== WebSocket.OPEN) return false;
      const clientId = newClientId();
      entry.socket.send(JSON.stringify({
        content,
        ...(images && images.length ? { images } : {}),
        // "auto": the running turn takes it before its next step when it can,
        // otherwise it becomes the next turn. The backend says which.
        mode: "auto",
        client_id: clientId,
      }));
      set((s) => {
        const cur = s.sessions[sessionId];
        if (!cur) return s;
        return {
          sessions: {
            ...s.sessions,
            [sessionId]: {
              ...cur,
              session: { ...cur.session, status: "RUNNING" },
              // Shown as a chip until the row's USER frame arrives. Deliberately
              // not in events: a history reload would drop or duplicate it.
              pendingSends: [
                ...cur.pendingSends,
                {
                  clientId,
                  content,
                  ...(images && images.length ? { images } : {}),
                  status: "sending" as const,
                },
              ],
            },
          },
        };
      });
      return true;
    },

    cancelGeneration: (sessionId) => {
      const entry = get().sessions[sessionId];
      if (!entry?.socket) return;
      entry.socket.send(JSON.stringify({ cancel: true }));
      set((s) => {
        const cur = s.sessions[sessionId];
        if (!cur) return s;
        // Only the running turn is cancelled. Anything queued behind it (or
        // accepted for it and not delivered yet) still runs, so the session
        // is not idle if something is pending; the backend re-reports the
        // rest as it goes.
        const busyAhead = cur.pendingSends.length > 0 || cur.queuedTurns > 0;
        return {
          sessions: {
            ...s.sessions,
            [sessionId]: {
              ...cur,
              session: { ...cur.session, status: busyAhead ? "RUNNING" : "WAITING_USER" },
              pendingConfirms: [],
            },
          },
        };
      });
      void get().refreshSession(sessionId).catch(() => {});
    },

    renameSession: async (sessionId, title) => {
      const updated = await api.sessions.updateTitle(sessionId, title);
      set((s) => {
        const entry = s.sessions[sessionId];
        if (!entry) return s;
        return {
          sessions: {
            ...s.sessions,
            [sessionId]: { ...entry, session: updated },
          },
        };
      });
    },

    setDispatchMode: async (sessionId, enabled) => {
      const updated = await api.sessions.setDispatchMode(sessionId, enabled);
      set((s) => {
        const entry = s.sessions[sessionId];
        if (!entry) return s;
        return { sessions: { ...s.sessions, [sessionId]: { ...entry, session: updated } } };
      });
    },

    ackFailedJoins: async (sessionId) => {
      const updated = await api.sessions.ackFailedJoins(sessionId);
      set((s) => {
        const entry = s.sessions[sessionId];
        if (!entry) return s;
        return { sessions: { ...s.sessions, [sessionId]: { ...entry, session: updated } } };
      });
    },

    unlinkParent: async (sessionId) => {
      const updated = await api.sessions.unlinkParent(sessionId);
      set((s) => {
        const entry = s.sessions[sessionId];
        if (!entry) return s;
        return {
          sessions: {
            ...s.sessions,
            [sessionId]: { ...entry, session: updated },
          },
        };
      });
    },

    // Re-parent (null detaches). The returned session is written back at
    // once, keeping events / socket / tasks, so the tree updates without
    // waiting for the next hydrate poll.
    reparentSession: async (sessionId, parentSessionId) => {
      const updated = await api.sessions.setParent(sessionId, parentSessionId);
      set((s) => {
        const entry = s.sessions[sessionId];
        if (!entry) return s;
        return {
          sessions: {
            ...s.sessions,
            [sessionId]: { ...entry, session: updated },
          },
        };
      });
      return updated;
    },

    retryMessage: async (sessionId, messageId, content) => {
      const entry = get().sessions[sessionId];
      entry?.socket?.close();
      await api.sessions.retryMessage(sessionId, messageId, content);
      const [session, messages] = await Promise.all([
        api.sessions.get(sessionId),
        api.sessions.messages(sessionId, !!get().sessions[sessionId]?.showDeleted),
      ]);
      const socket = attachSocket(sessionId);
      const history = messages.map(messageToEvent);
      set((s) => {
        const cur = s.sessions[sessionId];
        if (!cur) return s;
        // The transcript is replaced, so anything we were waiting for is in it
        // now (or will come as its own frame).
        const applied = applySnapshot(cur, session, session.queued_turns ?? 0);
        return {
          sessions: {
            ...s.sessions,
            [sessionId]: {
              ...cur,
              session: applied.session,
              queuedTurns: applied.queuedTurns,
              events: history,
              socket,
              pendingConfirms: [],
              pendingSends: [],
              sendNotice: null,
            },
          },
        };
      });
    },

    divergeFromMessage: async (sessionId, messageId) => {
      const session = await api.sessions.divergeFromMessage(sessionId, messageId);
      await get().hydrateSessions();
      return session.id;
    },

    setShowDeleted: async (sessionId, show) => {
      set((s) => {
        const cur = s.sessions[sessionId];
        if (!cur) return s;
        return { sessions: { ...s.sessions, [sessionId]: { ...cur, showDeleted: show } } };
      });
      await reloadHistory(sessionId);
    },

    deleteMessage: (sessionId, messageId) => get().deleteMessages(sessionId, [messageId]),

    deleteMessages: async (sessionId, messageIds) => {
      await reloadAround(sessionId, async () => {
        if (messageIds.length === 1) await api.sessions.deleteMessage(sessionId, messageIds[0]);
        else await api.sessions.deleteMessages(sessionId, messageIds);
      });
    },

    editMessage: async (sessionId, messageId, content) => {
      await reloadAround(sessionId, () => api.sessions.editMessage(sessionId, messageId, content));
    },


    updateWorkingDir: async (sessionId, workingDir, updatePrompt) => {
      // Like deleteMessage: the backend rebuilds a live runner, which closes
      // this socket, so drop it first and reattach once the change is in.
      const hadSocket = !!get().sessions[sessionId]?.socket;
      get().sessions[sessionId]?.socket?.close();
      try {
        const r = await api.sessions.updateWorkingDir(sessionId, workingDir, updatePrompt);
        return { prompt_updated: r.prompt_updated };
      } finally {
        const session = await api.sessions.get(sessionId);
        const socket = hadSocket ? attachSocket(sessionId) : null;
        set((s) => {
          const cur = s.sessions[sessionId];
          if (!cur) return s;
          return {
            sessions: {
              ...s.sessions,
              [sessionId]: { ...cur, session, socket: socket ?? cur.socket },
            },
          };
        });
      }
    },

    updateModel: async (sessionId, model, modelParams, apiFormat) => {
      // Same as updateWorkingDir: a live runner is rebuilt, which closes this
      // socket, so drop it first and reattach once the change is in.
      const hadSocket = !!get().sessions[sessionId]?.socket;
      get().sessions[sessionId]?.socket?.close();
      try {
        await api.sessions.updateModel(sessionId, model, modelParams, apiFormat);
      } finally {
        const session = await api.sessions.get(sessionId);
        const socket = hadSocket ? attachSocket(sessionId) : null;
        set((s) => {
          const cur = s.sessions[sessionId];
          if (!cur) return s;
          return {
            sessions: {
              ...s.sessions,
              [sessionId]: { ...cur, session, socket: socket ?? cur.socket },
            },
          };
        });
      }
    },

    compressSession: async (sessionId, options) => {
      const result = await api.sessions.compress(sessionId, options);
      if (result.status === "compressed") {
        // Reload history so the compression divider appears in place; keep
        // the live socket and any events it delivered meanwhile.
        const messages = await api.sessions.messages(sessionId, !!get().sessions[sessionId]?.showDeleted);
        set((s) => {
          const cur = s.sessions[sessionId];
          if (!cur) return s;
          // The transcript is replaced, so a send we were waiting on is in it
          // now; its chip would only duplicate the row.
          return {
            sessions: {
              ...s.sessions,
              [sessionId]: {
                ...cur,
                events: messages.map(messageToEvent),
                pendingSends: [],
                sendNotice: null,
              },
            },
          };
        });
      }
      return result;
    },

    resolveConfirm: (sessionId, callId, approved, message) => {
      const entry = get().sessions[sessionId];
      if (!entry?.socket) return;
      useToastStore.getState().dismissToast(`${sessionId}:confirm:${callId}`);
      entry.socket.send(
        JSON.stringify({
          decision: approved ? "approve" : "deny",
          call_id: callId,
          message: message || undefined,
        }),
      );
      // Optimistically drop the card; the eventual tool_result would clear it
      // too, but removing it now keeps the UI responsive.
      set((s) => {
        const cur = s.sessions[sessionId];
        if (!cur) return s;
        return {
          sessions: {
            ...s.sessions,
            [sessionId]: {
              ...cur,
              pendingConfirms: cur.pendingConfirms.filter(
                (p) => p.call_id !== callId,
              ),
            },
          },
        };
      });
    },

    disconnectSession: (sessionId) => {
      const entry = get().sessions[sessionId];
      if (!entry) return;
      entry.socket?.close();
      dismissSessionToasts(sessionId);
      set((s) => {
        const current = s.sessions[sessionId];
        if (!current) return s;
        return {
          sessions: {
            ...s.sessions,
            [sessionId]: { ...current, socket: null, generating: false },
          },
          activeSessionId:
            s.activeSessionId === sessionId ? null : s.activeSessionId,
        };
      });
    },

    closeSession: async (sessionId) => {
      dismissSessionToasts(sessionId);
      const entry = get().sessions[sessionId];
      entry?.socket?.close();
      await api.sessions.delete(sessionId);
      set((s) => {
        const next = { ...s.sessions };
        delete next[sessionId];
        return {
          sessions: next,
          activeSessionId: s.activeSessionId === sessionId ? null : s.activeSessionId,
        };
      });
    },

    refreshSession: async (sessionId) => {
      const session = await api.sessions.get(sessionId);
      set((s) => {
        const entry = s.sessions[sessionId];
        if (!entry) return s;
        // The one endpoint that reports queued_turns from the live runner, so
        // this is where a suppressed "idle" finally converges (or not).
        const applied = applySnapshot(entry, session, session.queued_turns ?? 0);
        return {
          sessions: {
            ...s.sessions,
            [sessionId]: {
              ...entry,
              session: applied.session,
              queuedTurns: applied.queuedTurns,
            },
          },
        };
      });
    },

    // Refetch the session's task list (task_list_id == session id). Called
    // reactively when new stream events arrive, since task_* tool calls — the
    // only thing that mutates tasks — surface as those events. No-op if we're
    // not tracking the session.
    fetchTasks: async (sessionId) => {
      if (!get().sessions[sessionId]) return;
      const tasks = await api.sessions.tasks(sessionId);
      set((s) => {
        const entry = s.sessions[sessionId];
        if (!entry) return s;
        return {
          sessions: { ...s.sessions, [sessionId]: { ...entry, tasks } },
        };
      });
    },
  };
});
