"""Agent World adapter: ``GET /api/v1/world/agents`` and ``GET /api/v1/world/events``
(docs/04-world-api-contract.md).

A read-only projection of Augentia sessions into the Agent World ``AgentView``
shape: one World Agent = one Session (Augentia has no agent instances, only
templates). Every request recomputes the whole list from the database and the
in-process runner registry - no background loop, no cached state machine, no
WebSocket (contract §1).

Status derivation is contract §4: ``waiting`` = WAITING_CONFIRM, ``failed`` =
ERROR, ``running`` = a tool call is executing (the newest agent row has
tool_calls no later tool row answers), ``thinking`` = a turn is running
without such a call (an approximation: Augentia drops CAgent's step_start),
``completed`` = the last mark row is a ``turn_end`` with stop_reason
completed/step_limit inside a 10-second window, ``idle`` = everything else.
The window is recomputed from the mark's ``created_at`` on every request, so
it decays without a timer; ``currentTask`` is read from the newest user row,
so an idle session keeps showing the task it last ran.

Events (contract §5, v2; §6, v2.1) are computed from the database on every
request: ``message.sent`` (a cross-session user row: ``from_session_id`` set),
``user.message`` (a human user row: ``from_session_id`` NULL, not a summary),
``session.spawned`` (a child session: ``parent_session_id`` set) and
``session.closed`` (a session with ``deleted_at`` set). The cursor is opaque
(``<UTC ISO>|<event id>``), ordered by (at, id); a 2-second lookback before
the cursor is re-read so rows that land later with an older ``created_at``
(edits) are not missed, which makes delivery at-least-once. The ref table
covers soft-deleted sessions too (branches aside), so a closed session keeps
its history and its ``session.closed`` event.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.adapters.registry import AdapterRegistry, get_registry
from app.core import dispatching
from app.core.branch_join import BRANCH_SUMMARY
from app.core.compressed import NAME_KEY, SUMMARY_NAMES
from app.db.deps import get_db
from app.db.interface import IAgentDatabase
from app.models.domain import Message, MessageRole, Session, SessionStatus

logger = logging.getLogger("augentia.world")

router = APIRouter(prefix="/world", tags=["world"])

# A turn that ended with a turn_end mark (stop_reason completed / step_limit)
# reports as "completed" for this long; computed from the mark's created_at.
COMPLETED_WINDOW = timedelta(seconds=10)
# currentTask is the newest user message, cut to this many characters.
TASK_MAX_CHARS = 80
# /world/agents only needs the end of a session's history (the newest user
# row, the newest turn_end mark, and the newest agent row with its tool
# rows); reading all of it costs megabytes per poll on a long session. Read
# the last TAIL_LIMIT rows instead: a running turn's agent row and the tool
# rows after it sit within a few rows of the end, and 50 leaves ample room.
TAIL_LIMIT = 50
# Events (contract §5): rows created within this window before the cursor are
# read again (and re-delivered), which makes v1 at-least-once.
EVENTS_LOOKBACK = timedelta(seconds=2)
EVENTS_DEFAULT_LIMIT = 200
EVENTS_MAX_LIMIT = 1000
# Position part of a "since" cursor that means "before the first event" (the
# cursor emitted for a request without `since`). An event id, like every
# cursor position (contract §6.2/§6.3).
_ZERO_UUID = "00000000-0000-0000-0000-000000000000"
_ZERO_EVENT_ID = f"msg:{_ZERO_UUID}"
# Kinds of session-scoped events, by the suffix of their event id.
_SESSION_EVENT_KINDS = ("spawned", "closed")

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

WorldStatus = Literal["idle", "thinking", "running", "waiting", "completed", "failed"]


class AgentView(BaseModel):
    id: str
    name: str
    status: WorldStatus
    currentTask: Optional[str] = None
    currentTool: Optional[str] = None
    activeSessionId: Optional[str] = None
    # session.parent_session_id; omitted for a root session (contract §2).
    parentSessionId: Optional[str] = None
    updatedAt: int


class AgentsResponse(BaseModel):
    agents: list[AgentView]


class WorldRef(BaseModel):
    id: str
    name: str


WorldEventType = Literal["message.sent", "user.message", "session.spawned", "session.closed"]


class WorldEvent(BaseModel):
    id: str
    type: WorldEventType
    at: int
    # Absent for user.message and for a root session.closed (contract §6.1).
    actor: Optional[WorldRef] = None
    target: WorldRef
    task: Optional[str] = None


class EventsResponse(BaseModel):
    cursor: str
    events: list[WorldEvent]


# ---- timestamps --------------------------------------------------------------

def _parse_ts(value) -> datetime | None:
    """Aware UTC datetime from what the DB layer hands back.

    sqlite returns aware UTC datetimes (and ISO strings with "+00:00"), MySQL
    returns naive datetimes whose value is UTC; ISO strings may also carry a
    trailing "Z". All of them mean the same instant.
    """
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _epoch_ms(value) -> int:
    ts = _parse_ts(value)
    return int(ts.timestamp() * 1000) if ts is not None else 0


def _latest_ts(session: Session) -> datetime | None:
    """The newer of updated_at and last_message_at (updatedAt, contract §2)."""
    stamps = [ts for ts in (_parse_ts(session.updated_at), _parse_ts(session.last_message_at)) if ts]
    return max(stamps) if stamps else None


# ---- message helpers ---------------------------------------------------------

def _json_obj(content: str | None) -> dict | None:
    try:
        value = json.loads(content or "")
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _is_summary_row(message: Message) -> bool:
    """A user row standing for summary text (compressed history or a joined
    branch result), not something a person or another session wrote."""
    if message.role != MessageRole.USER:
        return False
    name = (message.metadata or {}).get(NAME_KEY)
    return name in SUMMARY_NAMES or name == BRANCH_SUMMARY


def _agent_tool_calls(message: Message) -> list[tuple[str, str]]:
    """(call_id, tool name) of an agent row's tool_calls (OpenAI wire format)."""
    payload = _json_obj(message.content)
    if payload is None:
        return []
    calls: list[tuple[str, str]] = []
    for call in payload.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        name = function.get("name") or call.get("name")
        call_id = call.get("id")
        if isinstance(call_id, str) and call_id and isinstance(name, str) and name:
            calls.append((call_id, name))
    return calls


def _tool_row_call_id(message: Message) -> str | None:
    payload = _json_obj(message.content)
    if payload is None:
        return None
    call_id = payload.get("tool_call_id")
    return call_id if isinstance(call_id, str) and call_id else None


def _unpaired_tool_calls(messages: list[Message]) -> list[str]:
    """Tool names of the newest agent row whose calls no later tool row answers.

    A call in that state is executing right now (or waiting for confirmation,
    which the WAITING_CONFIRM status already reports as ``waiting``).
    """
    start = next((i for i in range(len(messages) - 1, -1, -1)
                  if messages[i].role == MessageRole.AGENT), None)
    if start is None:
        return []
    calls = _agent_tool_calls(messages[start])
    if not calls:
        return []
    answered: set[str] = set()
    for message in messages[start + 1:]:
        if message.role == MessageRole.TOOL:
            call_id = _tool_row_call_id(message)
            if call_id:
                answered.add(call_id)
    return [name for call_id, name in calls if call_id not in answered]


@dataclass
class _Tail:
    last_user_text: str | None
    last_mark: Message | None
    unpaired_calls: list[str]


def _read_tail(messages: list[Message]) -> _Tail:
    """What the status rules and currentTask need from a session's own rows.

    `messages` is the newest TAIL_LIMIT rows (or the whole history when it is
    shorter). Everything here looks for the newest matching row: when the
    window holds no non-summary user row / no mark row / no agent row at all,
    that item is simply absent (None / empty), as it would be for a session
    whose history had none.
    """
    last_user_text: str | None = None
    for message in reversed(messages):
        if message.role == MessageRole.USER and not _is_summary_row(message):
            text = (message.content or "").strip()
            if text:
                last_user_text = text[:TASK_MAX_CHARS]
            break
    last_mark = next((m for m in reversed(messages) if m.role == MessageRole.MARK), None)
    return _Tail(
        last_user_text=last_user_text,
        last_mark=last_mark,
        unpaired_calls=_unpaired_tool_calls(messages),
    )


def _turn_ended_tail(tail: _Tail, now: datetime) -> bool:
    """The session's newest turn ended normally within COMPLETED_WINDOW."""
    if tail.last_mark is None:
        return False
    payload = _json_obj(tail.last_mark.content) or {}
    if payload.get("name") != "turn_end":
        return False
    stop_reason = (payload.get("metadata") or {}).get("stop_reason")
    if stop_reason not in ("completed", "step_limit"):
        return False
    created = _parse_ts(tail.last_mark.created_at)
    return created is not None and now - created < COMPLETED_WINDOW


# ---- runners -----------------------------------------------------------------

def _runner_for(registry: AdapterRegistry, session_id: str):
    """The live runner for this session, or None (never loaded / reclaimed)."""
    try:
        return registry.get(session_id)
    except KeyError:
        return None


def _pending_confirm_tool(runner) -> str | None:
    """Name of the tool call awaiting a human decision (runner's cached
    TOOL_CONFIRM event, whose data is JSON {"call_id", "name", "args"})."""
    confirms = getattr(runner, "_pending_confirms", None) if runner is not None else None
    if not confirms:
        return None
    for event in reversed(list(confirms.values())):
        data = getattr(event, "data", None)
        payload = _json_obj(data) if isinstance(data, str) else None
        name = (payload or {}).get("name")
        if isinstance(name, str) and name:
            return name
    return None


# ---- the AgentView -----------------------------------------------------------

def _display_name(session: Session) -> str:
    title = (session.title or "").strip()
    if title:
        return title
    return f"{session.agent_id}-{session.id[:8]}"


def _needs_tail(session: Session) -> bool:
    """Whether the session's messages are worth reading this request.

    Busy sessions need them (running vs thinking, currentTask). Idle ones
    (WAITING_USER / INITIALIZING) need them too: currentTask is the newest
    user row, so it stays visible while the agent sits idle, and the completed
    window is decided from the turn_end mark's created_at. A session with no
    messages at all has neither, so it is answered from the row alone.
    ERROR / DISPATCHING answer from the row alone, so statuses that need no
    tail stay cheap. When the messages are read, only the last TAIL_LIMIT
    rows are (get_own_messages(tail=...)), not the whole history.
    """
    if session.status in (SessionStatus.RUNNING, SessionStatus.COMPRESSING,
                          SessionStatus.WAITING_CONFIRM):
        return True
    if session.status in (SessionStatus.WAITING_USER, SessionStatus.INITIALIZING):
        return session.last_message_at is not None
    return False


def _world_status(session: Session, runner, tail: _Tail | None, now: datetime) -> WorldStatus:
    status = session.status

    if status == SessionStatus.WAITING_CONFIRM:
        return "waiting"
    if status == SessionStatus.ERROR:
        return "failed"
    if status in (SessionStatus.RUNNING, SessionStatus.COMPRESSING):
        # A stored RUNNING with a live runner that holds no work is stale
        # (crashed turn, restarted backend); with no runner at all the DB is
        # the only source.
        if status == SessionStatus.RUNNING and runner is not None and not runner.is_busy:
            return "idle"
        if tail is not None and tail.unpaired_calls:
            return "running"
        return "thinking"
    if status in (SessionStatus.WAITING_USER, SessionStatus.INITIALIZING):
        if tail is not None and _turn_ended_tail(tail, now):
            return "completed"
        return "idle"
    if status == SessionStatus.DISPATCHING:
        # The host runs no turns of its own; its branches are separate rows
        # (fork branches, not listed here). Pending results mean work is out.
        return "running" if session.pending_joins else "idle"
    # SessionStatus.COMPLETED is never stored; anything unknown is idle.
    return "idle"


async def _agent_view(db: IAgentDatabase, registry: AdapterRegistry,
                      session: Session, now: datetime) -> AgentView:
    runner = _runner_for(registry, session.id)

    tail: _Tail | None = None
    if _needs_tail(session):
        tail = _read_tail(await db.get_own_messages(session.id, tail=TAIL_LIMIT))

    world_status = _world_status(session, runner, tail, now)

    current_tool: str | None = None
    if world_status == "waiting":
        current_tool = _pending_confirm_tool(runner)
    elif world_status == "running" and tail is not None and tail.unpaired_calls:
        current_tool = tail.unpaired_calls[0]

    return AgentView(
        id=session.id,
        name=_display_name(session),
        status=world_status,
        currentTask=tail.last_user_text if tail is not None else None,
        currentTool=current_tool,
        activeSessionId=session.id,
        parentSessionId=session.parent_session_id,
        updatedAt=_epoch_ms(_latest_ts(session)),
    )


@router.get("/agents", response_model=AgentsResponse, response_model_exclude_none=True)
async def list_world_agents(
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
) -> AgentsResponse:
    """Every World Agent (one per Augentia session), computed on each request."""
    now = datetime.now(timezone.utc)
    sessions = await db.list_session_summaries()
    # Report DISPATCHING / pending_joins the same way GET /sessions does.
    sessions = await dispatching.view_all(db, sessions)
    # fork-dispatch branches are not agents of their own (contract §3).
    sessions = [s for s in sessions if not s.join_into_session_id]
    sessions.sort(key=lambda s: (_parse_ts(s.created_at) or _EPOCH, s.id))

    agents = [await _agent_view(db, registry, session, now) for session in sessions]
    return AgentsResponse(agents=agents)


# ---- events (contract §5, §6) ------------------------------------------------

def _format_cursor(ts: datetime, position: str) -> str:
    """Opaque cursor: the UTC instant (full precision) and the event id."""
    return f"{ts.astimezone(timezone.utc).isoformat()}|{position}"


def _canonical_event_id(value: str) -> str | None:
    """The canonical event id for a cursor position, or None when malformed.

    Accepts the §6.2 forms (``msg:<uuid>``, ``session:<uuid>:spawned|closed``)
    and the v2 cursor form (a bare uuid, read as ``msg:<uuid>``; §6.3).
    """
    if ":" not in value:
        # v2 cursor: the message id alone.
        try:
            return f"msg:{uuid.UUID(value)}"
        except (ValueError, AttributeError, TypeError):
            return None
    prefix, sep, rest = value.partition(":")
    if prefix == "msg":
        try:
            return f"msg:{uuid.UUID(rest)}"
        except (ValueError, AttributeError, TypeError):
            return None
    if prefix == "session":
        sid, sep2, kind = rest.rpartition(":")
        if sep2 and kind in _SESSION_EVENT_KINDS:
            try:
                return f"session:{uuid.UUID(sid)}:{kind}"
            except (ValueError, AttributeError, TypeError):
                return None
    return None


def _parse_cursor(value: str) -> tuple[datetime, str] | None:
    """(instant, event id) from a cursor string, or None when malformed."""
    raw_ts, sep, position = value.partition("|")
    if not sep:
        return None
    ts = _parse_ts(raw_ts)
    if ts is None:
        return None
    event_id = _canonical_event_id(position)
    if event_id is None:
        return None
    return ts, event_id


def _clip_task(text: str | None) -> str | None:
    text = (text or "").strip()
    return text[:TASK_MAX_CHARS] if text else None


def _event_task(content: str | None, actor_id: str) -> str | None:
    """Message text for a message.sent WorldEvent: the from-session prefix
    stripped once, whitespace trimmed, cut to TASK_MAX_CHARS; None when
    nothing is left."""
    text = content or ""
    text = re.sub(r"^\[from-session:" + re.escape(actor_id) + r"\]\s", "", text, count=1)
    return _clip_task(text)


def _message_event(message: Message, agents: dict[str, WorldRef]) -> WorldEvent | None:
    """The event a user message row stands for, or None when the row is not
    one (or its end is not a World Agent).

    A row with ``from_session_id`` is a cross-session message (``message.sent``);
    a row without one is a human message (``user.message``) unless it is a
    summary row or was written by a plugin. An edit leaves the old row behind
    with metadata.edited_to: only the replacement counts as the event.
    """
    if message.role != MessageRole.USER:
        return None
    metadata = message.metadata or {}
    if metadata.get("edited_to"):
        return None
    target = agents.get(message.session_id)
    if target is None:
        return None
    ts = _parse_ts(message.created_at)
    if ts is None:
        return None
    sender = message.from_session_id
    if sender:
        if sender.startswith("plugin:"):
            return None
        actor = agents.get(sender)
        if actor is None:
            return None
        return WorldEvent(
            id=f"msg:{message.id}",
            type="message.sent",
            at=_epoch_ms(ts),
            actor=actor,
            target=target,
            task=_event_task(message.content, sender),
        )
    if _is_summary_row(message) or metadata.get("plugin_label"):
        return None
    return WorldEvent(
        id=f"msg:{message.id}",
        type="user.message",
        at=_epoch_ms(ts),
        target=target,
        task=_clip_task(message.content),
    )


def _session_ref(session_id: str, agents: dict[str, WorldRef]) -> WorldRef:
    """The ref for a parent that is not in the ref table (e.g. a branch):
    its id, as the name."""
    return agents.get(session_id) or WorldRef(id=session_id, name=session_id)


def _session_events(session: Session, agents: dict[str, WorldRef]) -> list[WorldEvent]:
    """The session-level events a session row stands for (spawned / closed).

    Only non-branch sessions reach here (the caller filters branches out).
    """
    target = agents.get(session.id)
    if target is None:
        return []
    events: list[WorldEvent] = []
    parent = session.parent_session_id
    actor = _session_ref(parent, agents) if parent else None
    spawned_at = _parse_ts(session.created_at)
    if parent and spawned_at is not None:
        events.append(WorldEvent(
            id=f"session:{session.id}:spawned",
            type="session.spawned",
            at=_epoch_ms(spawned_at),
            actor=actor,
            target=target,
        ))
    closed_at = _parse_ts(session.deleted_at)
    if closed_at is not None:
        events.append(WorldEvent(
            id=f"session:{session.id}:closed",
            type="session.closed",
            at=_epoch_ms(closed_at),
            actor=actor,
            target=target,
        ))
    return events


@router.get("/events", response_model=EventsResponse, response_model_exclude_none=True)
async def list_world_events(
    since: str | None = None,
    limit: int = EVENTS_DEFAULT_LIMIT,
    db: IAgentDatabase = Depends(get_db),
) -> EventsResponse:
    """World events after `since`, computed on each request (§5, §6)."""
    now = datetime.now(timezone.utc)
    limit = min(max(limit, 1), EVENTS_MAX_LIMIT)

    if since is None or since == "":
        # No cursor: start from now, replay nothing (§5.3).
        return EventsResponse(cursor=_format_cursor(now, _ZERO_EVENT_ID), events=[])
    if since == "0":
        cursor_pos: tuple[int, str] | None = None  # before the first event
        cutoff: datetime | None = None
        since_cursor = "0"
    else:
        parsed = _parse_cursor(since)
        if parsed is None:
            raise HTTPException(status_code=400, detail="invalid cursor")
        cursor_pos = (_epoch_ms(parsed[0]), parsed[1])
        cutoff = parsed[0]
        # Echoed back in the canonical form (full event id, §6.3), also when
        # the client sent a v2 bare-uuid cursor.
        since_cursor = _format_cursor(parsed[0], parsed[1])
    # Row-level filter (§5.4.2): read from 2s before the cursor.
    read_after = cutoff - EVENTS_LOOKBACK if cutoff is not None else None

    # The ref table includes soft-deleted sessions (contract §6.4): a closed
    # session keeps its history and its session.closed event.
    sessions = await db.list_session_summaries(include_deleted=True)
    # fork-dispatch branches are not World Agents (contract §3).
    sessions = [s for s in sessions if not s.join_into_session_id]
    agents = {s.id: WorldRef(id=s.id, name=_display_name(s)) for s in sessions}

    # Each candidate: ((at ms, event id), cursor, event).
    ahead: list[tuple[tuple[int, str], str, WorldEvent]] = []
    behind: list[tuple[tuple[int, str], str, WorldEvent]] = []

    def collect(event: WorldEvent, ts: datetime) -> None:
        pos = (event.at, event.id)
        if cursor_pos is not None and pos <= cursor_pos:
            # At or before the cursor: the cursor's own event is left out;
            # an earlier one is only re-read inside the lookback window (and
            # re-sent when nothing is new).
            if pos == cursor_pos or read_after is None or ts < read_after:
                return
            behind.append((pos, _format_cursor(ts, event.id), event))
            return
        ahead.append((pos, _format_cursor(ts, event.id), event))

    # Session-level events (spawned / closed): the sessions table is small, so
    # it is scanned whole; last_message_at plays no part here (§6.4).
    for session in sessions:
        for event in _session_events(session, agents):
            collect(event, _parse_ts(session.deleted_at if event.type == "session.closed"
                                    else session.created_at))

    # Message events: cross-session (message.sent) and human (user.message).
    for session in sessions:
        last = _parse_ts(session.last_message_at)
        if last is None:
            continue
        # Session-level skip (§5.4.1): a session whose newest message is older
        # than the lookback start (cursor - 2s) has nothing new and nothing in
        # the lookback window, so its messages are not read at all. The 2s
        # margin is what lets a late row (an edit keeping its old created_at,
        # which never moves last_message_at forward) still be found.
        if read_after is not None and last < read_after:
            continue
        rows = await db.get_own_messages(session.id, include_deleted=True, after=read_after)
        for message in rows:
            event = _message_event(message, agents)
            if event is None:
                continue
            collect(event, _parse_ts(message.created_at))

    ahead.sort(key=lambda item: item[0])
    if ahead:
        # Strictly after the cursor: a clean page, no duplicates.
        page = ahead[:limit]
        return EventsResponse(cursor=page[-1][1], events=[e for _, _, e in page])

    # Nothing new: re-send the lookback window (events in the 2s before the
    # cursor, the cursor's own event left out) so a row that landed later
    # with an older created_at (an edit) is not missed. At-least-once: the
    # client dedupes by event id; the cursor does not move.
    behind.sort(key=lambda item: item[0])
    if behind:
        return EventsResponse(cursor=since_cursor,
                              events=[e for _, _, e in behind[-limit:]])
    return EventsResponse(cursor=since_cursor, events=[])

