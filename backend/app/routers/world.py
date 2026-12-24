"""Agent World adapter: ``GET /api/v1/world/agents`` (docs/04-world-api-contract.md).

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
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends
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

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

WorldStatus = Literal["idle", "thinking", "running", "waiting", "completed", "failed"]


class AgentView(BaseModel):
    id: str
    name: str
    status: WorldStatus
    currentTask: Optional[str] = None
    currentTool: Optional[str] = None
    activeSessionId: Optional[str] = None
    updatedAt: int


class AgentsResponse(BaseModel):
    agents: list[AgentView]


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
    """What the status rules and currentTask need from a session's own rows."""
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
    ERROR / DISPATCHING answer from the row alone: get_own_messages has no
    limit, so statuses that need no tail stay cheap.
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
        tail = _read_tail(await db.get_own_messages(session.id))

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
