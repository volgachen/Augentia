import { useEffect, useMemo, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { useStore } from "../store/sessions";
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
export default function LeftSessionSidebar() {
  const sessions = useStore((s) => s.sessions);
  const navigate = useNavigate();
  const location = useLocation();
  const [open, setOpen] = useState(false);
  const [pinned, setPinned] = useState(false);
  const [collapsed, setCollapsed] = useState<Set<string>>(() => new Set());
  const hideTimer = useRef<number | null>(null);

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
  const hideLater = () => {
    if (pinned) return;
    clearHide();
    hideTimer.current = window.setTimeout(() => {
      hideTimer.current = null;
      setOpen(false);
    }, AUTO_HIDE_MS);
  };
  useEffect(() => clearHide, []);

  const toggleFold = (id: string) =>
    setCollapsed((cur) => {
      const next = new Set(cur);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const jump = (id: string) => {
    navigate(`/console/${id}`);
    if (!pinned) setOpen(false);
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
          className={`group flex items-center gap-1 rounded px-1 py-1 hover:bg-gray-800 ${
            isCurrent ? "bg-gray-800/80" : ""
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
        className="fixed inset-y-0 left-0 w-3 cursor-pointer"
        aria-hidden={open}
      >
        <div className="absolute inset-y-0 left-0 w-[3px] bg-gray-700/40 transition-colors hover:bg-indigo-500/60" />
        <div
          className="absolute top-1/2 left-0 flex h-16 w-3 -translate-y-1/2 items-center justify-center
            rounded-r bg-gray-800/70 text-[9px] text-gray-400"
        >
          ▸
        </div>
      </div>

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
        </div>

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
