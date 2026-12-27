import asyncio
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel
from app.adapters.base import StreamEvent, StreamEventType
from app.db.interface import IAgentDatabase
from app.db.deps import get_db
from app.models.domain import Session, SessionStatus, MessageRole, AgentTemplate, AgentType
from app.auth import is_websocket_authenticated
from app.adapters.registry import AdapterRegistry, get_registry
from app.core.session_config import (
    ensure_session_config, session_config_path, write_session_config,
)
from app.plugins import session_settings
from app.plugins.events import PluginEvent
from app.plugins.host import PluginHost, SessionPluginInfo, get_plugin_host
from app.core.session_share import read_share, write_share
from app.core.session_prompt import effective_system_prompt, replace_runtime_working_dir
from app.core.session_runtime import build_runner, get_or_rehydrate, merged_runtime_config
from app.core.branch_join import is_branch_summary, joined_result_for, joined_turn_rows
from app.core import dispatching
from app.core.compressed import COMPRESSED_BY, DELETED_BY, is_completed_mark, is_summary
from app.core.borrowed import BORROWED_FROM, aware, is_borrowed
from app.core.edited import EDIT_FROM, EDITED_TO, NotEditable, replacement
from app.core.workspace import (
    copy_workspace,
    create_git_worktree,
    target_dir_for_session,
    worktree_root,
)
from app.adapters.tools.permissions import explain_tool_permission, validate_tool_permissions_config
from app.core.session_config_validation import SessionConfigError, check_session_config
from app.core.attachments import AttachmentError, normalize_turn_images
from app.adapters.model_params import validate_api_format, validate_model_params
from app.adapters.cagent_agent import validate_turn_overrides

logger = logging.getLogger("augentia.sessions")
router = APIRouter(prefix="/sessions", tags=["sessions"])


class CreateMode(str, Enum):
    USE_EXISTING_DIRECTORY = "use_existing_directory"
    DUPLICATE_BY_COPY = "duplicate_by_copy"
    GIT_WORKTREE = "git_worktree"


class CreateSessionRequest(BaseModel):
    agent_id: str
    # Optional friendly label. When omitted, the DB seeds one from the agent
    # name + creation time. Spawned sub-sessions pass their task description here.
    title: str | None = None
    # Directory selected by the user. For use_existing_directory it becomes the
    # final working directory. For copy/worktree modes it is the source used to
    # create a new final working directory under AUGENTIA_WORKTREE_ROOT.
    source_dir: str | None = None
    create_mode: CreateMode = CreateMode.USE_EXISTING_DIRECTORY
    # Session that is spawning this one (the caller's own session id). Recorded
    # on the new Session and exported to child processes as PARENT_SESSION_ID so
    # the child can report results back to its parent.
    parent_session_id: str | None = None
    # Additional system prompt content appended to the agent's base system_prompt.
    # Applied before additional_prompt_path.
    additional_prompt: str | None = None
    # Path to a file containing additional system prompt content. The file is
    # read and appended to the agent's base system_prompt (after additional_prompt).
    additional_prompt_path: str | None = None


class UpdateSessionRequest(BaseModel):
    title: str


class UpdateSessionModelRequest(BaseModel):
    # null (or a blank string) uses the agent's openai_model again.
    model: str | None = None
    # Chat Completions parameters for this session (temperature,
    # reasoning_effort, extra_body, ...), replacing the agent's
    # config.model_params as a whole; null uses the agent's again.
    model_params: dict | None = None
    # "chat" / "responses" for this session; null uses the agent's
    # openai_api_format again.
    api_format: str | None = None


class UpdateSystemPromptRequest(BaseModel):
    # Full replacement for the session's effective system prompt (the agent's
    # base prompt, additional prompts and runtime context are NOT re-applied).
    system_prompt: str


class UpdateWorkingDirRequest(BaseModel):
    working_dir: str
    # Also rewrite the "- Current working directory: ..." line of the runtime
    # context block in the session's system prompt (saved as a new version).
    update_prompt: bool = True


class UpdateSessionConfigRequest(BaseModel):
    config: dict


class UpdateSessionPluginRequest(BaseModel):
    # Omitted keys are left as they are.
    enabled: bool | None = None
    # Replaces the plugin's session config as a whole (secrets sent back
    # masked keep their stored value).
    config: dict | None = None


class TestToolPermissionRequest(BaseModel):
    tool: str
    path: str | None = None
    args: dict | None = None


class PostMessageRequest(BaseModel):
    content: str = ""
    from_session_id: str | None = None
    # Image references from POST /attachments: "att:<sha256>" strings or
    # {"ref", "detail"} objects. Only agents with config.vision.
    images: list[str | dict] | None = None
    # Settings for this turn only, over the session/agent config: max_steps,
    # step_reminder_at, step_reminder, tool_limit_at, tool_limit_message
    # (null for step_reminder_at / tool_limit_at turns it off this turn).
    turn_overrides: dict | None = None
    # false: only add the message to the history, as context; no turn runs
    # and nothing replies (see _inject_context). turn_overrides is ignored.
    reply: bool = True
    # How to reach a session whose turn is running right now:
    #   "auto"   — a console message (no from_session_id) is handed to the
    #              running turn for its next model step when it can take it
    #              (RUNNING, not waiting for a person, not compressing);
    #              anything else, or a turn that cannot take it, is queued
    #              as the next turn.
    #   "inject" — ask for the running turn; queued if it cannot take it.
    #   "queue"  — always the next turn (the behavior before this field).
    mode: Literal["auto", "inject", "queue"] = "auto"
    # The client's own id for this message, echoed on the receipt and on the
    # USER frame, so a console can match what it sent to the saved row.
    client_id: str | None = None


class CompressRequest(BaseModel):
    # Compress only the turns from this time on (timezone-aware ISO 8601;
    # a naive value is read as UTC). Earlier history stays as it is.
    since: datetime | None = None
    # Shorthand for since = now - hours. Mutually exclusive with since.
    hours: float | None = None
    # Replaces the summarizer instruction for this compression.
    instruction: str | None = None
    # With since: stop at the last turn that ended before this time; later
    # turns stay, and the summary row is placed right after what it covers
    # (before them). For summarizing a past day after the next one started.
    until: datetime | None = None
    # Compress exactly the messages from_message_id..through_message_id (a
    # multi-select). They must be whole completed turns: the first message of
    # a turn through the last one of a turn; otherwise nothing is compressed
    # and the result says why. Excludes since / hours / until.
    from_message_id: str | None = None
    through_message_id: str | None = None
    # Compress the completed turns after the last range_summary into one new
    # range_summary, leaving earlier summaries in place (the incremental mode
    # the threshold uses). Excludes since / hours / until and the span.
    # True: after the last range_summary of any kind. A non-empty string
    # (e.g. "daily"): after the last range_summary whose summary_kind is it,
    # so lower-tier summaries (hourly) can be folded into a higher one.
    after_last_summary: bool | str = False
    # Label for the range_summary this call writes (metadata.summary_kind);
    # with after_last_summary="daily" the default is "daily". Blank -> 422.
    summary_kind: str | None = None


class RetryMessageRequest(BaseModel):
    content: str = ""
    # None keeps the edited message's original images; [] drops them.
    images: list[str | dict] | None = None
    # As PostMessageRequest.turn_overrides; not carried over from the edited
    # message.
    turn_overrides: dict | None = None


class DeriveSessionRequest(BaseModel):
    title: str | None = None
    # The branch's own model / model_params / api_format, as in
    # PUT /sessions/{id}/model. Each field independently: omitted keeps the
    # source's value, null (or a blank model) uses the agent's, a value sets it.
    model: str | None = None
    model_params: dict | None = None
    api_format: str | None = None


class DispatchModeRequest(BaseModel):
    enabled: bool


class ForkDispatchRequest(BaseModel):
    # One branch per message, each running that message as its turn.
    messages: list[str]
    # Optional titles, one per message (default: "<title> · 并行 i").
    titles: list[str] | None = None
    # As PostMessageRequest.turn_overrides, applied to every branch's turn.
    turn_overrides: dict | None = None


async def _turn_images(db: IAgentDatabase, session: Session, images) -> list[dict]:
    """Validate a turn's images against the session's agent; AttachmentError on rejection."""
    if not images:
        return []
    agent = await db.get_agent(session.agent_id)
    return normalize_turn_images(agent, images)


def _turn_overrides(overrides) -> dict:
    """Validate a turn's overrides; 400 on rejection."""
    if overrides is None:
        return {}
    try:
        return validate_turn_overrides(overrides)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


async def _create_derived_session(
    source: Session,
    db: IAgentDatabase,
    registry: AdapterRegistry,
    *,
    title: str | None,
    cutoff: datetime | None = None,
    branched_from_message_id: str | None = None,
    join_into: bool = False,
    model_override: tuple[str | None, dict | None, str | None] | None = None,
) -> Session:
    """A session continuing `source`'s history.

    With a cutoff (diverge) the branch copies nothing: it borrows the source's
    rows created before the cutoff, as they are now (see app.core.borrowed).
    Without one (sub-sessions that only share settings) it starts empty.
    model_override: (model, model_params, api_format) for the branch instead
    of the source's (see _derive_model).
    """
    model, model_params, api_format = model_override or (
        source.model, source.model_params, source.api_format)
    agent = await db.get_agent(source.agent_id)
    if agent.agent_type != AgentType.TOOL_USE:
        raise HTTPException(status_code=409, detail="derived sessions currently support only tool_use sessions")
    target = await db.create_session(
        source.agent_id,
        working_dir=source.working_dir,
        title=title,
        # A branch is not a sub-agent: it records where it came from instead
        # of a parent (list_subagents and the Sub-agents panel only follow
        # parent_session_id).
        branched_from_session_id=source.id,
        branched_from_message_id=branched_from_message_id,
        branched_cutoff_at=cutoff,
        # fork-dispatch: append the branch's first turn back to the source.
        join_into_session_id=source.id if join_into else None,
        additional_prompt=source.additional_prompt,
        additional_prompt_path=source.additional_prompt_path,
        # Versions are immutable, so the branch shares the source's current
        # one; editing the branch's prompt later chains a version of its own.
        system_prompt_id=source.system_prompt_id,
        # The source's model unless the request picked one; the branch can
        # change it on its own later.
        model=model,
        model_params=model_params,
        api_format=api_format,
    )
    try:
        await build_runner(target, agent, db, registry)
        await db.update_session_status(target.id, SessionStatus.WAITING_USER)
        created = await db.get_session(target.id)
        await _session_created(created)
        return created
    except Exception:
        await registry.remove(target.id)
        await db.soft_delete_session(target.id)
        raise


def _derive_model(body: DeriveSessionRequest,
                  source: Session) -> tuple[str | None, dict | None, str | None]:
    """The branch's (model, model_params, api_format): the source's for fields
    the request omitted, else the request's (null: the agent's); 400 on bad
    values."""
    sent = body.model_fields_set
    model = source.model
    if "model" in sent:
        model = (body.model.strip() if body.model is not None else None) or None
    params = source.model_params
    if "model_params" in sent:
        try:
            params = (validate_model_params(body.model_params)
                      if body.model_params is not None else None)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    api_format = source.api_format
    if "api_format" in sent:
        try:
            api_format = validate_api_format(body.api_format)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    return model, params, api_format


@router.post("", response_model=Session, status_code=201)
async def create_session(
    body: CreateSessionRequest,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
):
    logger.info(
        "create_session agent=%s source_dir=%s create_mode=%s parent=%s",
        body.agent_id, body.source_dir, body.create_mode, body.parent_session_id,
    )
    try:
        agent = await db.get_agent(body.agent_id)
    except KeyError as e:
        logger.warning("create_session: agent not found: %s", body.agent_id)
        raise HTTPException(status_code=404, detail=str(e))

    if body.parent_session_id is not None:
        try:
            await db.get_session(body.parent_session_id)
        except KeyError:
            logger.warning("create_session: parent session not found: %s", body.parent_session_id)
            raise HTTPException(
                status_code=404,
                detail=f"parent_session_id '{body.parent_session_id}' not found",
            )

    session_id = str(uuid.uuid4())

    source: Path | None = None
    if body.source_dir:
        source = Path(body.source_dir).expanduser().resolve()
        if not source.is_dir():
            raise HTTPException(status_code=400, detail=f"source_dir does not exist: {source}")

    if body.create_mode == CreateMode.USE_EXISTING_DIRECTORY:
        working_dir = str(source) if source else None
    elif body.create_mode in (CreateMode.DUPLICATE_BY_COPY, CreateMode.GIT_WORKTREE):
        if source is None:
            raise HTTPException(
                status_code=400,
                detail="source_dir is required for copy/worktree modes",
            )
        target = target_dir_for_session(worktree_root(), source, session_id)
        if body.create_mode == CreateMode.DUPLICATE_BY_COPY:
            copy_workspace(source, target)
        else:
            create_git_worktree(source, target)
            logger.info("created git worktree from %s -> %s", source, target)
        working_dir = str(target.resolve())
    else:
        raise HTTPException(status_code=400, detail=f"unsupported create_mode: {body.create_mode}")

    session = await db.create_session(
        body.agent_id,
        working_dir=working_dir,
        session_id=session_id,
        title=body.title,
        parent_session_id=body.parent_session_id,
        additional_prompt=body.additional_prompt,
        additional_prompt_path=body.additional_prompt_path,
    )
    logger.debug("session created id=%s status=%s", session.id, session.status)

    try:
        await build_runner(
            session, agent, db, registry,
            additional_prompt=body.additional_prompt,
            additional_prompt_path=body.additional_prompt_path,
        )
    except (ValueError, RuntimeError) as e:
        logger.exception("adapter start failed for session=%s", session.id)
        await db.update_session_status(session.id, SessionStatus.ERROR)
        raise HTTPException(status_code=500, detail=str(e))
    logger.info("registered runner for session=%s type=%s", session.id, agent.agent_type)

    # The adapter is now live, but no turn is running until a user message is
    # submitted. Mark the session as waiting for user input rather than RUNNING
    # so status consistently means turn execution state, not adapter liveness.
    await db.update_session_status(session.id, SessionStatus.WAITING_USER)
    session = await db.get_session(session.id)
    await _session_created(session)
    return session


async def _session_created(session: Session) -> None:
    host = get_plugin_host()
    # Agent plugin defaults were copied into the new session's config.
    await host.sync_session_services(session.id)
    await host.event_bus.publish(PluginEvent(type="session.created", data=session.model_dump(mode="json")))


@router.get("", response_model=list[Session],
            response_model_exclude={"__all__": {"system_prompt_snapshot"}})
async def list_sessions(db: IAgentDatabase = Depends(get_db)):
    # status is DISPATCHING while fork-dispatch results are pending (see
    # app.core.dispatching); pending_joins says how many.
    # The list leaves out system_prompt_snapshot (thousands of characters per
    # session, almost all of the payload, and read by no list consumer); it
    # stays on GET /sessions/{id}. system_prompt_id is still listed.
    return await dispatching.view_all(db, await db.list_session_summaries())


class CloseBeforeRequest(BaseModel):
    # Sessions whose last activity (last_message_at, else created_at) is
    # strictly before this are closed. Must carry a timezone.
    before: datetime
    # Only the fork-dispatch branches of this session (join_into_session_id);
    # the session itself is never closed by this filter. Unset: all sessions.
    join_into_session_id: str | None = None
    # Default true: report what would be closed and change nothing.
    dry_run: bool = True


# How many closed / skipped ids a response lists (the counts are complete).
_CLOSE_BEFORE_SAMPLE = 20

# Why a session that matches the time is not closed, in the order checked.
_SKIP_BUSY = "busy"                  # a turn running / queued, compressing, awaiting a tool confirm
_SKIP_WATCHED = "watched"            # a client has its websocket open
_SKIP_DISPATCHING = "dispatching"    # dispatch mode on, or branch results still to be joined
_BUSY_STATUSES = (SessionStatus.RUNNING, SessionStatus.WAITING_CONFIRM, SessionStatus.COMPRESSING)


def _last_activity(session: Session) -> datetime:
    return aware(session.last_message_at or session.created_at)


def _close_skip_reason(session: Session, registry: AdapterRegistry, pending: dict[str, int]) -> str | None:
    """Why `session` must not be closed now (None: it may be)."""
    try:
        runner = registry.get(session.id)
    except KeyError:
        runner = None
    if session.status in _BUSY_STATUSES or (runner is not None and runner.is_busy):
        return _SKIP_BUSY
    if runner is not None and runner.has_subscribers:
        return _SKIP_WATCHED
    if session.dispatch_mode or pending.get(session.id):
        return _SKIP_DISPATCHING
    return None


@router.post("/close-before")
async def close_sessions_before(
    body: CloseBeforeRequest,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
):
    """Close (soft-delete) every session whose last activity is before `before`.

    With join_into_session_id, only that session's fork-dispatch branches
    (the ones whose results join back into it); the session itself stays.
    404 if it does not exist or is deleted, so a mistyped id is not mistaken
    for "nothing to close".

    Each one goes through the same steps as DELETE /sessions/{id}: runner
    stopped, an unjoined branch joined, plugins told. Rows are kept, so
    branches that borrow from a closed session and joined results that
    expand into one keep working.

    Skipped, and counted by reason: sessions busy in a turn, sessions a
    client is watching, and sessions in dispatch mode or with branch results
    still to come back (closing those would cut the join short).

    The whole batch shares one deleted_at (returned), so it can be found
    afterwards. dry_run (the default) closes nothing and reports the same
    counts the real call would.
    """
    before = body.before
    if before.tzinfo is None:
        raise HTTPException(status_code=400, detail="before must include a timezone (e.g. 2026-11-01T00:00:00+08:00)")
    now = datetime.now(timezone.utc)
    if before > now:
        raise HTTPException(status_code=400, detail="before must not be in the future")
    target = body.join_into_session_id
    if target is not None:
        try:
            await db.get_session(target)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Session '{target}' not found")

    sessions = [s for s in await db.list_session_summaries()
                if _last_activity(s) < before
                and (target is None or s.join_into_session_id == target)]
    pending = await db.pending_joins()
    to_close: list[Session] = []
    skipped: dict[str, list[str]] = {}
    for session in sessions:
        reason = _close_skip_reason(session, registry, pending)
        if reason is None:
            to_close.append(session)
        else:
            skipped.setdefault(reason, []).append(session.id)

    result = {
        "before": before,
        "join_into_session_id": target,
        "dry_run": body.dry_run,
        "matched": len(sessions),
        "closed": 0,
        "would_close": len(to_close),
        "skipped": {reason: len(ids) for reason, ids in skipped.items()},
        "skipped_sample": {reason: ids[:_CLOSE_BEFORE_SAMPLE] for reason, ids in skipped.items()},
        "sample": [s.id for s in to_close[:_CLOSE_BEFORE_SAMPLE]],
        "deleted_at": None,
        "failed": [],
    }
    if body.dry_run:
        logger.info("close-before dry run before=%s join_into=%s matched=%d would_close=%d skipped=%s",
                    before.isoformat(), target, len(sessions), len(to_close), result["skipped"])
        return result

    # An unjoined branch is joined as it closes, which rehydrates its join
    # target (get_or_rehydrate in join_branch). That target is never in this
    # batch: a session with branch results pending is skipped above. So no
    # session is woken here only to be closed a moment later.
    stamp = now
    closed = 0
    failed: list[dict] = []
    for session in to_close:
        try:
            await _close_session(session, db, registry, at=stamp)
            closed += 1
        except KeyError:
            # Deleted by someone else since it was listed: already closed.
            pass
        except Exception as e:
            logger.exception("close-before failed session=%s", session.id)
            failed.append({"session_id": session.id, "error": str(e)})
        # Yield between sessions so a large batch doesn't starve turns and
        # websockets running on the same loop.
        await asyncio.sleep(0)
    result.update(closed=closed, deleted_at=stamp, failed=failed)
    logger.warning("close-before before=%s join_into=%s closed=%d failed=%d skipped=%s deleted_at=%s",
                   before.isoformat(), target, closed, len(failed), result["skipped"], stamp.isoformat())
    return result


@router.get("/{session_id}", response_model=Session)
async def get_session(session_id: str, db: IAgentDatabase = Depends(get_db),
                      registry: AdapterRegistry = Depends(get_registry)):
    try:
        return with_queued_turns(
            registry, await dispatching.view(db, await db.get_session(session_id)))
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.patch("/{session_id}", response_model=Session)
async def rename_session(
    session_id: str,
    body: UpdateSessionRequest,
    db: IAgentDatabase = Depends(get_db),
):
    title = body.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="title must not be empty")
    try:
        return await db.update_session_title(session_id, title)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/{session_id}/model")
async def get_session_model(
    session_id: str,
    db: IAgentDatabase = Depends(get_db),
):
    """The session's model override and what the next turn will use.

    model / model_params / api_format are the session's own values (null:
    none set); effective_* resolve them against the agent (openai_model,
    config.model_params, openai_api_format) the way the engine does.
    """
    try:
        session = await db.get_session(session_id)
        agent = await db.get_agent(session.agent_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return _model_view(session, agent)


def _model_view(session: Session, agent) -> dict:
    agent_params = (agent.config or {}).get("model_params") or {}
    return {
        "model": session.model,
        "model_params": session.model_params,
        "agent_model": agent.openai_model,
        "agent_model_params": agent_params,
        "effective_model": session.model or agent.openai_model,
        "effective_model_params": (
            session.model_params if session.model_params is not None else agent_params),
        "api_format": session.api_format,
        "agent_api_format": agent.openai_api_format,
        "effective_api_format": session.api_format or agent.openai_api_format,
    }


@router.put("/{session_id}/model")
async def update_session_model(
    session_id: str,
    body: UpdateSessionModelRequest,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
):
    """Give this session its own model / model_params / api_format (null: the agent's).

    All fields are set together, so send the current value of the ones you
    keep. Allowed between turns only (409 while running or awaiting a tool
    confirm). A live runner is rebuilt so the next turn uses the new model;
    history is kept. Each reply records the model that answered in
    metadata.response.model.
    """
    model = body.model.strip() if body.model is not None else None
    model = model or None
    try:
        params = (validate_model_params(body.model_params)
                  if body.model_params is not None else None)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        api_format = validate_api_format(body.api_format)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        session = await db.get_session(session_id)
        agent = await db.get_agent(session.agent_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    try:
        runner = registry.get(session_id)
    except KeyError:
        runner = None
    if (runner is not None and runner.is_busy) or session.status in (
        SessionStatus.RUNNING, SessionStatus.WAITING_CONFIRM, SessionStatus.COMPRESSING,
    ):
        raise HTTPException(
            status_code=409,
            detail="session is running; change the model after the turn finishes",
        )
    session = await db.update_session_model(session_id, model, params, api_format)
    if runner is not None:
        await registry.remove(session_id)
        await get_or_rehydrate(session, db, registry)
    logger.info("model changed session=%s model=%s params=%s api_format=%s",
                session_id, model, params, api_format)
    return {"session": (await db.get_session(session_id)).model_dump(mode="json"),
            **_model_view(session, agent)}


class SetSessionParentRequest(BaseModel):
    # None detaches the session (it becomes top-level), the same as DELETE.
    parent_session_id: str | None = None


@router.put("/{session_id}/parent", response_model=Session)
async def set_parent(
    session_id: str,
    body: SetSessionParentRequest,
    db: IAgentDatabase = Depends(get_db),
):
    """Make the session a child of parent_session_id, or top-level when None.

    Only the link changes: both sessions, their history, working directories
    and system prompt snapshots are untouched. The parent's list_subagents
    shows the session from now on (or stops showing it, when detached).

    Setting the parent a session already has is a no-op. Refused with 400
    when a session would become its own parent, or when the new parent is
    one of the session's own descendants — that would make a cycle, and
    every walk up the parent chain (list_subagents, the handover checks,
    the UI tree) would loop.
    """
    try:
        session = await db.get_session(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))

    new_parent_id = body.parent_session_id
    if new_parent_id is None:
        if session.parent_session_id is None:
            return session
        logger.info("detach parent session=%s parent=%s", session_id, session.parent_session_id)
        return await db.update_session_parent(session_id, None)

    if new_parent_id == session_id:
        raise HTTPException(status_code=400, detail="session cannot be its own parent")
    try:
        parent = await db.get_session(new_parent_id)
    except KeyError:
        raise HTTPException(
            status_code=404,
            detail=f"parent_session_id '{new_parent_id}' not found",
        )

    # Walk up from the new parent. Meeting session_id means that parent is
    # one of the session's own descendants, so linking under it closes a
    # loop. visited guards against a cycle already in the table; a deleted
    # ancestor (KeyError) simply ends the walk — nothing above it can be
    # the session, or it would have been reached before the deletion.
    visited: set[str] = set()
    ancestor = parent
    while ancestor is not None:
        if ancestor.id == session_id:
            raise HTTPException(
                status_code=400,
                detail="cannot set parent_session_id: would create a cycle",
            )
        if ancestor.id in visited or ancestor.parent_session_id is None:
            break
        visited.add(ancestor.id)
        try:
            ancestor = await db.get_session(ancestor.parent_session_id)
        except KeyError:
            break

    if session.parent_session_id == new_parent_id:
        return session
    logger.info("set parent session=%s parent=%s", session_id, new_parent_id)
    return await db.update_session_parent(session_id, new_parent_id)


@router.delete("/{session_id}/parent", response_model=Session)
async def unlink_parent(
    session_id: str,
    db: IAgentDatabase = Depends(get_db),
):
    """Detach the session from its parent; it becomes a top-level session.

    Only the link is cleared: both sessions, their history and working
    directories are untouched, and the parent's list_subagents no longer
    shows it. Unlinking a session without a parent is a no-op.
    """
    try:
        session = await db.get_session(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    if session.parent_session_id is None:
        return session
    logger.info("unlink parent session=%s parent=%s", session_id, session.parent_session_id)
    return await db.update_session_parent(session_id, None)


@router.get("/{session_id}/system-prompt")
async def get_session_system_prompt(
    session_id: str,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
):
    try:
        session = await db.get_session(session_id)
        agent = await db.get_agent(session.agent_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    try:
        runner = registry.get(session_id)
    except KeyError:
        runner = None
    if runner is not None:
        prompt = runner.current_system_prompt()
        if prompt is not None:
            return {"system_prompt": prompt, "source": "live_adapter"}
    if session.system_prompt_snapshot:
        return {"system_prompt": session.system_prompt_snapshot, "source": "snapshot"}
    try:
        prompt = effective_system_prompt(
            agent,
            session,
            session.additional_prompt,
            session.additional_prompt_path,
        )
    except ValueError as e:
        raise HTTPException(status_code=500, detail=str(e))
    try:
        await db.update_session_system_prompt_snapshot(session.id, prompt)
    except KeyError:
        pass
    return {"system_prompt": prompt, "source": "recomputed"}


@router.put("/{session_id}/system-prompt")
async def update_session_system_prompt(
    session_id: str,
    body: UpdateSystemPromptRequest,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
):
    """Replace the system prompt of an existing session.

    The new prompt is persisted as the session's system_prompt_snapshot and,
    when a runner is live, swapped into its adapter so the next model request
    uses it. History is untouched (system prompts aren't stored as messages).
    Rejected with 409 while a turn is running or awaiting tool confirmation.
    """
    prompt = body.system_prompt
    if not prompt.strip():
        raise HTTPException(status_code=400, detail="system_prompt must not be empty")
    try:
        session = await db.get_session(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    try:
        runner = registry.get(session_id)
    except KeyError:
        runner = None
    if (runner is not None and runner.is_busy) or session.status in (
        SessionStatus.RUNNING, SessionStatus.WAITING_CONFIRM, SessionStatus.COMPRESSING,
    ):
        raise HTTPException(
            status_code=409,
            detail="session is running; update the system prompt after the turn finishes",
        )
    try:
        updated = await db.update_session_system_prompt_snapshot(session_id, prompt)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    applied = "persisted"
    if runner is not None:
        try:
            await runner.set_system_prompt(prompt, updated.system_prompt_id)
            applied = "live_adapter"
        except NotImplementedError:
            # Adapter can't swap in place: drop the runner so the next message
            # or WS connect rehydrates it from the new snapshot.
            await registry.remove(session_id)
            applied = "runner_restarted"
    logger.info("system prompt updated session=%s applied=%s len=%d", session_id, applied, len(prompt))
    return {"system_prompt": prompt, "applied": applied, "system_prompt_id": updated.system_prompt_id}


@router.put("/{session_id}/working-dir")
async def update_session_working_dir(
    session_id: str,
    body: UpdateWorkingDirRequest,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
):
    """Point an existing session at another working directory.

    Allowed between turns only (409 while running or awaiting a tool confirm).
    The live runner is rebuilt so the tools pick up the new directory; this
    also drops bash's relayed `cd` state and the node REPL subprocess. History
    is kept. With update_prompt, the runtime-context line naming the old
    directory in the system prompt is rewritten and saved as a new version;
    it's left alone when that exact line isn't there (edited or disabled).
    A copy/worktree directory the backend created for the session is not
    cleaned up when the session moves away from it.
    """
    raw = body.working_dir.strip()
    if not raw:
        raise HTTPException(status_code=400, detail="working_dir must not be empty")
    new_dir = Path(raw).expanduser().resolve()
    if not new_dir.is_dir():
        raise HTTPException(status_code=400, detail=f"working_dir does not exist: {new_dir}")
    try:
        session = await db.get_session(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    try:
        runner = registry.get(session_id)
    except KeyError:
        runner = None
    if (runner is not None and runner.is_busy) or session.status in (
        SessionStatus.RUNNING, SessionStatus.WAITING_CONFIRM, SessionStatus.COMPRESSING,
    ):
        raise HTTPException(
            status_code=409,
            detail="session is running; change the working directory after the turn finishes",
        )

    old_dir = session.working_dir
    prompt_updated = False
    if body.update_prompt and session.system_prompt_snapshot:
        new_prompt = replace_runtime_working_dir(
            session.system_prompt_snapshot, old_dir, str(new_dir))
        if new_prompt is not None and new_prompt != session.system_prompt_snapshot:
            await db.update_session_system_prompt_snapshot(session_id, new_prompt)
            prompt_updated = True
    try:
        session = await db.update_session_working_dir(session_id, str(new_dir))
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    if runner is not None:
        await registry.remove(session_id)
        await get_or_rehydrate(session, db, registry)
    logger.info("working dir changed session=%s %s -> %s prompt_updated=%s",
                session_id, old_dir, new_dir, prompt_updated)
    return {
        "session": (await db.get_session(session_id)).model_dump(mode="json"),
        "prompt_updated": prompt_updated,
    }


@router.get("/{session_id}/system-prompt/history")
async def get_session_system_prompt_history(
    session_id: str,
    db: IAgentDatabase = Depends(get_db),
):
    """Versions of this session's system prompt, newest first.

    Follows previous_id from the current version, so a diverged session also
    lists the versions it shares with its source from before the branch.
    """
    try:
        session = await db.get_session(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    if not session.system_prompt_id:
        return []
    return await db.system_prompt_history(session.system_prompt_id)


@router.get("/{session_id}/config")
async def get_session_config(
    session_id: str,
    db: IAgentDatabase = Depends(get_db),
    host: PluginHost = Depends(get_plugin_host),
):
    try:
        session = await db.get_session(session_id)
        agent = await db.get_agent(session.agent_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    try:
        # Plugin secrets are masked; PUT keeps a masked value as stored.
        return session_settings.mask_config(host, ensure_session_config(session_id, agent.config))
    except ValueError as e:
        raise HTTPException(status_code=500, detail=str(e))


async def _save_session_config(
    session_id: str,
    config: dict,
    stored: dict,
    agent: AgentTemplate,
    registry: AdapterRegistry,
    host: PluginHost,
) -> dict:
    """Validate, write and hot-apply a whole session config; returns it masked.

    `config` is the session's own config (what a save sends), `agent` the
    template it belongs to. The file on disk stays the session's own config,
    but a live adapter is reloaded with the agent's runtime keys merged back
    in (merged_runtime_config): the adapter's config is always the merged
    one, so handing it the bare file would drop every key the session
    inherits from its agent — the template's max_steps would become no step
    limit, its compression thresholds would go back to the defaults.

    Nothing is written until the config is known to be acceptable to a live
    adapter: the config itself is checked, then the merged config that the
    adapter will actually run on. If hot-applying then fails, the file on
    disk is put back exactly as it was and the caller gets a 400, so a
    rejected save never leaves a broken config behind.
    """
    try:
        check_session_config(config)
    except SessionConfigError as e:
        # Every problem at once, so one save fixes them all.
        raise HTTPException(status_code=400, detail={"message": "invalid session config", "errors": e.errors})
    config = dict(config)
    if "plugins" in config:
        try:
            config["plugins"] = session_settings.prepare_for_write(
                host, config["plugins"], session_settings.plugins_section(stored))
        except session_settings.SessionPluginsError as e:
            raise HTTPException(status_code=400, detail={"message": "invalid plugin config", "errors": e.errors})
    # The merged config the adapter will run on, checked before anything is
    # written: a value the agent makes invalid must not reach the disk.
    merged = merged_runtime_config(config, agent)
    try:
        check_session_config(merged)
    except SessionConfigError as e:
        raise HTTPException(status_code=400,
                            detail={"message": "invalid session config", "errors": e.errors})
    try:
        runner = registry.get(session_id)
    except KeyError:
        runner = None
    # Keep the file's exact bytes to restore: `stored` went through
    # ensure_session_config and may differ from what is on disk, and the
    # written config carries plugin secrets that must not be replaced by
    # their masked form.
    path = session_config_path(session_id)
    previous = path.read_bytes() if path.exists() else None
    try:
        write_session_config(session_id, config)
        if runner is not None:
            await runner.reload_config(merged)
        await host.sync_session_services(session_id)
    except (ValueError, SessionConfigError) as e:
        _restore_session_config(path, previous)
        errors = e.errors if isinstance(e, SessionConfigError) else [str(e)]
        raise HTTPException(status_code=400,
                            detail={"message": "invalid session config", "errors": errors})
    except Exception:
        _restore_session_config(path, previous)
        raise
    return session_settings.mask_config(host, config)


def _restore_session_config(path: Path, previous: bytes | None) -> None:
    """Put the session config file back: the old bytes, or nothing if the save
    created it."""
    if previous is None:
        path.unlink(missing_ok=True)
    else:
        path.write_bytes(previous)


@router.put("/{session_id}/config")
async def update_session_config(
    session_id: str,
    body: UpdateSessionConfigRequest,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
    host: PluginHost = Depends(get_plugin_host),
):
    try:
        session = await db.get_session(session_id)
        agent = await db.get_agent(session.agent_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    stored = ensure_session_config(session_id, agent.config)
    return await _save_session_config(session_id, body.config, stored, agent, registry, host)


@router.get("/{session_id}/plugins", response_model=list[SessionPluginInfo], response_model_by_alias=True)
async def get_session_plugins(
    session_id: str,
    db: IAgentDatabase = Depends(get_db),
    host: PluginHost = Depends(get_plugin_host),
):
    """Plugins configurable for this session, with effective (masked) config."""
    try:
        session = await db.get_session(session_id)
        agent = await db.get_agent(session.agent_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return host.session_plugins(ensure_session_config(session_id, agent.config), session_id)


@router.put("/{session_id}/plugins/{plugin_id}", response_model=SessionPluginInfo, response_model_by_alias=True)
async def update_session_plugin(
    session_id: str,
    plugin_id: str,
    body: UpdateSessionPluginRequest,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
    host: PluginHost = Depends(get_plugin_host),
):
    """Change one plugin's entry without touching the rest of the session config."""
    try:
        session = await db.get_session(session_id)
        agent = await db.get_agent(session.agent_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    if host.manifest_of(plugin_id) is None:
        raise HTTPException(status_code=404, detail=f"Plugin '{plugin_id}' not found or has an invalid manifest")
    stored = ensure_session_config(session_id, agent.config)
    plugins = dict(session_settings.plugins_section(stored))
    old_entry = plugins.get(plugin_id)
    old_enabled, old_rest = session_settings.split_entry(old_entry)
    entry: dict = dict(old_rest if body.config is None else body.config)
    enabled = body.enabled if body.enabled is not None else old_enabled
    if enabled is not None:
        entry[session_settings.ENABLED_KEY] = enabled
    plugins[plugin_id] = entry
    saved = await _save_session_config(session_id, {**stored, "plugins": plugins}, stored, agent, registry, host)
    view = next((p for p in host.session_plugins(saved, session_id) if p.id == plugin_id), None)
    if view is None:  # pragma: no cover — the entry we just wrote makes it relevant
        raise HTTPException(status_code=500, detail="plugin vanished after save")
    return view


@router.post("/{session_id}/tool-permissions/test")
async def test_tool_permission(
    session_id: str,
    body: TestToolPermissionRequest,
    db: IAgentDatabase = Depends(get_db),
):
    try:
        session = await db.get_session(session_id)
        agent = await db.get_agent(session.agent_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    config = ensure_session_config(session_id, agent.config)
    args = dict(body.args or {})
    if body.path is not None:
        args.setdefault("file_path", body.path)
    explanation = explain_tool_permission(body.tool, args, session.working_dir, config)
    if explanation is None:
        return {
            "action": "ask",
            "reason": "tool is not covered by tool_permissions; using legacy approval policy",
            "rule_id": None,
            "resolved_path": None,
        }
    return {
        "action": explanation.action,
        "reason": explanation.reason,
        "rule_id": explanation.rule_id,
        "resolved_path": explanation.resolved_path,
    }


class UpdateShareRequest(BaseModel):
    enabled: bool


@router.get("/{session_id}/share")
async def get_session_share(session_id: str, db: IAgentDatabase = Depends(get_db)):
    try:
        await db.get_session(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return read_share(session_id)


@router.put("/{session_id}/share")
async def update_session_share(
    session_id: str,
    body: UpdateShareRequest,
    db: IAgentDatabase = Depends(get_db),
):
    """Turn the public read-only /share/{id} view of this session on or off."""
    try:
        await db.get_session(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    logger.info("session share id=%s enabled=%s", session_id, body.enabled)
    return write_share(session_id, body.enabled)


@router.get("/{session_id}/messages")
async def get_messages(
    session_id: str,
    include_compression: bool = False,
    include_deleted: bool = False,
    db: IAgentDatabase = Depends(get_db),
):
    """The transcript; include_deleted adds rows removed with the delete button.

    Only those (metadata.deleted_by == "user"): rows a rewrite discarded stay
    out, and rows a summary replaced (metadata.compressed_by) are reached by
    expanding their summary.
    """
    try:
        messages = await db.get_messages(session_id, include_deleted=include_deleted)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    if include_deleted:
        messages = live_or_user_deleted(messages)
    return transcript_messages(messages, include_compression=include_compression)


def live_or_user_deleted(messages: list) -> list:
    """Drop soft-deleted rows, except those removed with the delete button."""
    return [m for m in messages
            if m.deleted_at is None or (m.metadata or {}).get(DELETED_BY) == "user"]


def transcript_messages(messages: list, *, include_compression: bool) -> list:
    """The client-facing transcript (also served by the public share view).

    Framework marks (turn_end / compression_started) are internal bookkeeping
    for the CAgent engine loop. compression_completed marks are whole-history
    summaries and are kept when include_compression is set. Rows a summary
    replaced are soft-deleted (metadata.compressed_by), so they never appear
    here; clients fetch them per summary from .../compressed.
    """
    return [
        m for m in messages
        if m.role != MessageRole.MARK or (include_compression and is_completed_mark(m))
    ]


async def compressed_messages(db: IAgentDatabase, session_id: str, summary_id: str) -> list:
    """Rows the summary `summary_id` replaced, in order (raises KeyError)."""
    rows = await db.get_messages(session_id, include_deleted=True)
    joined = next((m for m in rows if m.id == summary_id and is_branch_summary(m)), None)
    if joined is not None:
        # A fork-dispatch result: the branch's turn, read from the branch.
        return transcript_messages(await joined_turn_rows(db, joined), include_compression=True)
    if not any(m.id == summary_id and is_summary(m) for m in rows):
        raise KeyError(f"Summary '{summary_id}' not found")
    # Once, outside the comprehension: `in covered_by_ids(...)` in the `if`
    # would recompute the whole set for every row.
    covered = covered_by_ids(rows, summary_id)
    return transcript_messages(
        [m for m in rows if (m.metadata or {}).get(COMPRESSED_BY) in covered],
        include_compression=True,
    )


def covered_by_ids(rows: list, summary_id: str) -> set[str]:
    """Every summary id whose rows count as covered by `summary_id`, so that
    expanding it shows all the originals.

    Its own edit chain first: the rows the first version of an edited summary
    replaced name that first id in compressed_by (app.core.edited), while rows
    a later version replaced name that later version, so every id on the chain
    (edit_from back to the first, edited_to forward to the newest) is kept.

    Then, transitively, the edit chains of the summaries this one folded in:
    a range summary can replace an earlier summary row (a merged range), and
    the rows that earlier summary replaced still name it, not the new one.
    Without this, expanding the merged summary would show only what it
    replaced directly and drop everything the folded summary had covered.
    Ids are matched against all rows, deleted ones included.
    """
    by_id = {m.id: m for m in rows}
    # Index once: which summary rows each summary id has under it. Looking
    # these up per chain member (instead of scanning `rows` again) is what
    # keeps this linear on a session with tens of thousands of rows.
    summaries_under: dict[str, list[str]] = {}
    for m in rows:
        owner = (m.metadata or {}).get(COMPRESSED_BY)
        if owner and is_summary(m):
            summaries_under.setdefault(owner, []).append(m.id)
    covered: set[str] = set()
    pending = [summary_id]
    while pending:
        current = pending.pop()
        if current in covered:
            continue
        covered.add(current)
        chain = [current]
        # Walk edit_from back to the first version and edited_to forward to
        # the newest; the loop guard on `covered` keeps a malformed chain
        # (a cycle) from spinning.
        for step in (EDIT_FROM, EDITED_TO):
            walker = current
            while True:
                row = by_id.get(walker)
                nxt = (row.metadata or {}).get(step) if row is not None else None
                if not nxt or nxt in covered or nxt in chain:
                    break
                chain.append(nxt)
                walker = nxt
        covered.update(chain)
        # Summaries this one (or any version of it) replaced directly.
        for summary in chain:
            pending.extend(summaries_under.get(summary, ()))
    return covered


async def locate_message(db: IAgentDatabase, session_id: str, message_id: str) -> dict:
    """Where `message_id` sits in the session's transcript (KeyError if it
    isn't shown there), for links to one message.

    expand: summary ids to expand, outermost first, so the row becomes
    visible (a compressed original lives under its summary, which may itself
    be compressed). role lets the page reveal tool rows it may be hiding.
    deleted: the row, or the summary it ends up under, was removed with the
    delete button, so it only shows with include_deleted. Framework marks
    and rows a rewrite discarded are not shown. A row of a fork-dispatch
    branch is found too when a joined result here shows it (looked up by id,
    so only that branch is read): expand then ends with that result.
    """
    rows = {m.id: m for m in await db.get_messages(session_id, include_deleted=True)}
    current = rows.get(message_id)
    expand: list[str] = []
    if current is None:
        joined = await joined_result_for(db, list(rows.values()), message_id)
        if joined is None:
            raise KeyError(message_id)
        target = await db.get_message(message_id)
        if target.role == MessageRole.MARK:
            raise KeyError(message_id)
        expand.append(joined.id)
        current = joined
        role = target.role
    elif current.role == MessageRole.MARK and not is_completed_mark(current):
        raise KeyError(message_id)
    else:
        role = current.role
    deleted = False
    followed: set[str] = set()
    while current.deleted_at is not None:
        metadata = current.metadata or {}
        if metadata.get(DELETED_BY) == "user":
            deleted = True
            break
        edited_to = metadata.get(EDITED_TO)
        if edited_to:
            # Replaced by an edit (app.core.edited): the current version
            # stands where it was, so link to (or expand) that one instead.
            if edited_to not in rows or edited_to in followed:
                raise KeyError(message_id)
            followed.add(edited_to)
            if current.id == message_id:
                message_id = edited_to
            elif expand and expand[-1] == current.id:
                # The summary this row was found under was itself edited. The
                # edited copy is what to expand, unless it was compressed
                # again (folded into a newer summary): then it is a covered
                # row too, so drop it and keep following compressed_by up to
                # the summary that is actually shown.
                expand.pop()
                if rows[edited_to].deleted_at is None:
                    expand.append(edited_to)
            current = rows[edited_to]
            continue
        summary_id = metadata.get(COMPRESSED_BY)
        if not summary_id or summary_id not in rows or summary_id in expand:
            raise KeyError(message_id)
        expand.append(summary_id)
        current = rows[summary_id]
    return {"message_id": message_id, "role": role, "expand": expand[::-1], "deleted": deleted}


@router.get("/{session_id}/locate/{message_id}")
async def locate_session_message(
    session_id: str,
    message_id: str,
    db: IAgentDatabase = Depends(get_db),
):
    """Like the share page's locate, for the console's ?m= links."""
    try:
        await db.get_session(session_id)
        return await locate_message(db, session_id, message_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="message not found")


@router.get("/{session_id}/messages/{summary_id}/compressed")
async def get_compressed_messages(
    session_id: str,
    summary_id: str,
    db: IAgentDatabase = Depends(get_db),
):
    try:
        return await compressed_messages(db, session_id, summary_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.put("/{session_id}/dispatching", response_model=Session)
async def set_dispatch_mode(
    session_id: str,
    body: DispatchModeRequest,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
):
    """Turn dispatch mode on or off.

    On: every POST /messages runs in a new branch of this session (borrowing
    its history as of then) and that branch's result is joined back; the
    session reports status DISPATCHING while idle and runs no turns of its
    own (typing into it and rewrite are refused; compression is allowed and
    covers the joined results). Turning it on
    needs an idle session. Off: back to ordinary turns; branches still
    running keep joining their results, and the session takes new messages
    once they are all in (pending_joins == 0).
    """
    try:
        session = await db.get_session(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    if body.enabled and not session.dispatch_mode:
        _refuse_while_running(registry, session, "turn dispatch mode on")
    if body.enabled != session.dispatch_mode:
        session = await db.update_session_dispatch_mode(session_id, body.enabled)
        logger.info("dispatch mode session=%s enabled=%s", session_id, body.enabled)
        _announce_state(registry, session_id)
    return await dispatching.view(db, session)


@router.get("/{session_id}/context-tokens")
async def get_session_context_tokens(
    session_id: str,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
):
    """How much context the session's next model call would carry.

    Counted exactly like the compression threshold: the live history as a
    turn would load it (summaries in place of what they replaced, a branch's
    borrowed prefix included) plus the effective system prompt and tool
    definitions, through CAgent's estimate (UTF-8 JSON bytes / 3 unless a
    tokenizer is injected).

        {"context_tokens": 18420, "compression_token_threshold": 60000,
         "is_estimate": true, "summary_breakdown": [...]}

    summary_breakdown is one entry per configured tier (or a single entry
    with kind and into null for summary_token_threshold alone; [] when
    neither is set): {"kind", "into", "count", "tokens", "token_threshold"}.
    count and tokens are the run of summaries at the end of the history
    that the tier would merge now; see cagent_agent.summary_breakdown for
    how lower tiers are skipped.

    compression_token_threshold is the session's effective value (its
    config.json over the agent template's), null when compression by tokens
    is off. A running or confirm-waiting session is estimated from what has
    been saved so far; a tool call whose result is not saved yet counts with
    a placeholder result.
    """
    try:
        session = await db.get_session(session_id)
        agent = await db.get_agent(session.agent_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    if agent.agent_type != AgentType.TOOL_USE:
        raise HTTPException(status_code=409, detail="context tokens need a tool_use session")
    try:
        runner = registry.get(session_id)
    except KeyError:
        runner = None
    if runner is not None:
        try:
            estimate = await runner.estimate_context_tokens()
        except ValueError as e:
            raise HTTPException(status_code=409, detail=f"history cannot be projected: {e}")
        threshold = runner.compression_token_threshold
    else:
        # No live adapter (after a restart, before the first message): count
        # from the persisted history with the config a turn would run on.
        estimate, threshold = await _estimate_context_tokens_offline(session, agent, db)
    return {
        "context_tokens": estimate["context_tokens"],
        "compression_token_threshold": threshold,
        "is_estimate": estimate["is_estimate"],
        "summary_breakdown": estimate.get("summary_breakdown", []),
    }


async def _estimate_context_tokens_offline(session: Session, agent: AgentTemplate, db: IAgentDatabase):
    """The estimate for a session without a live runner (see the route).

    Mirrors build_adapter: the merged runtime config (session config.json
    over the agent's), the effective system prompt and the agent's tools.
    """
    from cagent import BaseAgent, Context

    from app.adapters.cagent_adapter import _DEFAULT_TOOL_IMAGE_LIMIT
    from app.adapters.cagent_store import AugentiaStore
    from app.adapters.tools.registry import resolve_tools
    from app.core import session_runtime
    from app.core.session_config import ensure_session_config

    # The merged config build_adapter runs on. main wraps this as
    # merged_runtime_config; the common ancestor only has the helper.
    merged = getattr(session_runtime, "merged_runtime_config", None)
    if merged is not None:
        config = merged(ensure_session_config(session.id, agent.config), agent)
    else:
        config = session_runtime._with_agent_keys(  # noqa: SLF001 — same keys as build_adapter
            ensure_session_config(session.id, agent.config), agent, (
                "max_steps", "compression_token_threshold", "compression_turn_threshold",
                "summary_token_threshold", "summary_tiers",
                "turn_compression_tool_call_threshold", "turn_compression_instruction",
                "turn_compression_marker",
                "compression_instruction", "compression_model", "compression_send_tools",
                "compression_api_format",
                "model_params", "compression_model_params",
                "vision", "image_detail", "tool_image_limit", "tool_image_mode",
                "step_reminder_at", "step_reminder", "tool_limit_at", "tool_limit_message"))
    prompt = session.system_prompt_snapshot or effective_system_prompt(
        agent, session, session.additional_prompt, session.additional_prompt_path)
    tools, _warnings = resolve_tools(agent.tool_names)
    tool_defs = [dict(name=tool.name, description=tool.description, parameters=tool.parameters_schema())
                 for tool in tools]
    limit = config.get("tool_image_limit", _DEFAULT_TOOL_IMAGE_LIMIT)
    store = AugentiaStore(db, session.id)
    try:
        records = await store.list_messages(session.id)
        ctx = Context(session.id, messages=records, system_prompt=prompt, tool_image_limit=limit)
        messages = ctx.model_messages()
    except ValueError as e:
        raise HTTPException(status_code=409, detail=f"history cannot be projected: {e}")
    tokens = await BaseAgent.count_context_tokens(messages, tool_defs, None)
    threshold = config.get("compression_token_threshold")
    threshold = threshold if isinstance(threshold, int) and not isinstance(threshold, bool) else None
    breakdown = _offline_summary_breakdown(ctx, config, store.borrowed_ids)
    return {"context_tokens": tokens, "is_estimate": True, "summary_breakdown": breakdown}, threshold


def _offline_summary_breakdown(ctx, config, borrowed: set) -> list:
    """summary_breakdown for a session without a live runner: the same module
    function the SessionAgent uses, over this session's own segments
    (borrowed ids come from the store's last list_messages, as the live path
    reads them)."""
    import json

    from cagent import BaseAgent, Context

    from app.adapters.cagent_agent import summary_breakdown

    segments = [seg for seg in BaseAgent.compression_segments(ctx)
                if not any(ctx.messages[i]["id"] in borrowed
                           for i in range(seg["start"], seg["end"] + 1))]

    def kind_of(seg):
        if not seg["range_summary"]:
            return None
        return ((ctx.messages[seg["start"]].get("metadata") or {}).get("summary_kind")
                or "default")

    def count(contents):
        if not contents:
            return 0
        messages = [Context.summary_message(text) for text in contents]
        encoded = json.dumps({"messages": messages, "tools": []}, ensure_ascii=False)
        return (len(encoded.encode("utf-8")) + 2) // 3

    return summary_breakdown(
        segments, kind_of, lambda seg: ctx.messages[seg["start"]]["content"], count,
        config.get("summary_tiers"), config.get("summary_token_threshold"))


@router.get("/{session_id}/failed-joins")
async def list_failed_joins(session_id: str, db: IAgentDatabase = Depends(get_db)):
    """The failed branches counted in failed_joins: task, error, branch id."""
    from app.core.branch_join import failed_join_items
    try:
        await db.get_session(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return await failed_join_items(db, session_id)


@router.post("/{session_id}/failed-joins/ack", response_model=Session)
async def ack_failed_joins(
    session_id: str,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
):
    """Acknowledge the failed branches joined into this session: failed_joins
    goes back to 0. The branches themselves are untouched."""
    try:
        session = await db.get_session(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    n = await db.ack_failed_joins(session_id)
    if n:
        logger.info("acked %d failed join(s) session=%s", n, session_id)
        _announce_state(registry, session_id)
    return await dispatching.view(db, session)


@router.post("/{session_id}/fork-dispatch", status_code=202)
async def fork_dispatch(
    session_id: str,
    body: ForkDispatchRequest,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
):
    """Run several messages concurrently, each in its own branch, and join the
    results back (a batch of what POST /messages does in dispatch mode).

    Each message gets a branch borrowing this session's whole current history
    (see app.core.borrowed); its turn runs in parallel with the others. When
    a branch's turn ends, its result (the turn summary when turn compression
    ran, else its last reply; a note if it failed) is appended to this
    session as a branch_summary row plus a turn_end mark, on this session's
    queue, in completion order. Expanding that row shows the branch's turn.
    Branches share this session's working directory. Outside dispatch mode
    it is one batch at a time (409 while a previous one is being joined).
    """
    messages = [m.strip() for m in body.messages]
    if not messages or any(not m for m in messages):
        raise HTTPException(status_code=400, detail="messages must be non-empty strings")
    if body.titles is not None and len(body.titles) != len(messages):
        raise HTTPException(status_code=400, detail="titles must match messages one to one")
    overrides = _turn_overrides(body.turn_overrides)
    try:
        source = await db.get_session(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    # Not over a running turn: the branches start from a settled history. In
    # dispatch mode it adds to whatever runs already (the session itself runs
    # no turns then); otherwise one batch at a time.
    _refuse_while_running(registry, source, "dispatch")
    if not source.dispatch_mode:
        pending = await dispatching.pending_for(db, session_id)
        if pending:
            raise HTTPException(status_code=409, detail=dispatching.PENDING_DETAIL.format(n=pending))
    branches = []
    for i, content in enumerate(messages):
        title = (body.titles[i].strip() if body.titles and body.titles[i].strip()
                 else f"{source.title or 'Session'} · 并行 {i + 1}")
        branch = await _dispatch(source, db, registry, content, title=title, turn_overrides=overrides)
        branches.append({"session_id": branch.id, "title": branch.title, "message": content})
    logger.info("fork-dispatch session=%s branches=%s", session_id, [b["session_id"] for b in branches])
    _announce_state(registry, session_id)
    return {"branches": branches}


@router.post("/{session_id}/messages/{message_id}/diverge", response_model=Session, status_code=201)
async def diverge_from_message(
    session_id: str,
    message_id: str,
    body: DeriveSessionRequest,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
):
    try:
        source = await db.get_session(session_id)
        messages = await db.get_messages(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    target = next((message for message in messages if message.id == message_id), None)
    if target is None:
        # A row a summary replaced (metadata.compressed_by) is soft-deleted, so it is not
        # among the live rows; it can still be a divergence point. The branch borrows the
        # rows created before it as they are when the branch is made (app.core.borrowed),
        # which revives the other rows that summary covered, so the branch sees the turn up
        # to that point instead of its summary. Rows deleted with the delete button or
        # discarded by a rewrite stay out (404 as before).
        target = next((m for m in await db.get_messages(session_id, include_deleted=True)
                       if m.id == message_id and (m.metadata or {}).get(COMPRESSED_BY)), None)
    if target is None:
        raise HTTPException(status_code=404, detail=f"Message '{message_id}' not found")
    # The branch borrows the history *before* the target (nothing is copied),
    # so the target message itself (user input or agent reply) is not part of
    # it. A summary is the exception: the branch keeps history *through* it
    # plus the marks right after it (its turn's turn_end), so it restarts from
    # that summary. Borrowed rows keep their ids, so a summary stays a summary.
    # Allowed while the source is RUNNING: it only reads persisted rows.
    if is_summary(target):
        index = messages.index(target)
        first_out = next((m for m in messages[index + 1:] if m.role != MessageRole.MARK), None)
        cutoff = first_out.created_at if first_out else datetime.now(timezone.utc)
    elif target.role in (MessageRole.USER, MessageRole.AGENT):
        cutoff = target.created_at
    else:
        raise HTTPException(status_code=400, detail="only user or agent messages or summaries can be used as a divergence point")
    model_override = _derive_model(body, source)
    try:
        return await _create_derived_session(
            source, db, registry,
            title=body.title or f"{source.title or 'Session'} · Branch",
            cutoff=cutoff,
            branched_from_message_id=message_id,
            model_override=model_override,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("failed to diverge session=%s message=%s", session_id, message_id)
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{session_id}/messages/{message_id}")
async def delete_message(
    session_id: str,
    message_id: str,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
):
    """Soft-delete one transcript entry and everything that belongs to it.

    - user input: just that row.
    - model output (agent row): the row plus the tool-result rows answering its
      tool_calls, so the history never holds an unpaired call or result.
    - tool result: that row (only reachable for legacy/orphan results).
    - summary (turn/range summary row, or a compression_completed mark): the
      summary itself (and its compression_started mark). The rows it replaced
      were already soft-deleted (compressed_by) when it was saved, so they
      stay gone: the whole compressed span disappears from the model's view.
    The live runner is rebuilt so its in-memory context drops the rows too.
    """
    return await _delete_entries(session_id, [message_id], db, registry)


class DeleteMessagesRequest(BaseModel):
    message_ids: list[str]


class EditMessageRequest(BaseModel):
    content: str


@router.patch("/{session_id}/messages/{message_id}")
async def edit_message(
    session_id: str,
    message_id: str,
    body: EditMessageRequest,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
):
    """Replace a past message's text (app.core.edited).

    Editable: user input, agent replies (text only; their tool calls stay),
    turn / range / branch summaries and whole-history summaries. The old row
    is soft-deleted (metadata.edited_to) and an edited copy takes its place
    (same created_at; metadata.edit_from, edited_at), so the next turn's model
    sees the new text. Branches made before the edit keep the old version; an
    edited summary still expands to what it replaced. Refused while the
    session runs and for rows a branch borrows. The live runner is rebuilt.
    Returns the new row.
    """
    if not body.content.strip():
        raise HTTPException(status_code=422, detail="content must not be empty")
    try:
        session = await db.get_session(session_id)
        messages = await db.get_messages(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    _refuse_while_running(registry, session, "edit")
    target = next((m for m in messages if m.id == message_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail=f"Message '{message_id}' not found")
    if is_borrowed(target):
        raise HTTPException(status_code=400, detail=_BORROWED_READ_ONLY)
    try:
        content, metadata = replacement(target, body.content)
    except NotEditable as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        row = await db.replace_message(session_id, message_id, content, metadata)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    logger.info("edit message session=%s old=%s new=%s role=%s",
                session_id, message_id, row.id, row.role.value)
    try:
        registry.get(session_id)
    except KeyError:
        pass
    else:
        await registry.remove(session_id)
        await get_or_rehydrate(session, db, registry)
    return row


@router.post("/{session_id}/messages/delete")
async def delete_messages(
    session_id: str,
    body: DeleteMessagesRequest,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
):
    """Delete several transcript entries at once (multi-select).

    Each id is handled like DELETE .../messages/{id} (with what belongs to
    it). All ids are checked first: one unknown or borrowed id fails the
    whole request and nothing is deleted. The runner is rebuilt once.
    """
    if not body.message_ids:
        raise HTTPException(status_code=422, detail="message_ids must not be empty")
    return await _delete_entries(session_id, body.message_ids, db, registry)


async def _delete_entries(session_id: str, message_ids: list[str], db: IAgentDatabase,
                          registry: AdapterRegistry) -> dict:
    try:
        session = await db.get_session(session_id)
        messages = await db.get_messages(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    try:
        runner = registry.get(session_id)
    except KeyError:
        runner = None
    if (runner is not None and runner.is_busy) or session.status in (
        SessionStatus.RUNNING, SessionStatus.WAITING_CONFIRM, SessionStatus.COMPRESSING,
    ):
        raise HTTPException(status_code=409, detail="session is running; delete after the turn finishes")
    position = {m.id: i for i, m in enumerate(messages)}
    ids: list[str] = []
    for message_id in dict.fromkeys(message_ids):
        index = position.get(message_id)
        if index is None:
            raise HTTPException(status_code=404, detail=f"Message '{message_id}' not found")
        if is_borrowed(messages[index]):
            raise HTTPException(status_code=400, detail=_BORROWED_READ_ONLY)
        ids.extend(_deletion_group(messages, index))
    ids = list(dict.fromkeys(ids))
    deleted = await db.soft_delete_messages(session_id, ids, metadata={DELETED_BY: "user"})
    logger.info("delete messages session=%s entries=%d rows=%d", session_id, len(message_ids), deleted)
    if runner is not None:
        await registry.remove(session_id)
        await get_or_rehydrate(session, db, registry)
    return {"deleted_ids": ids}


async def _inject_context(
    session: Session,
    db: IAgentDatabase,
    registry: AdapterRegistry,
    content: str,
    images: list[dict],
    from_session_id: str | None,
):
    """Add a user row to the history without running a turn (POST /messages
    with reply=false), e.g. context for whatever comes next.

    Written on the session's queue between turns, so it never lands inside
    a turn; no turn_end follows it. The next turn's model sees it right
    before that turn's input, and it stays as written: turn compression only
    replaces the rows after the next turn starts, so it is not part of that
    turn (a whole-history compression covers it with everything else). In
    dispatch mode it goes into the session itself, and branches made later
    borrow it. Clients get the history_compressed status to reload.
    """
    from app.adapters.cagent_adapter import HISTORY_COMPRESSED

    # The same prefix the runner bakes into a delivered message, so the model
    # sees who sent it; the column records it for the UI.
    text = f"[from-session:{from_session_id}] {content}" if from_session_id else content
    metadata = {"images": images} if images else None

    async def write():
        return await db.add_message(
            session.id, MessageRole.USER, text,
            from_session_id=from_session_id, metadata=metadata)

    runner = await get_or_rehydrate(session, db, registry)
    if runner is None:
        row = await write()
    else:
        row = await runner.run_between_turns(write)
        runner.broadcast(StreamEvent(type=StreamEventType.STATUS, data=HISTORY_COMPRESSED))
    logger.info("context added session=%s row=%s len=%d images=%d",
                session.id, row.id, len(content), len(images))
    return row


async def _refuse_while_dispatching(db: IAgentDatabase, session: Session, action: str) -> None:
    """409 for work that would run a turn (or rewrite history) in the session
    itself: not in dispatch mode (it runs no turns of its own), and not while
    dispatched results are still to be joined back."""
    if session.dispatch_mode:
        raise HTTPException(status_code=409, detail=dispatching.MODE_DETAIL.format(action=action))
    pending = await dispatching.pending_for(db, session.id)
    if pending:
        raise HTTPException(status_code=409, detail=dispatching.PENDING_DETAIL.format(n=pending))


def _refuse_while_running(registry: AdapterRegistry, session: Session, action: str) -> None:
    try:
        busy = registry.get(session.id).is_busy
    except KeyError:
        busy = False
    if busy or session.status in (SessionStatus.RUNNING, SessionStatus.WAITING_CONFIRM,
                                  SessionStatus.COMPRESSING):
        raise HTTPException(status_code=409, detail=f"session is running; {action} after the turn finishes")


async def _dispatch(
    source: Session,
    db: IAgentDatabase,
    registry: AdapterRegistry,
    content: str,
    *,
    title: str,
    images: list[dict] | None = None,
    from_session_id: str | None = None,
    turn_overrides: dict | None = None,
) -> Session:
    """Run `content` as the first turn of a new branch of `source` (borrowing
    its history as of now); the result is joined back when the turn ends."""
    branch = await _create_derived_session(
        source, db, registry, title=title, cutoff=datetime.now(timezone.utc), join_into=True)
    await registry.get(branch.id).submit(
        content, from_session_id=from_session_id, images=images or None,
        turn_overrides=turn_overrides)
    return branch


def _announce_state(registry: AdapterRegistry, session_id: str) -> None:
    """Tell live clients the reported state changed (they refetch the session)."""
    from app.core.session_runtime import announce_dispatch_state
    announce_dispatch_state(registry, session_id)


def with_queued_turns(registry: AdapterRegistry, session: Session) -> Session:
    """The session as reported, with queued_turns from its live runner.

    queued_turns is what lets a client tell "idle" from "the running turn
    will be followed by another": it counts the user turns queued behind
    the running one plus the console messages that turn accepted and will
    deliver before its next step. 0 without a live runner.
    """
    try:
        runner = registry.get(session.id)
    except KeyError:
        return session.model_copy(update={"queued_turns": 0})
    return session.model_copy(update={"queued_turns": runner.queued_turns})


_BORROWED_READ_ONLY = (
    "this message belongs to the session this branch was made from; "
    "a branch cannot delete, rewrite or compress the history it borrows"
)


def _deletion_group(messages: list, index: int) -> list[str]:
    target = messages[index]
    ids = [target.id]
    if target.role == MessageRole.AGENT:
        try:
            payload = json.loads(target.content)
        except (ValueError, TypeError):
            payload = None
        call_ids = {
            call.get("id")
            for call in ((payload or {}).get("tool_calls") or [] if isinstance(payload, dict) else [])
            if isinstance(call, dict) and call.get("id")
        }
        # Native tool rows directly after the assistant row answer its calls;
        # a legacy split layout puts tool_call/tool rows there instead.
        for row in messages[index + 1:]:
            if row.role == MessageRole.TOOL:
                try:
                    tool_payload = json.loads(row.content)
                except (ValueError, TypeError):
                    tool_payload = None
                call_id = tool_payload.get("tool_call_id") if isinstance(tool_payload, dict) else None
                if call_id is None or call_id in call_ids:
                    ids.append(row.id)
                    continue
            break
    elif target.role == MessageRole.TOOL_CALL:
        # Legacy split layout: the call's result is the next row.
        if index + 1 < len(messages) and messages[index + 1].role == MessageRole.TOOL:
            ids.append(messages[index + 1].id)
    elif target.role == MessageRole.MARK:
        try:
            payload = json.loads(target.content)
        except (ValueError, TypeError):
            payload = None
        if not (isinstance(payload, dict) and payload.get("name") == "compression_completed"):
            raise HTTPException(status_code=400, detail="internal marks cannot be deleted")
        started = (payload.get("metadata") or {}).get("compression_id")
        if started:
            ids.append(started)
    return ids


def _after_last_summary_kind(value) -> bool | str | None:
    """CompressRequest.after_last_summary normalised: False, True, or the kind
    string to start after; None when the value is invalid (blank)."""
    if value is None or value is False:
        return False
    if value is True:
        return True
    if isinstance(value, str):
        kind = value.strip()
        if kind.lower() in ("true", "false"):
            return kind.lower() == "true"
        return kind or None
    return None


@router.post("/{session_id}/compress")
async def compress_session(
    session_id: str,
    body: CompressRequest | None = None,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
):
    """Manually compress the session's history in place.

    Uses CAgent's compress_session: the same summarizer, instruction and image
    handling as threshold-triggered compression. The summary covers history
    through the last completed turn; the model then sees only the summary plus
    later messages, while the original rows stay visible to clients.

    Optional body: {"since": ISO time} or {"hours": 24} compresses only the
    turns from then on into one summary (a range_summary row), keeping
    earlier history; "instruction" replaces the summarizer instruction.
    {"from_message_id", "through_message_id"} compresses exactly that span
    of whole turns into a range summary in its place.
    """
    body = body or CompressRequest()
    after_kind = _after_last_summary_kind(body.after_last_summary)
    if after_kind is None:
        raise HTTPException(status_code=422, detail="after_last_summary must be true or a non-empty kind")
    summary_kind = (body.summary_kind or "").strip() or None
    if body.summary_kind is not None and summary_kind is None:
        raise HTTPException(status_code=422, detail="summary_kind must be a non-empty string")
    if after_kind is not False and (body.since is not None or body.hours is not None
                                    or body.until is not None
                                    or body.from_message_id is not None
                                    or body.through_message_id is not None):
        raise HTTPException(status_code=422,
                            detail="after_last_summary excludes since / hours / until and a message span")
    span = None
    if body.from_message_id is not None or body.through_message_id is not None:
        if not (body.from_message_id and body.through_message_id):
            raise HTTPException(status_code=422,
                                detail="give both from_message_id and through_message_id")
        if body.since is not None or body.hours is not None or body.until is not None:
            raise HTTPException(status_code=422,
                                detail="a message span excludes since / hours / until")
        span = (body.from_message_id, body.through_message_id)
    if body.since is not None and body.hours is not None:
        raise HTTPException(status_code=422, detail="give either since or hours, not both")
    if body.hours is not None and body.hours <= 0:
        raise HTTPException(status_code=422, detail="hours must be positive")
    since = body.since
    if since is not None and since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    if body.hours is not None:
        since = datetime.now(timezone.utc) - timedelta(hours=body.hours)
    instruction = body.instruction.strip() if body.instruction else None
    until = body.until
    if until is not None:
        if since is None:
            raise HTTPException(status_code=422, detail="until needs since (or hours)")
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        if until <= since:
            raise HTTPException(status_code=422, detail="until must be after since")
    options = {}
    if since is not None:
        options["since"] = since
    if until is not None:
        options["until"] = until
    if instruction:
        options["instruction"] = instruction
    if span is not None:
        options["span"] = span
    if after_kind is not False:
        # True (any kind) or the kind string to start after.
        options["after_last_summary"] = after_kind
    if summary_kind is not None:
        options["summary_kind"] = summary_kind
    try:
        session = await db.get_session(session_id)
        agent = await db.get_agent(session.agent_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    if agent.agent_type != AgentType.TOOL_USE:
        raise HTTPException(status_code=409, detail="manual compression is only supported for tool_use sessions")
    # Allowed in dispatch mode and while dispatched results are pending: it
    # runs on the session's queue, so it never interleaves with a join;
    # running branches keep the history as of their start (app.core.borrowed),
    # later ones borrow the summary; joined results end in turn_end marks, so
    # they are whole turns to compress. Only a turn of the session's own
    # (running or queued) holds it back.
    runner = await get_or_rehydrate(session, db, registry)
    if runner is None:
        raise HTTPException(status_code=409, detail="session has no live adapter")
    if runner.has_turn or session.status in (SessionStatus.RUNNING, SessionStatus.WAITING_CONFIRM,
                                             SessionStatus.COMPRESSING):
        raise HTTPException(status_code=409, detail="session is running; compress after the turn finishes")
    result = await runner.compress(**options)
    logger.info("manual compression session=%s result=%s", session_id, result.get("status"))
    return result


class InterruptRequest(BaseModel):
    # true (default): also drop turns that are queued but not running yet, so
    # the session is idle when this returns. false: only the running turn,
    # exactly what a WS {"cancel": true} frame does.
    drop_queued: bool = True


@router.post("/{session_id}/interrupt", status_code=200)
async def interrupt_session(
    session_id: str,
    body: InterruptRequest | None = None,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
):
    """Stop what this session is doing, for callers without a WS connection.

    The console cancels over the stream socket ({"cancel": true}), but a
    plugin or an external agent has no socket: the WS authenticates with the
    session cookie only, so the internal bearer token does not open one. This
    is the same stop as one HTTP call.

    Body (all optional): {"drop_queued": true} also drops queued turns.
    Returns {"cancelled", "dropped", "status"}.

    Only looks at the live runner and never rehydrates one: rebuilding a
    stopped session's runner to stop it would be absurd, and rehydrating has
    the side effect of resetting a stale RUNNING/Waiting status.
    """
    drop_queued = True if body is None else body.drop_queued
    try:
        session = await db.get_session(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    try:
        runner = registry.get(session_id)
    except KeyError:
        # Nothing of this session is running in this process (idle, or a
        # backend restart already discarded its work). Report the stored
        # state instead of pretending to have stopped something.
        return {"cancelled": False, "dropped": 0, "status": session.status.value,
                "detail": "no live runner: nothing was running in this process"}

    result = await runner.interrupt() if drop_queued else await _cancel_running(runner, db, session_id)
    _announce_state(registry, session_id)
    logger.info("HTTP interrupt session=%s drop_queued=%s result=%s",
                session_id, drop_queued, result)
    return result


async def _cancel_running(runner, db: IAgentDatabase, session_id: str) -> dict:
    """The narrow stop: cancel the running turn only, leave the queue alone."""
    was_running = runner.has_turn
    await runner.cancel_turn()
    try:
        status = (await db.get_session(session_id)).status.value
    except Exception:
        status = "?"
    return {"cancelled": was_running, "dropped": 0, "status": status}


@router.post("/{session_id}/messages", status_code=202)
async def post_message(
    session_id: str,
    body: PostMessageRequest,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
):
    try:
        session = await db.get_session(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    try:
        images = await _turn_images(db, session, body.images)
    except AttachmentError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not body.content.strip() and not images:
        raise HTTPException(status_code=400, detail="content must not be empty")
    overrides = _turn_overrides(body.turn_overrides)
    if not body.reply:
        row = await _inject_context(session, db, registry, body.content, images, body.from_session_id)
        return {"status": "added", "message_id": row.id}
    if session.dispatch_mode:
        # Dispatch mode: this message runs in a new branch of the session and
        # its result is joined back (app.core.dispatching).
        stamp = datetime.now(timezone.utc).astimezone().strftime("%H:%M:%S")
        branch = await _dispatch(
            session, db, registry, body.content,
            title=f"{session.title or 'Session'} · 并行 {stamp}",
            images=images, from_session_id=body.from_session_id, turn_overrides=overrides)
        logger.info("HTTP dispatch session=%s branch=%s len=%d", session_id, branch.id, len(body.content))
        _announce_state(registry, session_id)
        return {"status": "dispatched", "branch_session_id": branch.id}
    await _refuse_while_dispatching(db, session, "send it messages")
    runner = await get_or_rehydrate(session, db, registry)
    if runner is None:
        raise HTTPException(status_code=409, detail="session has no live adapter")
    logger.info("HTTP submit session=%s len=%d images=%d from=%s overrides=%s mode=%s",
                session_id, len(body.content), len(images), body.from_session_id, overrides or None,
                body.mode)
    return await _deliver_message(
        runner, body.content, images=images, from_session_id=body.from_session_id,
        turn_overrides=overrides, mode=body.mode, client_id=body.client_id)


async def _deliver_message(
    runner,
    content: str,
    *,
    images: list[dict] | None,
    from_session_id: str | None,
    turn_overrides: dict | None,
    mode: str,
    client_id: str | None = None,
) -> dict:
    """Hand one user message to a session's runner: to its running turn (an
    injection) when allowed and possible, else as its next turn (queued).

    A message from another session (from_session_id set) is never injected:
    a session steering another one cannot see what its turn is doing, and
    its messages wait their turn like before. mode="queue" forces that too.
    Returns the receipt: {"status": "injected"|"queued", "client_id",
    "queued_turns"} — queued_turns counts the user turns waiting behind the
    running one, including injections still held by it (they run first).
    """
    wants_injection = mode == "inject" or (mode == "auto" and from_session_id is None)
    if wants_injection and await runner.inject(content, images=images, client_id=client_id):
        status = "injected"
    else:
        await runner.submit(content, from_session_id=from_session_id, images=images,
                            turn_overrides=turn_overrides, client_id=client_id)
        status = "queued"
    # Clients refetch the session on this; queued_turns is part of it.
    runner.broadcast(StreamEvent(type=StreamEventType.STATUS, data="session_changed"))
    return {"status": status, "client_id": client_id, "queued_turns": runner.queued_turns}


@router.post("/{session_id}/messages/{message_id}/retry", status_code=202)
async def retry_from_message(
    session_id: str,
    message_id: str,
    body: RetryMessageRequest,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
):
    content = body.content.strip()
    try:
        session = await db.get_session(session_id)
        messages = await db.get_messages(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    target = next((m for m in messages if m.id == message_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail=f"Message '{message_id}' not found")
    if target.role != MessageRole.USER:
        raise HTTPException(status_code=400, detail="only user messages can be retried")
    if is_borrowed(target):
        raise HTTPException(status_code=400, detail=_BORROWED_READ_ONLY)
    agent = await db.get_agent(session.agent_id)
    if agent.agent_type != AgentType.TOOL_USE:
        raise HTTPException(
            status_code=409,
            detail="retrying from history is currently supported only for tool_use sessions",
        )
    # Editing a message keeps its images unless the client sends a new list.
    requested_images = (
        body.images if body.images is not None
        else (target.metadata or {}).get("images") or []
    )
    try:
        images = await _turn_images(db, session, requested_images)
    except AttachmentError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not content and not images:
        raise HTTPException(status_code=400, detail="content must not be empty")
    overrides = _turn_overrides(body.turn_overrides)
    await _refuse_while_dispatching(db, session, "rewrite from a message")
    await db.soft_delete_messages_from(session_id, message_id)

    # Drop any in-memory context that still contains the deleted suffix, then
    # rebuild it from the now-filtered persisted history before submitting the
    # edited user turn.
    await registry.remove(session_id)
    runner = await get_or_rehydrate(session, db, registry)
    if runner is None:
        raise HTTPException(status_code=409, detail="session has no live adapter")
    logger.info("HTTP retry session=%s message=%s len=%d images=%d overrides=%s",
                session_id, message_id, len(content), len(images), overrides or None)
    await runner.submit(content, images=images, turn_overrides=overrides)
    return {"status": "queued"}


@router.delete("/{session_id}", status_code=204)
async def delete_session(
    session_id: str,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
):
    logger.info("delete_session id=%s", session_id)
    try:
        session = await db.get_session(session_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    await _close_session(session, db, registry)


async def _close_session(
    session: Session,
    db: IAgentDatabase,
    registry: AdapterRegistry,
    *,
    at: datetime | None = None,
) -> None:
    """What DELETE /sessions/{id} does, for one live session row.

    Stops the runner, joins an unjoined fork-dispatch branch, marks the
    session deleted (only the session: see soft_delete_session), and tells
    plugins. `at` is the deleted_at to write (a bulk close passes one for
    the whole batch). KeyError if the session was deleted meanwhile.
    """
    session_id = session.id
    await registry.remove(session_id)
    if session.join_into_session_id and not session.joined_message_id:
        # A fork-dispatch branch: join what it finished (stopping it above
        # ends a running turn as cancelled); after the delete it no longer
        # holds its target in DISPATCHING either way.
        from app.core.session_runtime import join_branch
        try:
            await join_branch(session_id, db, registry)
        except Exception:
            logger.exception("join on delete failed branch=%s", session_id)
    await db.soft_delete_session(session_id, at=at)
    host = get_plugin_host()
    await host.session_deleted(session_id)
    await host.event_bus.publish(PluginEvent(type="session.deleted", data={"session_id": session_id}))
    if session.join_into_session_id:
        _announce_state(registry, session.join_into_session_id)


@router.websocket("/{session_id}/stream")
async def session_stream(
    session_id: str,
    ws: WebSocket,
    db: IAgentDatabase = Depends(get_db),
    registry: AdapterRegistry = Depends(get_registry),
):
    if not is_websocket_authenticated(ws):
        await ws.close(code=1008, reason="authentication required")
        return
    await ws.accept()
    logger.info("WS connect session=%s", session_id)

    try:
        session = await db.get_session(session_id)
    except KeyError:
        logger.warning("WS rejected: session not found id=%s", session_id)
        await ws.send_text(json.dumps({"type": "error", "data": f"Session '{session_id}' not found"}))
        await ws.close()
        return

    runner = await get_or_rehydrate(session, db, registry)
    # Re-read after rehydrate: it may have reset a stale RUNNING/WAITING_CONFIRM.
    session = await dispatching.view(db, await db.get_session(session_id))
    session = with_queued_turns(registry, session)
    await ws.send_text(json.dumps({"type": "session_state", "data": session.model_dump(mode="json")}))
    if runner is None:
        logger.warning("WS session=%s has no live runner (post-restart, stub)", session_id)
        await _stub_loop(ws, session_id, db)
        return

    async def inbound() -> None:
        while True:
            raw = await ws.receive_text()
            payload = json.loads(raw)
            # A client frame is either a new user turn ({"content": ...}) or a
            # decision on a pending tool confirm ({"decision": "approve"|"deny",
            # "call_id": ..., "message": ...}). The latter only resolves an adapter
            # Future, and may also queue a supplementary user message.
            if payload.get("cancel") is True:
                logger.info("WS cancel session=%s", session_id)
                await runner.cancel_turn()
                continue
            if "decision" in payload:
                call_id = payload.get("call_id")
                approved = payload.get("decision") == "approve"
                supplementary_msg = payload.get("message", "").strip()
                if call_id:
                    logger.info("WS decision session=%s call_id=%s approved=%s has_message=%s",
                                session_id, call_id, approved, bool(supplementary_msg))
                    await runner.resolve_decision(call_id, approved, supplementary_msg)
                continue
            content = payload.get("content", "")
            mode = payload.get("mode", "auto")
            if mode not in ("auto", "inject", "queue"):
                await ws.send_text(json.dumps({"type": "error", "data": f"unknown mode: {mode}"}))
                continue
            client_id = payload.get("client_id")
            try:
                images = await _turn_images(db, session, payload.get("images"))
            except AttachmentError as e:
                # Rejected before it reaches the runner; only this client sees it.
                await ws.send_text(json.dumps({"type": "error", "data": str(e)}))
                continue
            if not content.strip() and not images:
                continue
            current = await db.get_session(session_id)
            try:
                await _refuse_while_dispatching(db, current, "type into it")
            except HTTPException as e:
                await ws.send_text(json.dumps({"type": "error", "data": e.detail}))
                continue
            logger.info("WS recv session=%s len=%d images=%d mode=%s",
                        session_id, len(content), len(images), mode)
            receipt = await _deliver_message(
                runner, content, images=images, from_session_id=None,
                turn_overrides=None, mode=mode, client_id=client_id)
            # The receipt tells the console whether the running turn took the
            # message (it shows up as a USER frame with this client_id when
            # saved) or whether it waits as the next turn. Without it a
            # queued message followed by the running turn's "done" frame
            # would read as "idle with nothing pending".
            await ws.send_text(json.dumps({"type": "status", "data": json.dumps(
                {"injection": receipt}, ensure_ascii=False)}))

    async def outbound() -> None:
        async with runner.subscribe() as events:
            async for event in events:
                await ws.send_text(event.model_dump_json())

    inbound_task = asyncio.create_task(inbound())
    outbound_task = asyncio.create_task(outbound())
    try:
        done, pending = await asyncio.wait(
            {inbound_task, outbound_task},
            return_when=asyncio.FIRST_EXCEPTION,
        )
        for task in pending:
            task.cancel()
        for task in done:
            exc = task.exception()
            if exc and not isinstance(exc, WebSocketDisconnect):
                raise exc
    except WebSocketDisconnect:
        logger.info("WS disconnect session=%s", session_id)
    except Exception as e:
        logger.exception("WS unexpected error session=%s", session_id)
        try:
            await ws.send_text(json.dumps({"type": "error", "data": str(e)}))
            await ws.close()
        except Exception:
            pass
    finally:
        for task in (inbound_task, outbound_task):
            if not task.done():
                task.cancel()


async def _stub_loop(ws: WebSocket, session_id: str, db: IAgentDatabase) -> None:
    """Fallback when no live runner exists (post-restart). Echo only."""
    try:
        while True:
            raw = await ws.receive_text()
            payload = json.loads(raw)
            content = payload.get("content", "")
            await db.get_session(session_id)
            await db.add_message(session_id, MessageRole.USER, content)
            stub = f"[stub] Received: {content}"
            await db.add_message(session_id, MessageRole.AGENT, stub)
            await ws.send_text(json.dumps({"type": "agent_message", "data": stub}))
    except WebSocketDisconnect:
        logger.info("WS disconnect (stub) session=%s", session_id)
