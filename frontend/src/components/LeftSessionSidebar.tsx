import { useEffect, useMemo, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { useStore } from "../store/sessions";
import { useToastStore } from "../store/toasts";
import type { Session, SessionStatus } from "../api/types";
import { statusLabel, statusTitle } from "./statusLabel";

// Same dot colours as the sub-agent panel and the dashboard badges.
const STATUS_DOT: Record<SessionStatus, string> = {
  INITIALIZING: "bg-yellow-400",
  RUNNING: "bg-green-400",
  WAITING_USER: "bg-blue-400",
  WAITING_CONFIRM: "bg-orange-400",
  COMPRESSING: "bg-purple-400",
  COMPLETED: "bg-gray-500",
  ERROR: "bg-red-400",
  DISPATCHING: "bg-sky-400",
};

type Entry = { session: Session };

// A session with no messages yet falls back to its creation time, so it does
// not sink below every session that has ever been talked to.
const ownActivity = (s: Session) => s.last_message_at ?? s.created_at;

interface Node {
  session: Session;
  depth: number;
  children: Node[];
  // Newest activity anywhere in this node's subtree: what it is ordered by, so
  // a parent whose child just finished a turn floats to the top with it.
  sortKey: string;
  hasChildren: boolean;
}

/**
 * Build the parent -> child forest, ordered by newest activity first.
 *
 * Roots and each sibling group are sorted by their subtree's latest activity,
 * so a parent with a recently active child ranks above its quieter siblings —
 * which is what "by time" should mean when work happens inside children.
 * Children whose parent is not in the store become roots, so nothing is
 * hidden; a visited set guards against a cycle in parent_session_id.
 */
function buildTree(entries: Entry[]): Node[] {
  const byId = new Map(entries.map((e) => [e.session.id, e.session]));
  const kids = new Map<string, Session[]>();
  for (const { session } of entries) {
    const pid = session.parent_session_id;
    if (pid && byId.has(pid)) {
      const arr = kids.get(pid) ?? [];
      arr.push(session);
      kids.set(pid, arr);
    }
  }

  const visited = new Set<string>();
  const build = (session: Session, depth: number): Node | null => {
    if (visited.has(session.id)) return null; // cycle guard
    visited.add(session.id);
    // Siblings are ordered by subtree activity, like the roots: the API does
    // not promise an order, so a recently active child must not depend on
    // where it happened to sit in the response.
    const children = (kids.get(session.id) ?? [])
      .map((c) => build(c, depth + 1))
      .filter((n): n is Node => n !== null)
      .sort((a, b) => b.sortKey.localeCompare(a.sortKey));
    const latest = [ownActivity(session), ...children.map((c) => c.sortKey)].reduce(
      (a, b) => (b > a ? b : a),
    );
    return { session, depth, children, sortKey: latest, hasChildren: children.length > 0 };
  };

  return entries
    .filter(({ session }) => {
      const pid = session.parent_session_id;
      return !pid || !byId.has(pid);
    })
    .map(({ session }) => build(session, 0))
    .filter((n): n is Node => n !== null)
    .sort((a, b) => b.sortKey.localeCompare(a.sortKey));
}

/** "14:05" today, "12-17" this year, "25-12-17" otherwise. */
function shortTime(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const now = new Date();
  const pad = (n: number) => String(n).padStart(2, "0");
  if (d.toDateString() === now.toDateString()) return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  if (d.getFullYear() === now.getFullYear()) return `${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  return `${String(d.getFullYear()).slice(2)}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

const AUTO_HIDE_MS = 250;

// Phones have no hover, so the strip cannot open the panel there and the
// auto-hide timer would never be cancelled by a pointer: the panel is
// opened by a tap and closed by the backdrop, the close button or a tap on
// a session.
function useIsNarrow(): boolean {
  const [narrow, setNarrow] = useState(
    () => typeof window !== "undefined" && window.matchMedia("(max-width: 767px)").matches,
  );
  useEffect(() => {
    const mq = window.matchMedia("(max-width: 767px)");
    const onChange = () => setNarrow(mq.matches);
    onChange();
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);
  return narrow;
}
const WIDTH_CLASS = "w-[272px]";

/**
 * Session switcher on the left edge: a thin hover strip that expands into an
 * overlay panel, so it never takes width from the page behind it.
 *
 * Collapsed by default; opens when the pointer enters the strip or the panel,
 * closes ~250ms after it leaves (unless pinned). Rows navigate to
 * /console/:id and highlight the session currently being viewed. Parents can
 * be folded, and a click on the fold toggle never navigates.
 */
// `openRequest` is bumped by the shell (the phone's top-bar button) to ask
// for the panel; the panel keeps its own open state, so hover, the pin and
// the auto-hide timer are untouched.
export default function LeftSessionSidebar({ openRequest = 0 }: { openRequest?: number }) {
  const sessions = useStore((s) => s.sessions);
  const reparentSession = useStore((s) => s.reparentSession);
  const upsertToast = useToastStore((s) => s.upsertToast);
  const navigate = useNavigate();
  const location = useLocation();
  const [open, setOpen] = useState(false);
  const isNarrow = useIsNarrow();
  const seenRequest = useRef(openRequest);
  const [pinned, setPinned] = useState(false);
  const [collapsed, setCollapsed] = useState<Set<string>>(() => new Set());
  // The session being dragged, and the row / zone it would drop on.
  const [draggingId, setDraggingId] = useState<string | null>(null);
  const [dropTarget, setDropTarget] = useState<string | "detach" | null>(null);
  const hideTimer = useRef<number | null>(null);
  // Mirrors draggingId for handlers that act in the same tick as the state
  // change: dragend clears the state and then must schedule the hide, which
  // the state check would still block because React has not re-rendered yet.
  const draggingRef = useRef<string | null>(null);

  const currentId = location.pathname.match(/^\/console\/(.+)$/)?.[1];
  const roots = useMemo(() => buildTree(Object.values(sessions)), [sessions]);

  const clearHide = () => {
    if (hideTimer.current !== null) {
      window.clearTimeout(hideTimer.current);
      hideTimer.current = null;
    }
  };
  const show = () => {
    clearHide();
    setOpen(true);
  };

  // The shell (the phone's top-bar button) asks for the panel by bumping
  // openRequest; the first render carries the initial value and is ignored.
  useEffect(() => {
    if (openRequest === seenRequest.current) return;
    seenRequest.current = openRequest;
    clearHide();
    setOpen(true);
  }, [openRequest]);
  const hideLater = () => {
    // A drag fires mouseleave on its own (the pointer is "grabbed"),
    // which would collapse the panel mid-drag. Stay open until drop.
    if (pinned || draggingRef.current !== null) return;
    // On a phone the panel is tap-driven: there is no pointer to leave
    // with, and a stray mouseleave would close it under the finger.
    if (isNarrow) return;
    clearHide();
    hideTimer.current = window.setTimeout(() => {
      hideTimer.current = null;
      setOpen(false);
    }, AUTO_HIDE_MS);
  };
  useEffect(() => clearHide, []);

  // True when `candidate` sits anywhere under `ancestor` in the parent chain.
  const isDescendant = (ancestor: string, candidate: string): boolean => {
    const parentOf = new Map(
      Object.values(sessions).map((e) => [e.session.id, e.session.parent_session_id]),
    );
    let steps = 0;
    for (let pid = parentOf.get(candidate); pid; pid = parentOf.get(pid)) {
      if (pid === ancestor) return true;
      // Bounded by the session count, so a cycle cannot spin forever.
      if (++steps > parentOf.size) break;
    }
    return false;
  };

  // Targets the dragged session may not be dropped on: itself, its own
  // descendants (that would make a cycle) and its current parent (it is
  // already that session's child).
  const forbidden = useMemo(() => {
    const blocked = new Set<string>();
    if (!draggingId) return blocked;
    const parentOf = new Map(
      Object.values(sessions).map((e) => [e.session.id, e.session.parent_session_id]),
    );
    blocked.add(draggingId);
    blocked.add(parentOf.get(draggingId) ?? "");
    // Walk down from the dragged session; bounded by the session count so a
    // cycle in parent_session_id cannot spin forever.
    const kids = new Map<string, string[]>();
    for (const [id, pid] of parentOf) {
      if (!pid) continue;
      const arr = kids.get(pid) ?? [];
      arr.push(id);
      kids.set(pid, arr);
    }
    const queue = [draggingId];
    while (queue.length && blocked.size <= parentOf.size + 2) {
      const id = queue.shift() as string;
      for (const kid of kids.get(id) ?? []) {
        if (!blocked.has(kid)) {
          blocked.add(kid);
          queue.push(kid);
        }
      }
    }
    blocked.delete("");
    return blocked;
  }, [draggingId, sessions]);

  const titleOf = (id: string) =>
    sessions[id]?.session.title?.trim() || `${id.slice(0, 8)}…`;

  // Apply a re-parent, then offer to undo it. No confirm dialog: the toast's
  // action puts the tree back with one click.
  const applyReparent = (id: string, parentId: string | null) => {
    const prevParentId = sessions[id]?.session.parent_session_id ?? null;
    const name = titleOf(id);
    const target = parentId === null ? null : titleOf(parentId);
    reparentSession(id, parentId)
      .then(() => {
        if (parentId) {
          // Show what was just dropped in.
          setCollapsed((cur) => {
            if (!cur.has(parentId)) return cur;
            const next = new Set(cur);
            next.delete(parentId);
            return next;
          });
        }
        upsertToast({
          id: `reparent:${id}:${Date.now()}`,
          sessionId: id,
          title: "会话层级已更新",
          message: target ? `已将「${name}」设为「${target}」的子会话` : `已将「${name}」脱离为顶层会话`,
          status: "INFO",
          action: {
            label: "撤销",
            onClick: () => {
              void reparentSession(id, prevParentId).catch(() => {
                upsertToast({
                  id: `reparent-undo-failed:${id}:${Date.now()}`,
                  sessionId: id,
                  title: "撤销失败",
                  message: `无法把「${name}」恢复原位`,
                  status: "ERROR",
                });
              });
            },
          },
        });
      })
      .catch((e) => {
        // The tree is unchanged: the store only writes the new session after
        // the request succeeds.
        upsertToast({
          id: `reparent-failed:${id}:${Date.now()}`,
          sessionId: id,
          title: "无法更改层级",
          message: (e as Error).message,
          status: "ERROR",
        });
      });
  };

  const onRowDragStart = (e: React.DragEvent, id: string) => {
    e.dataTransfer.setData("text/plain", id);
    e.dataTransfer.effectAllowed = "move";
    clearHide();
    draggingRef.current = id;
    setDraggingId(id);
    setDropTarget(null);
  };

  const onRowDragEnd = () => {
    draggingRef.current = null;
    draggingRef.current = null;
    setDraggingId(null);
    setDropTarget(null);
    // A drag that ended outside the panel must still close it.
    if (!pinned) hideLater();
  };

  const onRowDragOver = (e: React.DragEvent, id: string) => {
    if (!draggingId || forbidden.has(id)) {
      e.dataTransfer.dropEffect = "none";
      return;
    }
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    if (dropTarget !== id) setDropTarget(id);
  };

  const onRowDrop = (e: React.DragEvent, id: string) => {
    e.preventDefault();
    e.stopPropagation();
    // Prefer the ref: dragstart sets it synchronously, while the state can
    // still be stale when a drop arrives in the same tick.
    const dragged = draggingRef.current ?? e.dataTransfer.getData("text/plain");
    draggingRef.current = null;
    setDraggingId(null);
    setDropTarget(null);
    if (!dragged) return;
    // Re-check against the dragged id itself rather than trusting `forbidden`,
    // which is derived from state that may lag behind this event.
    if (dragged === id) return;
    if (isDescendant(dragged, id)) return;
    if (sessions[dragged]?.session.parent_session_id === id) return;
    applyReparent(dragged, id);
  };

  const draggedHasParent = draggingId
    ? Boolean(sessions[draggingId]?.session.parent_session_id)
    : false;

  const toggleFold = (id: string) =>
    setCollapsed((cur) => {
      const next = new Set(cur);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const jump = (id: string) => {
    navigate(`/console/${id}`);
    // A tap on a session should leave the list behind, pinned or not:
    // there is no room on a phone to keep it over the console.
    if (isNarrow || !pinned) setOpen(false);
  };

  const renderNode = (node: Node): React.ReactNode => {
    const s = node.session;
    const folded = collapsed.has(s.id);
    const isCurrent = s.id === currentId;
    const entry = sessions[s.id];
    const title = s.title?.trim() || `${s.id.slice(0, 8)}…`;
    return (
      <div key={s.id}>
        <div
          // draggable lives on the row, not the button inside it, so a
          // plain click still navigates and the fold button still folds.
          draggable
          data-testid="sidebar-row"
          data-session-id={s.id}
          data-drop-target={dropTarget === s.id ? s.id : undefined}
          data-drop-forbidden={draggingId !== null && forbidden.has(s.id) ? "true" : undefined}
          onDragStart={(e) => onRowDragStart(e, s.id)}
          onDragEnd={onRowDragEnd}
          onDragOver={(e) => onRowDragOver(e, s.id)}
          onDragLeave={() => setDropTarget((cur) => (cur === s.id ? null : cur))}
          onDrop={(e) => onRowDrop(e, s.id)}
          className={`group flex items-center gap-1 rounded px-1 py-1 hover:bg-gray-800 ${
            isCurrent ? "bg-gray-800/80" : ""
          } ${
            dropTarget === s.id
              ? "ring-1 ring-indigo-400 bg-indigo-950/50"
              : draggingId !== null && forbidden.has(s.id)
                ? "opacity-40"
                : ""
          }`}
          style={{ paddingLeft: `${node.depth * 12 + 4}px` }}
        >
          {node.hasChildren ? (
            <button
              type="button"
              aria-label={folded ? `展开 ${title}` : `折叠 ${title}`}
              aria-expanded={!folded}
              data-testid="fold-toggle"
              onClick={(e) => {
                // Folding must never navigate to the session.
                e.stopPropagation();
                toggleFold(s.id);
              }}
              className="shrink-0 rounded px-0.5 text-[10px] leading-none text-gray-500 hover:bg-gray-700 hover:text-gray-200"
            >
              {folded ? "▸" : "▾"}
            </button>
          ) : (
            <span className="w-3 shrink-0" />
          )}
          <button
            type="button"
            data-testid="session-row"
            data-session-id={s.id}
            onClick={() => jump(s.id)}
            title={`${title}\n${statusLabel(s)}`}
            className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
          >
            <span
              className={`inline-block h-1.5 w-1.5 shrink-0 rounded-full ${STATUS_DOT[s.status]}`}
              title={statusTitle(s)}
            />
            {entry?.attentionUnread && !isCurrent && (
              <span className="shrink-0 text-[9px] text-orange-400" title="需要处理">
                ●
              </span>
            )}
            <span
              className={`min-w-0 flex-1 truncate text-xs ${
                isCurrent ? "font-medium text-white" : "text-gray-300"
              }`}
            >
              {title}
            </span>
            <span className="shrink-0 font-mono text-[10px] tabular-nums text-gray-500">
              {shortTime(ownActivity(s))}
            </span>
          </button>
        </div>
        {!folded && node.children.map(renderNode)}
      </div>
    );
  };

  return (
    // One hover region for the strip and the panel together: once open the
    // panel covers the strip, and while it is still sliding in the pointer can
    // cross the strip's edge before reaching the panel. With the handlers on
    // each element separately that crossing starts the hide timer and nothing
    // cancels it, so the panel closes with the pointer still inside it.
    <div
      // Collapsed, the hover region is only the strip: at panel width it would
      // open for any pointer over the left 272px and cover the top nav.
      className={`fixed inset-y-0 left-0 z-40 ${open ? WIDTH_CLASS : "w-3"}`}
      onMouseEnter={show}
      onMouseLeave={hideLater}
    >
      {/* Hover strip: all that shows while collapsed. An overlay, so the page
          behind keeps its full width. */}
      <div
        data-testid="left-sidebar-strip"
        // 12px on a phone too: the top-bar button is the real tap target
        // there, since an edge strip collides with the system back gesture.
        className="fixed inset-y-0 left-0 w-3 cursor-pointer"
        aria-hidden={open}
        onClick={() => setOpen(true)}
      >
        <div className="absolute inset-y-0 left-0 w-[3px] bg-gray-700/40 transition-colors hover:bg-indigo-500/60" />
        <div
          className="absolute top-1/2 left-0 flex h-16 w-3 -translate-y-1/2 items-center justify-center
            rounded-r bg-gray-800/70 text-[9px] text-gray-400"
        >
          ▸
        </div>
      </div>

      {/* Backdrop: phone only, since a mouse user dismisses by leaving. */}
      {open && isNarrow && (
        <div
          data-testid="left-sidebar-backdrop"
          onClick={() => setOpen(false)}
          className="fixed inset-0 z-40 bg-black/50"
        />
      )}

      <aside
        data-testid="left-sidebar"
        data-open={open ? "true" : "false"}
        aria-hidden={!open}
        className={`fixed inset-y-0 left-0 z-50 flex ${WIDTH_CLASS} flex-col border-r border-gray-800
          bg-gray-900/95 shadow-2xl backdrop-blur transition-transform duration-150 ${
            open ? "translate-x-0" : "-translate-x-full"
          }`}
      >
        <div className="flex shrink-0 items-center justify-between border-b border-gray-800 px-3 py-2">
          <span className="text-[10px] font-semibold uppercase tracking-wide text-gray-400">
            Sessions
          </span>
          <div className="flex items-center gap-1">
          <button
            type="button"
            data-testid="pin-toggle"
            aria-pressed={pinned}
            onClick={() => setPinned((v) => !v)}
            title={pinned ? "取消固定（鼠标离开后自动收起）" : "固定（鼠标离开后不收起）"}
            className={`rounded px-1.5 py-0.5 text-[11px] leading-none ${
              pinned
                ? "bg-indigo-600/30 text-indigo-300"
                : "text-gray-500 hover:bg-gray-800 hover:text-gray-300"
            }`}
          >
            📌
          </button>
          {/* Phone only: a tap target, since there is no hover to leave. */}
          {isNarrow && (
            <button
              type="button"
              data-testid="left-sidebar-close"
              aria-label="关闭会话列表"
              onClick={() => setOpen(false)}
              className="rounded px-1.5 py-0.5 text-xs leading-none text-gray-400 hover:bg-gray-800 hover:text-gray-200"
            >
              ✕
            </button>
          )}
          </div>
        </div>

        {draggingId !== null && (
          <div
            data-testid="drag-hint"
            className="shrink-0 border-b border-gray-800 px-3 py-1.5 text-[11px] text-indigo-300"
          >
            {dropTarget === "detach"
              ? `松手把「${titleOf(draggingId)}」脱离为顶层会话`
              : dropTarget
                ? `松手设为「${titleOf(dropTarget)}」的子会话`
                : `拖动「${titleOf(draggingId)}」到目标会话上`}
          </div>
        )}
        {draggedHasParent && (
          <div
            data-testid="detach-drop-zone"
            data-drop-target={dropTarget === "detach" ? "detach" : undefined}
            onDragOver={(e) => {
              e.preventDefault();
              e.dataTransfer.dropEffect = "move";
              if (dropTarget !== "detach") setDropTarget("detach");
            }}
            onDragLeave={() => setDropTarget((cur) => (cur === "detach" ? null : cur))}
            onDrop={(e) => {
              e.preventDefault();
              const dragged = draggingId ?? e.dataTransfer.getData("text/plain");
              draggingRef.current = null;
              setDraggingId(null);
              setDropTarget(null);
              if (dragged) applyReparent(dragged, null);
            }}
            className={`mx-2 mt-1.5 shrink-0 rounded border border-dashed px-2 py-2 text-center text-[11px] ${
              dropTarget === "detach"
                ? "border-indigo-400 bg-indigo-950/50 text-indigo-200"
                : "border-gray-700 text-gray-500"
            }`}
          >
            拖到此处脱离为顶层会话
          </div>
        )}
        <div className="min-h-0 flex-1 overflow-y-auto px-1.5 py-1.5">
          {roots.length === 0 ? (
            <p className="px-2 py-2 text-xs text-gray-600">No sessions.</p>
          ) : (
            roots.map(renderNode)
          )}
        </div>
      </aside>
    </div>
  );
}
