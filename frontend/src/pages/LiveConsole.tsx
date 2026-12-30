import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useParams, useNavigate, useSearchParams, useOutletContext } from "react-router-dom";
import { messageToEvent, useStore } from "../store/sessions";
import { CompressedLoaderContext } from "../components/console/compressedLoader";
import { MessageFocusContext, type MessageFocus } from "../components/console/messageFocus";
import { api } from "../api/client";
import { agentAcceptsImages } from "../api/types";
import type { AgentTemplate, SummaryBreakdownItem } from "../api/types";
import TaskListPanel from "../components/TaskListPanel";
import SubAgentListPanel from "../components/SubAgentListPanel";
import SessionConfigPanel from "../components/SessionConfigPanel";
import ToolConfirmPanel from "../components/ToolConfirmPanel";
import ToolPermissionsPanel from "../components/ToolPermissionsPanel";
import SessionPluginsPanel from "../components/SessionPluginsPanel";
import SystemPromptPanel from "../components/SystemPromptPanel";
import ShareButton from "../components/ShareButton";
import WorkingDirEditor from "../components/WorkingDirEditor";
import ModelEditor from "../components/ModelEditor";
import BranchIcon from "../components/BranchIcon";
import FailedJoinsBadge from "../components/FailedJoinsBadge";
import { AttachmentTray } from "../components/ImageAttachments";
import { ACCEPTED_IMAGE_TYPES, useImageAttachments } from "../hooks/useImageAttachments";
import { useContextTokens } from "../hooks/useContextTokens";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import ConsoleItemLine from "../components/console/ConsoleItemLine";
import {
  buildConsoleItems,
  isCompressionGroup,
  isToolCallView,
  itemBorrowedFrom,
  itemMessageId,
} from "../components/console/items";
import type { ConsoleItem } from "../components/console/items";
import { statusLabel, statusTitle } from "../components/statusLabel";

export default function LiveConsole() {
  const { sessionId } = useParams<{ sessionId: string }>();
  // The shell hands down a way to open the session switcher: on a phone this
  // page hides the nav bar that used to carry that button (see App.tsx).
  const { openSessions } = useOutletContext<{ openSessions: () => void }>();
  // ?m=<message id>: scroll to that message once it is loaded (the "branched
  // from" link of a branch points at its divergence point this way).
  const [searchParams] = useSearchParams();
  const jumpTarget = searchParams.get("m");
  const jumpedFor = useRef<string | null>(null);
  const navigate = useNavigate();
  const sessions = useStore((s) => s.sessions);
  const sendMessage = useStore((s) => s.sendMessage);
  const cancelGeneration = useStore((s) => s.cancelGeneration);
  const retryMessage = useStore((s) => s.retryMessage);
  const divergeFromMessage = useStore((s) => s.divergeFromMessage);
  const deleteMessage = useStore((s) => s.deleteMessage);
  const deleteMessages = useStore((s) => s.deleteMessages);
  const editMessage = useStore((s) => s.editMessage);
  const setShowDeleted = useStore((s) => s.setShowDeleted);
  const setDispatchMode = useStore((s) => s.setDispatchMode);
  const [modeError, setModeError] = useState<{ scope: string; text: string } | null>(null);
  const compressSession = useStore((s) => s.compressSession);
  const resolveConfirm = useStore((s) => s.resolveConfirm);
  const openSession = useStore((s) => s.openSession);
  const fetchTasks = useStore((s) => s.fetchTasks);
  const hydrateSessions = useStore((s) => s.hydrateSessions);
  const [input, setInput] = useState("");
  const [editingMessageId, setEditingMessageId] = useState<string | null>(null);
  const [editingContent, setEditingContent] = useState("");
  const bottomRef = useRef<HTMLDivElement>(null);
  const itemRefs = useRef<Array<HTMLDivElement | null>>([]);
  const [focusedItemIndex, setFocusedItemIndex] = useState<number | null>(null);
  // Drawer for the status sidebar on a narrow screen; from lg up the
  // sidebar is a permanent column and this stays unused.
  const [panelOpen, setPanelOpen] = useState(false);
  const [sidebarTab, setSidebarTab] = useState<"overview" | "permissions" | "config" | "plugins" | "systemPrompt">("overview");
  const [showToolCalls, setShowToolCalls] = useState(true);
  const [showToolResults, setShowToolResults] = useState(true);
  const [deriving, setDeriving] = useState(false);
  const [compressing, setCompressing] = useState(false);
  const [compressNote, setCompressNote] = useState<
    { scope: string; ok: boolean; text: string } | null
  >(null);
  // Manual compression: keep the summaries already in the history and
  // compress only what follows the last one (the default), instead of
  // folding the whole history into one summary.
  const [keepSummaries, setKeepSummaries] = useState(true);
  // Multi-select: pick transcript entries (checkbox; Shift extends a range)
  // to delete together or to compress as one span. Keys are item keys, so
  // a streamed-in event doesn't shift the selection. Scoped to the session.
  const [selecting, setSelecting] = useState(false);
  const [selection, setSelection] = useState<{ scope: string; keys: string[]; anchor: string | null }>(
    { scope: "", keys: [], anchor: null },
  );
  const [selectBusy, setSelectBusy] = useState(false);
  const [selectNote, setSelectNote] = useState<{ scope: string; ok: boolean; text: string } | null>(null);
  // Follow-the-tail while the agent streams; persisted so the choice survives reloads.
  const [autoScroll, setAutoScroll] = useState(
    () => localStorage.getItem("liveConsole.autoScroll") !== "false",
  );
  const handleAutoScrollChange = (on: boolean) => {
    setAutoScroll(on);
    localStorage.setItem("liveConsole.autoScroll", String(on));
  };

  const entry = sessionId ? sessions[sessionId] : undefined;

  // Child sessions (sub-agents) are just sessions whose parent is this one.
  // They land in the store via hydrateSessions, so we filter the live map.
  const children = Object.values(sessions)
    .map((e) => e.session)
    .filter((s) => s.parent_session_id === sessionId);

  const eventCount = entry?.events.length ?? 0;

  // Reactive refresh: tasks only change via task_* tool calls, which surface as
  // stream events — so refetch tasks (and re-hydrate to catch newly spawned
  // sub-agents) whenever the event count moves.
  useEffect(() => {
    if (!sessionId) return;
    fetchTasks(sessionId).catch(() => {});
    hydrateSessions().catch(() => {});
  }, [sessionId, eventCount, fetchTasks, hydrateSessions]);

  // Backup poll: covers changes that emit no event on this socket — e.g. a
  // sub-agent spawned from another tab, or its status flipping as it works.
  useEffect(() => {
    if (!sessionId) return;
    const timer = setInterval(() => {
      fetchTasks(sessionId).catch(() => {});
      hydrateSessions().catch(() => {});
    }, 5000);
    return () => clearInterval(timer);
  }, [sessionId, fetchTasks, hydrateSessions]);

  // Backfill history + attach a live socket when viewing a session we didn't
  // launch in this tab (e.g. subagent-spawned). No-op if already live.
  useEffect(() => {
    if (sessionId) openSession(sessionId);
  }, [sessionId, openSession]);

  // ?m= may name a row the transcript doesn't list directly: compressed
  // under a summary, or inside a joined fork-dispatch result. Ask where it
  // is; the summaries to open go into the focus context, and the row that
  // renders the target scrolls to it (as on the share page).
  const [located, setLocated] = useState<
    { key: string; expand: string[]; missing: boolean } | null
  >(null);
  const jumpLocateKey = sessionId && jumpTarget ? `${sessionId}/${jumpTarget}` : null;
  useEffect(() => {
    if (!sessionId || !jumpTarget || !jumpLocateKey) return;
    let cancelled = false;
    api.sessions
      .locate(sessionId, jumpTarget)
      .then((loc) => {
        if (cancelled) return;
        if (loc.deleted && sessionId) void setShowDeleted(sessionId, true);
        setLocated({ key: jumpLocateKey, expand: loc.expand, missing: false });
      })
      .catch(() => {
        if (!cancelled) setLocated({ key: jumpLocateKey, expand: [], missing: true });
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId, jumpTarget, jumpLocateKey, setShowDeleted]);
  const location = located?.key === jumpLocateKey ? located : null;
  const focus = useMemo<MessageFocus>(
    () => ({
      targetId: location && !location.missing ? jumpTarget : null,
      expand: new Set(location?.expand ?? []),
      claimScroll: () => {
        if (!jumpLocateKey || jumpedFor.current === jumpLocateKey) return false;
        jumpedFor.current = jumpLocateKey;
        return true;
      },
    }),
    [location, jumpTarget, jumpLocateKey],
  );

  useEffect(() => {
    // Opened at a message (?m=): stay there instead of following the tail.
    if (!autoScroll || jumpTarget) return;
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [entry?.events.length, entry?.session.status, autoScroll, jumpTarget]);

  useEffect(() => {
    itemRefs.current = itemRefs.current.slice(0, entry?.events.length ?? 0);
  }, [entry?.events.length]);

  // End jumps to the newest message from anywhere on the page. Text fields
  // keep End (end of line), and modified combos (Shift+End selects) pass through.
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== "End" || e.shiftKey || e.ctrlKey || e.altKey || e.metaKey) return;
      const target = e.target as HTMLElement | null;
      if (target?.closest("input, textarea, select, [contenteditable='true']")) return;
      e.preventDefault();
      setFocusedItemIndex(null);
      bottomRef.current?.scrollIntoView({ behavior: "smooth" });
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  // Image input: only offered when the session's agent accepts images
  // (config.vision); the backend enforces the same rule.
  // Draft images and the hint are scoped to the session they were added in.
  const attachments = useImageAttachments(sessionId);
  const [agent, setAgent] = useState<AgentTemplate | null>(null);
  const [attachHint, setAttachHint] = useState<{ scope: string; text: string } | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const agentId = entry?.session.agent_id;
  useEffect(() => {
    if (!agentId) return;
    let cancelled = false;
    api.agents
      .get(agentId)
      .then((a) => !cancelled && setAgent(a))
      .catch(() => !cancelled && setAgent(null));
    return () => {
      cancelled = true;
    };
  }, [agentId]);
  // A previous session's agent must not decide the current composer.
  const canAttachImages = agent?.id === agentId && agentAcceptsImages(agent);
  const hintText = attachHint && attachHint.scope === sessionId ? attachHint.text : null;
  const note = compressNote && compressNote.scope === sessionId ? compressNote : null;

  const loadCompressed = useCallback(
    async (summaryId: string) =>
      sessionId
        ? (await api.sessions.compressedMessages(sessionId, summaryId)).map(messageToEvent)
        : [],
    [sessionId],
  );

  // Context tokens for the Overview tab. Must be called before the "session
  // not found" early return (rules of hooks), so it reads from `entry` with
  // optional chaining. Refetched on session change, when the Overview tab is
  // (re)shown, and whenever the transcript or the busy state moves — which
  // covers a compression finishing, since it flips the session through
  // COMPRESSING and back.
  const contextTokens = useContextTokens(
    sessionId,
    sidebarTab === "overview",
    `${entry?.events.length ?? 0}:${entry?.session.status ?? ""}`,
  );

  // The tab shows which session this is, so several consoles in one window can
  // be told apart. Untitled, the short id is what the sidebar and the dashboard
  // show too, which is more use than a generic label; before the record lands
  // there is nothing to show yet.
  const tabTitle = entry
    ? entry.session.title?.trim() || entry.session.id.slice(0, 8)
    : null;
  useDocumentTitle(tabTitle);

  if (!entry) {
    return (
      <div className="flex flex-col items-center justify-center h-64 gap-3 text-gray-400">
        <p>Session not found.</p>
        <button
          onClick={() => navigate("/")}
          className="text-indigo-400 hover:text-indigo-300 text-sm underline"
        >
          Back to registry
        </button>
      </div>
    );
  }

  const { session, events } = entry;
  // Same rule as the dashboard's Active column: a live WebSocket to the stream.
  const socket = entry.socket;
  const socketLive =
    socket != null &&
    (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING);
  const branchSourceId = session.branched_from_session_id ?? "";
  const branchSourceTitle =
    sessions[branchSourceId]?.session.title?.trim() || `${branchSourceId.slice(0, 8)}…`;
  // Busy: a turn runs or the summarizer does (COMPRESSING). A running turn no
  // longer blocks the composer — a message sent while it runs is handed to it
  // for its next step when possible, else queued as the next turn — but it
  // still blocks the history tools (delete, rewrite, compress).
  const compressingNow = session.status === "COMPRESSING";
  const generating = session.status === "RUNNING" || compressingNow;
  // The composer is closed only for what cannot take a message at all.
  const composerBlocked = compressingNow || session.status === "DISPATCHING";
  // A turn is running right now, so Stop has something to stop. Kept apart
  // from `generating`: a queued turn keeps the session busy-looking without a
  // turn of its own to cancel.
  const turnRunning = session.status === "RUNNING";
  // Dispatch mode: messages (POST /messages) run in new branches whose
  // results are joined back; the session runs no turns of its own, so typing
  // here and rewrite are off (compression stays on: it summarizes the joined
  // results). Outside it, results still to
  // come from a dispatch also hold new messages back (the backend 409s).
  const dispatchMode = !!session.dispatch_mode;
  const pendingJoins = session.pending_joins ?? 0;
  const dispatching = dispatchMode || pendingJoins > 0;
  // What the composer may do right now. Everything it cannot do is one of
  // these; a running turn is not among them.
  const composerDisabled = composerBlocked || dispatching;
  // Messages sent from here that have not become rows yet, and the backend's
  // last word on one of them.
  const pendingSends = entry.pendingSends;
  const sendNotice = entry.sendNotice;
  const consoleItems = buildConsoleItems(events);
  // In a branch: where its own messages start (after the borrowed ones);
  // -1 when it has none borrowed. Equal to the length when it has none yet.
  const lastBorrowed = consoleItems.reduce(
    (last, item, i) => (itemBorrowedFrom(item) ? i : last), -1);
  const ownHistoryStart = lastBorrowed >= 0 ? lastBorrowed + 1 : -1;
  const borrowsHistory = lastBorrowed >= 0;

  // Multi-select. An entry is selectable when it is a stored row of this
  // session that is still live (not borrowed, not a deleted one shown on
  // request).
  const selectable = consoleItems.map(
    (item) => !itemBorrowedFrom(item) && !itemDeleted(item) && itemRowIds(item).length > 0,
  );
  const selectedKeys = new Set(selection.scope === sessionId ? selection.keys : []);
  const selectedIndexes = consoleItems
    .map((item, i) => (selectable[i] && selectedKeys.has(selectKey(item, i)) ? i : -1))
    .filter((i) => i >= 0);
  // Compressing needs one contiguous run (no unselected entry in between);
  // the backend then checks it is whole completed turns.
  const selectionIsContiguous =
    selectedIndexes.length > 0 &&
    selectable.every(
      (ok, i) =>
        !ok || i < selectedIndexes[0] || i > selectedIndexes[selectedIndexes.length - 1]
        || selectedKeys.has(selectKey(consoleItems[i], i)),
    );
  const busyForSelection = generating || session.status === "WAITING_CONFIRM";
  const selectMessage = selectNote && selectNote.scope === sessionId ? selectNote : null;
  const toggleSelect = (index: number, extend: boolean) => {
    if (!sessionId) return;
    const key = selectKey(consoleItems[index], index);
    const keys = new Set(selectedKeys);
    const anchorIndex =
      selection.scope === sessionId && selection.anchor
        ? consoleItems.findIndex((item, i) => selectKey(item, i) === selection.anchor)
        : -1;
    if (extend && anchorIndex >= 0) {
      const [lo, hi] = anchorIndex < index ? [anchorIndex, index] : [index, anchorIndex];
      for (let i = lo; i <= hi; i++) if (selectable[i]) keys.add(selectKey(consoleItems[i], i));
    } else if (keys.has(key)) {
      keys.delete(key);
    } else {
      keys.add(key);
    }
    setSelection({ scope: sessionId, keys: [...keys], anchor: key });
    setSelectNote(null);
  };
  const clearSelection = () => setSelection({ scope: sessionId ?? "", keys: [], anchor: null });
  const exitSelecting = () => {
    setSelecting(false);
    clearSelection();
    setSelectNote(null);
  };

  const jumpKey = jumpLocateKey;
  // Rows the transcript can't show (a rewrite discarded them, a framework
  // mark, an unknown id): say so instead of jumping silently nowhere.
  const jumpMissing = !!location?.missing;

  const scrollToConsoleItem = (index: number) => {
    const nextIndex = Math.max(0, Math.min(index, consoleItems.length - 1));
    const node = itemRefs.current[nextIndex];
    if (!node) return;
    setFocusedItemIndex(nextIndex);
    node.scrollIntoView({ behavior: "smooth", block: "start" });
  };

  const handleConsoleKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    if (e.key === "Escape" && selecting) {
      exitSelecting();
      return;
    }
    if (e.key !== "ArrowUp" && e.key !== "ArrowDown") return;
    if (consoleItems.length === 0) return;

    e.preventDefault();
    const currentIndex = focusedItemIndex ?? consoleItems.length - 1;
    scrollToConsoleItem(e.key === "ArrowUp" ? currentIndex - 1 : currentIndex + 1);
  };

  const handleShowToolCallsChange = (show: boolean) => {
    setShowToolCalls(show);
    if (!show) setShowToolResults(false);
  };

  const readyImages = canAttachImages ? attachments.readyImages() : [];

  const handleSend = () => {
    const msg = input.trim();
    if ((!msg && readyImages.length === 0) || !sessionId || composerDisabled || attachments.uploading) return;
    // Only clear the composer once the message really went out: with a dead
    // socket nothing was sent, and the text is all the user has left.
    if (!sendMessage(sessionId, msg, readyImages)) {
      setAttachHint({ scope: sessionId, text: "还没连上后端，消息没有发出去——刷新页面重连，或先在设置里检查后端地址。" });
      return;
    }
    setInput("");
    attachments.clear();
    setAttachHint(null);
  };

  const handleFiles = (files: File[]): boolean => {
    const images = files.filter((f) => f.type.startsWith("image/"));
    if (images.length === 0 || !sessionId) return false;
    if (!canAttachImages) {
      setAttachHint({
        scope: sessionId,
        text: "This agent doesn't accept images — enable “Accept image input (vision)” in the agent settings.",
      });
      return true;
    }
    setAttachHint(null);
    attachments.addFiles(images);
    return true;
  };

  const handlePaste = (e: React.ClipboardEvent) => {
    // Only swallow the paste when it carries images; plain text pastes as usual.
    if (handleFiles(Array.from(e.clipboardData.files))) e.preventDefault();
  };

  const handleDragOver = (e: React.DragEvent) => {
    if (Array.from(e.dataTransfer.types).includes("Files")) e.preventDefault();
  };

  const handleDrop = (e: React.DragEvent) => {
    if (e.dataTransfer.files.length === 0) return;
    e.preventDefault();
    handleFiles(Array.from(e.dataTransfer.files));
  };

  const handleRetrySend = async () => {
    const msg = editingContent.trim();
    const editingHasImages = !!events.find(
      (e) => e.type === "user" && e.message_id === editingMessageId,
    )?.images?.length;
    if ((!msg && !editingHasImages) || !sessionId || !editingMessageId || generating) return;
    await retryMessage(sessionId, editingMessageId, msg);
    setEditingMessageId(null);
    setEditingContent("");
  };

  // Allowed while RUNNING: the branch copies only already-persisted history
  // before messageId and leaves the running source session untouched.
  const handleDiverge = async (messageId: string) => {
    if (!sessionId || deriving) return;
    setDeriving(true);
    try {
      const newSessionId = await divergeFromMessage(sessionId, messageId);
      navigate(`/console/${newSessionId}`);
    } finally {
      setDeriving(false);
    }
  };

  const handleDelete = async (messageId: string) => {
    if (!sessionId || generating || session.status === "WAITING_CONFIRM") return;
    if (!window.confirm("删除这条消息？模型之后将看不到它。")) return;
    try {
      await deleteMessage(sessionId, messageId);
    } catch (e) {
      window.alert(`删除失败：${e instanceof Error ? e.message : String(e)}`);
    }
  };

  // Errors propagate to the editor, which shows them and stays open.
  const handleEditText = async (messageId: string, text: string) => {
    if (!sessionId || generating || session.status === "WAITING_CONFIRM") {
      throw new Error("会话运行中，请等这一轮结束后再改");
    }
    await editMessage(sessionId, messageId, text);
  };

  const handleDeleteSelected = async () => {
    if (!sessionId || busyForSelection || selectBusy || selectedIndexes.length === 0) return;
    // The first row of each entry: a tool call's is its model output, which
    // takes the result along.
    const ids = [...new Set(selectedIndexes.map((i) => itemRowIds(consoleItems[i])[0]))];
    const count = selectedIndexes.length;
    if (!window.confirm(`删除选中的 ${count} 条消息？模型之后将看不到它们（模型输出会连同它的工具调用和结果一起删除）。`)) return;
    setSelectBusy(true);
    try {
      await deleteMessages(sessionId, ids);
      clearSelection();
      setSelectNote({ scope: sessionId, ok: true, text: `已删除 ${count} 条` });
    } catch (e) {
      setSelectNote({ scope: sessionId, ok: false, text: `删除失败：${e instanceof Error ? e.message : String(e)}` });
    } finally {
      setSelectBusy(false);
    }
  };

  const handleCompressSelected = async () => {
    if (!sessionId || busyForSelection || selectBusy || compressing || selectedIndexes.length === 0) return;
    if (!selectionIsContiguous) {
      setSelectNote({ scope: sessionId, ok: false, text: "压缩需要选中连续的一段消息，中间不能有没选的" });
      return;
    }
    const first = itemRowIds(consoleItems[selectedIndexes[0]])[0];
    const lastIds = itemRowIds(consoleItems[selectedIndexes[selectedIndexes.length - 1]]);
    const last = lastIds[lastIds.length - 1];
    const ask =
      `把选中的 ${selectedIndexes.length} 条消息压缩成一条摘要？\n` +
      "只能压缩完整的轮次：从某轮的用户输入开始，到某轮的最后一条回复结束。";
    if (!window.confirm(ask)) return;
    setSelectBusy(true);
    setCompressing(true);
    try {
      const r = await compressSession(sessionId, {
        from_message_id: first,
        through_message_id: last,
      });
      const est = r.token_count_is_estimate ? "≈" : "";
      if (r.status === "compressed") clearSelection();
      setSelectNote({
        scope: sessionId,
        ok: r.status === "compressed",
        text:
          r.status === "compressed"
            ? `已压缩选中的消息：上下文 ${est}${r.num_tokens_before ?? "?"} → ${est}${r.num_tokens_after ?? "?"} tokens`
            : r.status === "skipped"
              ? `没有压缩：${compressSkipText(r.reason)}`
              : `压缩失败：${r.reason ?? ""}`,
      });
    } catch (e) {
      setSelectNote({ scope: sessionId, ok: false, text: `压缩失败：${(e as Error).message}` });
    } finally {
      setSelectBusy(false);
      setCompressing(false);
    }
  };

  const handleCompress = async () => {
    if (!sessionId || generating || compressing) return;
    setCompressing(true);
    setCompressNote(null);
    try {
      const r = await compressSession(
        sessionId,
        keepSummaries ? { after_last_summary: true } : undefined,
      );
      const est = r.token_count_is_estimate ? "≈" : "";
      setCompressNote({
        scope: sessionId,
        ok: r.status === "compressed",
        text:
          r.status === "compressed"
            ? `${r.kind === "range" ? "已压缩区间" : "已压缩"}：上下文 ${est}${r.num_tokens_before ?? "?"} → ${est}${r.num_tokens_after ?? "?"} tokens`
            : r.status === "skipped"
              ? `无需压缩：${compressSkipText(r.reason)}`
              : `压缩失败：${r.reason ?? ""}`,
      });
    } catch (e) {
      setCompressNote({ scope: sessionId, ok: false, text: `压缩失败：${(e as Error).message}` });
    } finally {
      setCompressing(false);
    }
  };

  // True where Enter must insert a newline instead of sending: a coarse
  // pointer (touch) or a narrow screen. Read once per render from the
  // media queries, so a desktop keeps Enter-to-send.
  const enterInsertsNewline =
    typeof window !== "undefined" &&
    (window.matchMedia("(pointer: coarse)").matches ||
      window.matchMedia("(max-width: 767px)").matches);

  const handleKeyDown = (e: React.KeyboardEvent) => {
    // A phone's on-screen keyboard sends Enter as a plain keypress and
    // there is no Shift to ask for a newline — so there Enter only breaks
    // the line, and the message goes out with the Send button. With a real
    // keyboard (and a wide enough screen) Enter still sends.
    if (e.key !== "Enter" || e.shiftKey || enterInsertsNewline) return;
    e.preventDefault();
    handleSend();
  };

  return (
    <CompressedLoaderContext.Provider value={loadCompressed}>
    <MessageFocusContext.Provider value={focus}>
    <div className="relative flex flex-col h-full p-2 pb-[max(0.5rem,env(safe-area-inset-bottom))] md:p-4 gap-2 md:gap-3">
      {/* Header. Below md it collapses to one row — ☰, title, status — and
          everything else stays mounted but hidden, so the state behind the
          hidden controls (showToolCalls, autoScroll, the dispatch mode…) and
          the whole layout from md up are untouched. */}
      <div className="flex flex-wrap items-start justify-between gap-x-3 gap-y-2 max-md:flex-nowrap max-md:items-center max-md:gap-2">
        {/* Phone only: the nav bar that carries the same button on the other
            pages is hidden on a phone console (see App.tsx). */}
        <button
          type="button"
          data-testid="console-sessions-btn"
          aria-label="打开会话列表"
          onClick={openSessions}
          className="shrink-0 rounded border border-gray-700 bg-gray-800 px-2 py-1 text-xs font-medium leading-none text-gray-300 hover:bg-gray-700 md:hidden"
        >
          ☰
        </button>
        <div className="min-w-0 max-md:flex-1">
          {/* m-0: index.css gives every h1 a 32px vertical margin. */}
          <h1 className="m-0 flex min-w-0 items-center gap-2 text-base font-semibold text-white md:text-lg">
            <span
              className={`inline-block h-2 w-2 shrink-0 rounded-full ${
                socketLive ? "bg-green-400" : "bg-gray-600"
              }`}
              title={socketLive ? "Active：已连接后端事件流" : "已断开：收不到新消息了，刷新页面重连"}
            />
            <span className="min-w-0 truncate">{session.title ?? "Live Console"}</span>
          </h1>
          <p className="truncate text-xs text-gray-500 font-mono select-all max-md:hidden" title="会话 id">
            {session.id}
          </p>
          {session.branched_from_session_id && (
            <button
              type="button"
              onClick={() => {
                const src = session.branched_from_session_id!;
                const m = session.branched_from_message_id;
                navigate(`/console/${src}${m ? `?m=${encodeURIComponent(m)}` : ""}`);
              }}
              className="mt-0.5 flex items-center gap-1 text-xs text-sky-400/80 hover:text-sky-300 max-md:hidden"
              title="打开原会话并定位到分叉的那条消息"
            >
              <BranchIcon className="h-3 w-3" />
              分支自 {branchSourceTitle}
            </button>
          )}
          {jumpKey && jumpMissing && (
            <p className="mt-0.5 text-xs text-amber-400/80 max-md:hidden">
              要定位的消息不在这个会话的记录里（可能已被重写丢弃，或者不存在）
            </p>
          )}
        </div>
        <div className="text-left max-md:hidden">
          <WorkingDirEditor session={session} />
          <ModelEditor session={session} />
        </div>
        {/* shrink-0 on a phone: the status pill stays whole while the title
            beside it truncates. */}
        <div className="flex min-w-0 flex-col items-start gap-1 sm:items-end max-md:shrink-0">
        <div className="flex flex-wrap items-center gap-2">
          {/* Drawer toggle: below lg the status sidebar is hidden. A phone
              console has no room for it; from md up nothing changes. */}
          <button
            type="button"
            data-testid="panel-toggle"
            onClick={() => setPanelOpen(true)}
            className="rounded border border-gray-700 bg-gray-800 px-2 py-1 text-xs font-medium text-gray-300 hover:bg-gray-700 lg:hidden max-md:hidden"
          >
            面板
          </button>
          {/* The wrapper is display:contents from md up, so the button is
              still a direct flex item there and the row lays out as before. */}
          <span className="contents max-md:hidden">
            <ShareButton sessionId={session.id} />
          </span>
          {generating ? (
            <span className="flex items-center gap-1.5 px-2 py-0.5 rounded-full text-xs font-medium bg-indigo-900/60 text-indigo-200 max-md:hidden">
              <span className="inline-block w-1.5 h-1.5 rounded-full bg-indigo-300 animate-pulse" />
              {compressingNow ? "compressing…" : "generating…"}
            </span>
          ) : (
            <span className="px-2 py-0.5 rounded-full text-xs font-medium bg-gray-800 text-gray-400 max-md:hidden">
              idle
            </span>
          )}
          <span
            className={`px-2 py-0.5 rounded-full text-xs font-medium ${
              session.status === "RUNNING"
                ? "bg-green-900 text-green-300"
                : session.status === "ERROR"
                  ? "bg-red-900 text-red-300"
                  : session.status === "WAITING_CONFIRM"
                    ? "bg-orange-900 text-orange-300"
                    : session.status === "COMPRESSING"
                      ? "bg-purple-900 text-purple-300"
                    : session.status === "WAITING_USER"
                      ? "bg-blue-900 text-blue-300"
                      : session.status === "DISPATCHING"
                        ? "bg-sky-900 text-sky-300"
                        : "bg-gray-700 text-gray-400"
            }`}
            title={
              statusTitle(session) ??
              (pendingJoins > 0 ? `${pendingJoins} 个并行分支的结果还没拼回` : undefined)
            }
          >
            {statusLabel(session)}
            {session.status !== "DISPATCHING" && pendingJoins > 0 && ` · ${pendingJoins}`}
          </span>
          <span className="contents max-md:hidden">
            <FailedJoinsBadge session={session} />
          </span>
          <button
            type="button"
            onClick={() => {
              setModeError(null);
              void setDispatchMode(session.id, !dispatchMode).catch((e: unknown) =>
                setModeError({
                  scope: session.id,
                  text: e instanceof Error ? e.message : String(e),
                }),
              );
            }}
            disabled={!dispatchMode && generating}
            className={`px-2 py-0.5 rounded-full text-xs font-medium border transition-colors disabled:opacity-40 max-md:hidden ${
              dispatchMode
                ? "border-sky-600 bg-sky-900/60 text-sky-200 hover:bg-sky-800"
                : "border-gray-700 text-gray-400 hover:border-sky-700 hover:text-sky-300"
            }`}
            title={
              dispatchMode
                ? "派发模式开启中：发到这个会话的每条消息（POST /messages）都在新分支里处理，结果摘要拼回这里。点击关闭"
                : "开启派发模式：之后每条消息都开一个新分支处理，结果摘要拼回这里（会话空闲时才能开启）"
            }
          >
            派发模式{dispatchMode ? "：开" : "：关"}
          </button>
        </div>
        {modeError?.scope === session.id && (
          <p className="text-xs text-red-400 break-all max-md:hidden">{modeError.text}</p>
        )}
        {/* Two columns of toggles: tool display on the left; deleted
            messages with auto-scroll below it on the right. */}
        <div className="flex items-start gap-4 max-md:hidden">
          <div className="flex flex-col items-start gap-1">
            <label className="flex items-center gap-1.5 text-xs text-gray-400 cursor-pointer select-none">
              <input
                type="checkbox"
                checked={showToolCalls}
                onChange={(e) => handleShowToolCallsChange(e.target.checked)}
              />
              显示工具调用
            </label>
            <label
              className={`flex items-center gap-1.5 text-xs text-gray-400 select-none ${
                showToolCalls ? "cursor-pointer" : "cursor-not-allowed opacity-50"
              }`}
            >
              <input
                type="checkbox"
                checked={showToolResults}
                disabled={!showToolCalls}
                onChange={(e) => setShowToolResults(e.target.checked)}
              />
              显示工具结果
            </label>
          </div>
          <div className="flex flex-col items-start gap-1">
            <label
              className="flex items-center gap-1.5 text-xs text-gray-400 cursor-pointer select-none"
              title="显示被你删除的消息（不含被压缩掉的消息，那些在摘要里展开）"
            >
              <input
                type="checkbox"
                checked={!!entry.showDeleted}
                onChange={(e) => sessionId && void setShowDeleted(sessionId, e.target.checked)}
              />
              显示已删除消息
            </label>
            <label
              className="flex items-center gap-1.5 text-xs text-gray-400 cursor-pointer select-none"
              title="有新消息时滚动到最下方（从某条消息的链接打开时不跟随）"
            >
              <input
                type="checkbox"
                checked={autoScroll}
                onChange={(e) => handleAutoScrollChange(e.target.checked)}
              />
              自动滚动到底部
            </label>
          </div>
        </div>
        </div>
      </div>

      {/* Body: event log + status sidebar */}
      <div className="flex-1 flex gap-3 min-h-0">
        {/* Event log */}
        <div
          tabIndex={0}
          onKeyDown={handleConsoleKeyDown}
          className="flex-1 bg-gray-900 rounded-xl border border-gray-700 p-4 overflow-y-auto flex flex-col gap-1 min-h-0 focus:outline-none focus:ring-1 focus:ring-indigo-500"
          aria-label="Event log. Use arrow up and arrow down to jump between messages."
        >
          {/* Pinned to the top while scrolling: the multi-select toggle on the
              left, the keyboard hint on the right. The row itself lets clicks
              through to the messages under it; only its two pills take them.
              A phone has neither the space nor the keyboard for it. */}
          {consoleItems.length > 0 && (
            <div className="pointer-events-none sticky top-0 z-10 flex items-start justify-between gap-2 max-md:hidden">
              <button
                type="button"
                onClick={() => (selecting ? exitSelecting() : setSelecting(true))}
                aria-pressed={selecting}
                className={`pointer-events-auto rounded px-2 py-1 text-[11px] backdrop-blur transition-colors ${
                  selecting
                    ? "bg-indigo-600 text-white hover:bg-indigo-500"
                    : "bg-gray-950/80 text-gray-500 hover:text-gray-300"
                }`}
                title={
                  selecting
                    ? "退出多选（Esc）"
                    : "多选消息：一起删除，或把连续的一段压缩成一条摘要（按住 Shift 点击可选中一个区间）"
                }
              >
                多选
              </button>
              {consoleItems.length > 1 && (
                <div className="pointer-events-auto rounded bg-gray-950/80 px-2 py-1 text-[11px] text-gray-500 backdrop-blur">
                  聚焦日志后，按 ↑ / ↓ 跳到上一条 / 下一条；按 End 跳到最下面
                </div>
              )}
            </div>
          )}
          {consoleItems.length === 0 && (
            <p className="text-gray-600 text-sm font-mono">Waiting for output…</p>
          )}
          {consoleItems.map((item, i) => (
            <Fragment key={isToolCallView(item) ? item.callId : itemMessageId(item) ?? i}>
            {i === ownHistoryStart && (
              <div
                className="my-1 flex items-center gap-2 text-[11px] text-sky-400/70"
                title="以上的消息借用自原会话（不复制），在这个分支里只读：不能删除、重写或压缩"
              >
                <span className="flex-1 border-t border-dashed border-sky-900" />
                <span className="shrink-0">以上借用自「{branchSourceTitle}」，只读 · 以下是这个分支自己的消息</span>
                <span className="flex-1 border-t border-dashed border-sky-900" />
              </div>
            )}
            <div
              ref={(node) => {
                itemRefs.current[i] = node;
              }}
              className={
                focusedItemIndex === i
                  ? "rounded-md bg-indigo-950/20 ring-1 ring-indigo-700/60"
                  : ""
              }
              onClick={() => setFocusedItemIndex(i)}
            >
              <div className="flex items-start gap-2">
              {selecting && (
                <span className="w-4 shrink-0 pt-1">
                  {selectable[i] && (
                    <input
                      type="checkbox"
                      checked={selectedKeys.has(selectKey(item, i))}
                      onClick={(e) => {
                        e.stopPropagation();
                        toggleSelect(i, e.shiftKey);
                      }}
                      onChange={() => {}}
                      className="cursor-pointer"
                      aria-label="选择这条消息"
                    />
                  )}
                </span>
              )}
              <div className="flex-1 min-w-0">
              <ConsoleItemLine
                item={item}
                editingMessageId={editingMessageId}
                editingContent={editingContent}
                generating={generating}
                deriving={deriving}
                showToolCalls={showToolCalls}
                showToolResults={showToolResults}
                onStartEdit={(event) => {
                  if (generating || event.type !== "user" || !event.message_id) return;
                  setEditingMessageId(event.message_id);
                  setEditingContent(String(event.data ?? ""));
                }}
                onEditChange={setEditingContent}
                onCancelEdit={() => {
                  setEditingMessageId(null);
                  setEditingContent("");
                }}
                onSubmitEdit={handleRetrySend}
                onDiverge={handleDiverge}
                onDelete={handleDelete}
                onEditText={handleEditText}
              />
              </div>
              </div>
            </div>
            </Fragment>
          ))}
          {borrowsHistory && ownHistoryStart === consoleItems.length && (
            <div className="my-1 flex items-center gap-2 text-[11px] text-sky-400/70">
              <span className="flex-1 border-t border-dashed border-sky-900" />
              <span className="shrink-0">以上借用自「{branchSourceTitle}」，只读 · 这个分支还没有自己的消息</span>
              <span className="flex-1 border-t border-dashed border-sky-900" />
            </div>
          )}
          {generating && (
            <div className="flex items-center gap-2 font-mono text-sm text-indigo-300">
              <span className="inline-block w-3.5 h-3.5 rounded-full border-2 border-indigo-400/40 border-t-indigo-300 animate-spin" />
              <span className="text-gray-500">generating…</span>
            </div>
          )}
          {/* Messages sent from here that are not rows yet. Kept out of the
              transcript on purpose: a history reload would drop or duplicate
              them there. Each disappears when its own USER frame arrives. */}
          {pendingSends.length > 0 && (
            <div className="flex flex-col gap-1" data-testid="pending-sends">
              {pendingSends.map((p) => (
                <div
                  key={p.clientId}
                  data-testid="pending-send"
                  data-status={p.status}
                  className="flex min-w-0 items-center gap-2 rounded-lg border border-dashed border-indigo-800/70 bg-indigo-950/20 px-2 py-1"
                >
                  <span className="shrink-0 font-mono text-sm text-indigo-300">❯</span>
                  <span className="min-w-0 flex-1 truncate font-mono text-sm text-indigo-200">
                    {p.content || "（图片）"}
                  </span>
                  {!!p.images?.length && (
                    <span className="shrink-0 text-[11px] text-indigo-300/80">
                      图片 ×{p.images.length}
                    </span>
                  )}
                  <span className="shrink-0 rounded bg-gray-900/80 px-1.5 py-0.5 text-[11px] text-gray-400">
                    {p.status === "injected"
                      ? "等待插入下一步"
                      : p.status === "queued"
                        ? "排在下一轮"
                        : "发送中…"}
                  </span>
                </div>
              ))}
            </div>
          )}
          <div ref={bottomRef} />
          {selecting && (
            <div className="sticky bottom-0 z-20 mt-2 flex flex-wrap items-center gap-2 rounded-lg border border-indigo-800 bg-gray-950/95 px-3 py-2 text-xs text-gray-300 shadow-xl backdrop-blur">
              <span>
                已选 {selectedIndexes.length} 条
                {selectedIndexes.length === 0 && "（勾选消息，按住 Shift 点击可选中一个区间）"}
              </span>
              <span className="flex-1" />
              <button
                type="button"
                onClick={() => void handleDeleteSelected()}
                disabled={selectedIndexes.length === 0 || busyForSelection || selectBusy}
                className="rounded bg-red-800 px-2.5 py-1 font-medium text-white hover:bg-red-700 disabled:opacity-40"
                title="删除选中的消息（可以不连续）"
              >
                删除
              </button>
              <button
                type="button"
                onClick={() => void handleCompressSelected()}
                disabled={
                  selectedIndexes.length === 0 || !selectionIsContiguous || busyForSelection || selectBusy
                }
                className="rounded bg-emerald-800 px-2.5 py-1 font-medium text-white hover:bg-emerald-700 disabled:opacity-40"
                title={
                  selectedIndexes.length > 0 && !selectionIsContiguous
                    ? "压缩需要选中连续的一段消息"
                    : "把选中的这一段压缩成一条摘要（只能是完整的轮次）"
                }
              >
                {selectBusy && compressing ? "压缩中…" : "压缩选中段"}
              </button>
              <button
                type="button"
                onClick={clearSelection}
                disabled={selectedIndexes.length === 0 || selectBusy}
                className="rounded bg-gray-800 px-2.5 py-1 hover:bg-gray-700 disabled:opacity-40"
              >
                清空
              </button>
              <button
                type="button"
                onClick={exitSelecting}
                disabled={selectBusy}
                className="rounded bg-gray-800 px-2.5 py-1 hover:bg-gray-700 disabled:opacity-40"
              >
                退出多选
              </button>
              {selectMessage && (
                <p className={`basis-full break-words ${selectMessage.ok ? "text-emerald-400" : "text-red-400"}`}>
                  {selectMessage.text}
                </p>
              )}
            </div>
          )}
        </div>

        {/* Backdrop for the drawer; a wide screen never shows it. */}
        {panelOpen && (
          <div
            data-testid="panel-backdrop"
            onClick={() => setPanelOpen(false)}
            className="fixed inset-0 z-40 bg-black/50 lg:hidden"
          />
        )}

        {/* Status sidebar: a permanent column from lg up, a drawer below it.
            The contents (tabs, Overview, Config…) are untouched. */}
        <aside
          data-testid="console-sidebar"
          className={`
            w-80 max-w-[90vw] shrink-0 flex-col min-h-0 bg-gray-900 border-gray-700
            ${panelOpen
              ? "fixed inset-y-0 right-0 z-50 flex border-l shadow-2xl"
              : "hidden lg:flex lg:rounded-xl lg:border"
            }`}
        >
          {/* Drawer-only close button; lg keeps the always-visible column. */}
          <div className="flex shrink-0 items-center justify-between border-b border-gray-800 px-2 py-1.5 lg:hidden">
            <span className="text-[11px] font-semibold uppercase tracking-wide text-gray-400">
              面板
            </span>
            <button
              type="button"
              data-testid="panel-close"
              aria-label="关闭面板"
              onClick={() => setPanelOpen(false)}
              className="rounded px-2 py-1 text-xs text-gray-400 hover:bg-gray-800 hover:text-gray-200"
            >
              ✕
            </button>
          </div>
          {/* The tab row scrolls rather than widening the drawer. */}
          <div className="shrink-0 flex gap-1 overflow-x-auto border-b border-gray-800 p-2">
            {[
              ["overview", "Overview"],
              ["permissions", "Permissions"],
              ["config", "Config"],
              ["plugins", "Plugins"],
              ["systemPrompt", "System Prompt"],
            ].map(([key, label]) => (
              <button
                key={key}
                type="button"
                onClick={() => setSidebarTab(key as typeof sidebarTab)}
                className={`rounded px-2 py-1 text-[11px] font-medium ${
                  sidebarTab === key
                    ? "bg-indigo-600 text-white"
                    : "text-gray-400 hover:bg-gray-800 hover:text-gray-200"
                }`}
              >
                {label}
              </button>
            ))}
          </div>
          <div className="flex-1 min-h-0 p-3 flex flex-col">
            {sidebarTab === "overview" && (
              <div className="flex-1 min-h-0 flex flex-col gap-3">
                <div className="flex-1 min-h-0 flex flex-col">
                  <TaskListPanel tasks={entry.tasks} />
                </div>
                <div className="flex-1 min-h-0 flex flex-col border-t border-gray-800 pt-3">
                  <SubAgentListPanel
                    agents={children}
                    onOpen={(id) => navigate(`/console/${id}`)}
                  />
                </div>
                <div className="shrink-0 border-t border-gray-800 pt-3">
                  {/* Context the model would see on its next call. "≈" marks the
                      default byte-based estimate; "/ N" appears only when a
                      compression threshold is configured. */}
                  <div className="mb-2 flex items-baseline justify-between gap-2 text-[11px]">
                    <span className="text-gray-500">Context tokens</span>
                    <span
                      data-testid="context-tokens"
                      title="模型下一次调用时会看到的 token 数（系统提示词 + 启用的工具定义 + 当前活跃的消息与摘要）"
                      className="font-mono text-gray-300"
                    >
                      {contextTokens
                        ? `${contextTokens.is_estimate ? "≈ " : ""}${contextTokens.context_tokens.toLocaleString()}${
                            contextTokens.compression_token_threshold != null
                              ? ` / ${contextTokens.compression_token_threshold.toLocaleString()}`
                              : ""
                          }`
                        : "—"}
                    </span>
                  </div>
                  {/* Per-merge-rule progress, subordinate to the count above.
                      Hidden when the session configures no rule or the request
                      failed, so there is no stray empty row. */}
                  {contextTokens?.summary_breakdown?.map((item, i) => (
                    <div
                      key={`${breakdownLabel(item)}-${i}`}
                      data-testid="summary-breakdown-row"
                      className="mb-1 flex items-baseline justify-between gap-2 pl-3 text-[10px]"
                    >
                      <span
                        className="min-w-0 truncate text-gray-500"
                        title={breakdownLabel(item)}
                      >
                        {breakdownLabel(item)}
                      </span>
                      <span className="shrink-0 font-mono tabular-nums text-gray-400">
                        ≈ {item.tokens.toLocaleString()} / {item.token_threshold.toLocaleString()}
                      </span>
                    </div>
                  ))}
                  <button
                    type="button"
                    onClick={handleCompress}
                    disabled={generating || compressing || events.length === 0}
                    title="Summarize history through the last completed turn, in place. Original messages stay visible but the model sees only the summary. With “保留已有摘要” on, earlier summaries are kept and only what follows the last one is compressed."
                    className="w-full rounded bg-indigo-600 px-3 py-2 text-xs font-medium text-white hover:bg-indigo-500 disabled:opacity-40"
                  >
                    {compressing ? "Compressing…" : "Compress"}
                  </button>
                  <label className="mt-2 flex items-start gap-1.5 text-[11px] text-gray-400">
                    <input
                      type="checkbox"
                      checked={keepSummaries}
                      onChange={(e) => setKeepSummaries(e.target.checked)}
                      disabled={compressing}
                      className="mt-0.5 accent-indigo-500"
                    />
                    <span>保留已有摘要（只压最后一条摘要之后）</span>
                  </label>
                  {borrowsHistory && !keepSummaries && (
                    <p className="mt-1.5 text-[11px] text-gray-500">
                      这是一个分支：借用的历史不能整段压缩，请勾选上方选项只压缩分支自己的消息。
                    </p>
                  )}
                  {note && (
                    <p className={`mt-1.5 text-[11px] break-words ${note.ok ? "text-emerald-400" : "text-amber-400"}`}>
                      {note.text}
                    </p>
                  )}
                </div>
              </div>
            )}
            {sidebarTab === "permissions" && (
              <ToolPermissionsPanel session={session} />
            )}
            {sidebarTab === "config" && <SessionConfigPanel key={session.id} session={session} />}
            {sidebarTab === "plugins" && <SessionPluginsPanel key={session.id} session={session} />}
            {sidebarTab === "systemPrompt" && (
              // Re-key on working_dir: changing it may rewrite the prompt.
              <SystemPromptPanel key={`${session.id}:${session.working_dir}`} session={session} />
            )}
          </div>
        </aside>
      </div>

      {/* Pending tool confirmations */}
      {entry.pendingConfirms.length > 0 && (
        <div className="pointer-events-none absolute inset-x-2 bottom-24 z-30 flex flex-col items-stretch gap-2 sm:inset-x-4 lg:right-[21.75rem]">
          {entry.pendingConfirms.map((pc) => (
            <ToolConfirmPanel
              key={pc.call_id}
              name={pc.name}
              args={pc.args}
              callId={pc.call_id}
              onApprove={(message) =>
                sessionId && resolveConfirm(sessionId, pc.call_id, true, message)
              }
              onDeny={(message) =>
                sessionId && resolveConfirm(sessionId, pc.call_id, false, message)
              }
            />
          ))}
        </div>
      )}

      {/* Input */}
      <div className="flex flex-col gap-2" onDragOver={handleDragOver} onDrop={handleDrop}>
        <AttachmentTray items={attachments.items} onRemove={attachments.remove} />
        {/* The backend's last word on a message sent from here; it goes away
            when that message's own row arrives. */}
        {sendNotice && (
          <div data-testid="send-notice" className="truncate text-xs text-indigo-300">
            {sendNotice.status === "injected" ? "已插入当前轮的下一步" : "已排入下一轮"}
          </div>
        )}
        {hintText && <div className="truncate text-xs text-amber-400">{hintText}</div>}
        <div className="flex gap-2">
          {canAttachImages && (
            <>
              <input
                ref={fileInputRef}
                type="file"
                accept={ACCEPTED_IMAGE_TYPES}
                multiple
                hidden
                onChange={(e) => {
                  handleFiles(Array.from(e.target.files ?? []));
                  e.target.value = "";
                }}
              />
              <button
                type="button"
                onClick={() => fileInputRef.current?.click()}
                disabled={composerDisabled}
                title="Attach images (you can also paste or drop them)"
                className="px-3 py-2 rounded-lg bg-gray-800 border border-gray-600 hover:border-indigo-500 disabled:opacity-40 text-gray-300 text-sm self-end"
              >
                Image
              </button>
            </>
          )}
          <textarea
            data-testid="console-composer"
            className="flex-1 bg-gray-800 border border-gray-600 rounded-lg px-3 py-2 text-sm text-gray-200 placeholder-gray-500 resize-none focus:outline-none focus:border-indigo-500 disabled:opacity-50"
            rows={2}
            placeholder={composerPlaceholder({
              dispatchMode,
              dispatching,
              pendingJoins,
              compressingNow,
              waitingConfirm: session.status === "WAITING_CONFIRM",
              turnRunning,
              enterInsertsNewline,
              canAttachImages,
            })}
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={handleKeyDown}
            onPaste={handlePaste}
            disabled={composerDisabled}
          />
          {/* Stop never replaces Send: while a turn runs you can still send,
              and Stop only cancels the turn that is running right now. */}
          {turnRunning && (
            <button
              type="button"
              data-testid="console-stop"
              onClick={() => sessionId && cancelGeneration(sessionId)}
              title="停止当前这一轮（已经排队或已插入的消息不受影响）"
              className="min-h-[44px] shrink-0 px-3 py-2.5 md:min-h-0 md:py-2 rounded-lg border border-red-700/70 bg-red-950/40 hover:bg-red-900/50 text-red-200 text-sm font-medium transition-colors self-end"
            >
              Stop
            </button>
          )}
          <button
            type="button"
            data-testid="console-send"
            onClick={handleSend}
            disabled={(!input.trim() && readyImages.length === 0) || attachments.uploading || composerDisabled}
            title={attachments.uploading ? "Waiting for images to finish uploading" : undefined}
            // Taller on a phone so it is a comfortable tap target.
            className="min-h-[44px] px-5 py-2.5 md:min-h-0 md:px-4 md:py-2 rounded-lg bg-indigo-600 hover:bg-indigo-500 disabled:opacity-40 text-white text-sm font-medium transition-colors self-end"
          >
            Send
          </button>
        </div>
      </div>
    </div>
    </MessageFocusContext.Provider>
    </CompressedLoaderContext.Provider>
  );
}

// Stored rows an entry stands for, in order. A tool call: the model output
// row that issued it (deleting that removes the call and its result), then
// its result row; any other entry: its own row.
function itemRowIds(item: ConsoleItem): string[] {
  if (isToolCallView(item)) {
    return [item.messageId, item.resultMessageId].filter((id): id is string => !!id);
  }
  const id = itemMessageId(item);
  return id ? [id] : [];
}

function itemDeleted(item: ConsoleItem): boolean {
  return isCompressionGroup(item) ? !!item.event.deleted : !!item.deleted;
}

function selectKey(item: ConsoleItem, index: number): string {
  return isToolCallView(item) ? `call:${item.callId}` : itemMessageId(item) ?? `i:${index}`;
}

// What the composer says it will do right now. The wording has to match the
// keyboard: on a phone Enter only breaks the line and Send is the only way out.
function composerPlaceholder(s: {
  dispatchMode: boolean;
  dispatching: boolean;
  pendingJoins: number;
  compressingNow: boolean;
  waitingConfirm: boolean;
  turnRunning: boolean;
  enterInsertsNewline: boolean;
  canAttachImages: boolean;
}): string {
  if (s.dispatchMode) {
    return "派发模式：消息通过 POST /messages 发来，每条在新分支里处理；这里不能直接输入";
  }
  if (s.dispatching) {
    return `并行分支还在处理（还有 ${s.pendingJoins} 个结果没拼回来），全部拼回后才能发消息`;
  }
  if (s.compressingNow) {
    return "正在压缩历史… 压缩完才能发消息";
  }
  const keys = s.enterInsertsNewline ? "回车换行，点 Send 发送" : "回车发送，Shift+回车换行";
  if (s.waitingConfirm) {
    // The confirm card has its own note field, which reaches the turn before
    // its next step; this composer stays the next turn.
    return `正在等待工具确认：这里发的消息排在下一轮（要跟着这次确认走，用确认卡里的附言框）`;
  }
  if (s.turnRunning) {
    return `运行中：发送会插入当前轮的下一步，来不及就排到下一轮（${keys}）`;
  }
  return s.canAttachImages
    ? `输入消息…（${keys}；可粘贴或拖入图片）`
    : s.enterInsertsNewline
      ? `输入消息…（${keys}）`
      : "Send a message… (Enter to send, Shift+Enter for newline)";
}

// The backend explains a refused span in English; say it in Chinese.
function compressSkipText(reason: string | undefined): string {
  if (!reason) return "";
  if (reason.includes("whole turns only")) {
    return "选中的不是完整的轮次。请从某轮的用户输入开始，选到某轮的最后一条回复（含中间的工具调用）";
  }
  if (reason.includes("did not complete normally")) {
    const at = reason.match(/started at (\S+)/)?.[1];
    const when = at ? `（${new Date(at).toLocaleString()} 开始的那一轮）` : "";
    return `选中的最后一轮没有正常结束${when}，是失败、取消或者还在运行的。请把选区的结尾移到某个正常结束的轮次`;
  }
  if (reason.includes("borrowed history")) {
    return "选中的里面有从原会话借用的历史，借用的部分在分支里只读，不能压缩";
  }
  if (reason.includes("whole-history summary")) {
    return "选中的消息已经在整段压缩的范围里，不能再单独压缩";
  }
  if (reason.includes("not in this session")) {
    return "选中的消息不在这个会话的记录里，请刷新后重选";
  }
  if (reason.includes("no completed turns after the last summary")) {
    return "最后一条摘要之后没有已完成的轮次";
  }
  return reason;
}

// Left-hand label of one summary-merge rule in the Overview breakdown:
// "Summaries (3)" in the single-number mode, otherwise "<kind> → <into> (n)",
// shortened to "<kind> (n)" when a rule merges a kind into itself.
function breakdownLabel(item: SummaryBreakdownItem): string {
  if (item.kind === null) return `Summaries (${item.count})`;
  const kindLabel = Array.isArray(item.kind) ? item.kind.join(" + ") : item.kind;
  const showInto = item.into !== null && item.into !== kindLabel;
  return `${kindLabel}${showInto ? ` → ${item.into}` : ""} (${item.count})`;
}
