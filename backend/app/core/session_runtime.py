import logging
from typing import TYPE_CHECKING

from app.adapters.cagent_adapter import CAgentAdapter
from app.adapters.registry import AdapterRegistry
from app.core.runner import SessionRunner
from app.core.session_config import ensure_session_config
from app.core.session_prompt import effective_system_prompt
from app.db.interface import IAgentDatabase
from app.models.domain import AgentTemplate, AgentType, JoinOutcome, Session, SessionStatus

if TYPE_CHECKING:
    from app.adapters.base import BaseAgentAdapter

logger = logging.getLogger("augentia.session_runtime")


async def ensure_system_prompt_snapshot(
    session: Session,
    agent: AgentTemplate,
    db: IAgentDatabase,
    additional_prompt: str | None = None,
    additional_prompt_path: str | None = None,
) -> Session:
    if session.system_prompt_snapshot:
        return session
    prompt = effective_system_prompt(agent, session, additional_prompt, additional_prompt_path)
    return await db.update_session_system_prompt_snapshot(session.id, prompt)


# Agent-level config keys that apply to a session until the session's own
# config.json sets the same key: the ones CAgentAdapter reads at run time
# (max_steps, the compression thresholds, model params, image settings, ...)
# plus tool_approvals. build_adapter merges them in for every adapter it
# builds; the session config routers merge the same keys back in before a
# saved config is hot-applied to a live adapter (routers/sessions.py), so a
# save cannot drop what the session inherits from its agent.
#
# Each key is replaced as a whole, never merged per sub-key: a session that
# sets tool_approvals hides the agent's tool_approvals entirely (same as
# tool_permissions and model_params). To keep one of the agent's entries,
# the session's config has to list it too.
RUNTIME_CONFIG_KEYS = (
    "max_steps", "compression_token_threshold", "compression_turn_threshold",
    "summary_token_threshold", "summary_tiers",
    "turn_compression_tool_call_threshold", "turn_compression_instruction",
    "turn_compression_marker",
    "compression_instruction", "compression_model", "compression_send_tools",
    "compression_api_format",
    "model_params", "compression_model_params",
    "vision", "image_detail", "tool_image_limit", "tool_image_mode",
    "step_reminder_at", "step_reminder", "tool_limit_at", "tool_limit_message",
    "tool_approvals",
)


def _with_agent_keys(session_config: dict, agent: AgentTemplate, keys) -> dict:
    """Session config plus the given agent-level config keys it does not set.

    The session is the more specific scope, so a key it sets wins over the
    agent template's: setting one in a session's config.json (the Config tab)
    overrides the agent for that session. Keys the session leaves out come
    from the agent.
    """
    config = dict(session_config)
    for key in keys:
        if key not in config and key in (agent.config or {}):
            config[key] = agent.config[key]
    return config


def merged_runtime_config(session_config: dict, agent: AgentTemplate) -> dict:
    """The config an adapter for this session runs on.

    The session's config.json over the agent template's runtime keys
    (RUNTIME_CONFIG_KEYS): a key the session sets wins, even as null (a
    session max_steps: null means no step limit, not "back to the agent's");
    the agent fills in the rest. Same result on a fresh build and on a
    reload, which is what lets a Config-tab save change some keys without
    dropping the others the session inherits.

    `session_config` must be the session's own config (config.json), not an
    already merged one: a merged config has every agent key in it, so
    nothing would be left to fill in.
    """
    return _with_agent_keys(session_config, agent, RUNTIME_CONFIG_KEYS)


def build_adapter(session: Session, agent: AgentTemplate, db: IAgentDatabase | None = None) -> "BaseAgentAdapter":
    session_config = ensure_session_config(session.id, agent.config)
    if agent.agent_type == AgentType.TOOL_USE:
        # Tool-use sessions run on the CAgent framework loop. The "legacy"
        # engine is gone; an old config.engine value is ignored (both wrote
        # the same history format, so such sessions continue as they are).
        engine = (agent.config or {}).get("engine")
        if engine not in (None, "cagent"):
            logger.warning("agent=%s config.engine=%r is no longer supported; using cagent",
                           agent.id, engine)
        config = merged_runtime_config(session_config, agent)
        # PUT /sessions/{id}/model: the session's own model / params replace the
        # agent's. Params replace as a whole; a summarizer without its own
        # compression_model / compression_model_params follows them too.
        if session.model_params is not None:
            config["model_params"] = session.model_params
        return CAgentAdapter(
            db=db,
            tool_names=agent.tool_names,
            model=session.model or agent.openai_model,
            base_url=agent.openai_base_url,
            # PUT /sessions/{id}/model may also pick the wire format.
            api_format=session.api_format or agent.openai_api_format,
            session_id=session.id,
            working_dir=session.working_dir,
            config=config,
        )
    raise RuntimeError(f"unsupported agent_type: {agent.agent_type}")


async def build_runner(
    session: Session,
    agent: AgentTemplate,
    db: IAgentDatabase,
    registry: AdapterRegistry,
    additional_prompt: str | None = None,
    additional_prompt_path: str | None = None,
) -> SessionRunner:
    """Start a runner and restore persisted history when rehydrating a session."""
    session = await ensure_system_prompt_snapshot(
        session, agent, db, additional_prompt, additional_prompt_path
    )
    adapter = build_adapter(session, agent, db)
    adapter.system_prompt_id = session.system_prompt_id
    # The CAgent store reads the persisted history itself on every turn.
    await adapter.start(session.system_prompt_snapshot or "")
    runner = SessionRunner(session.id, adapter, db)
    if session.join_into_session_id and not session.joined_message_id:
        runner.on_turn_finished = lambda: join_branch(session.id, db, registry)
    await runner.start()
    registry.register(session.id, runner)
    return runner


# Sent to the joined session's subscribers so clients reload its transcript.
HISTORY_JOINED = "history_joined"
# Sent when a session's reported status may have changed without a turn
# (fork-dispatch started / its last result joined): clients refetch it.
SESSION_CHANGED = "session_changed"


def announce_dispatch_state(registry: AdapterRegistry, session_id: str) -> None:
    from app.adapters.base import StreamEvent, StreamEventType
    try:
        runner = registry.get(session_id)
    except KeyError:
        return
    runner.broadcast(StreamEvent(type=StreamEventType.STATUS, data=SESSION_CHANGED))


async def join_branch(branch_id: str, db: IAgentDatabase, registry: AdapterRegistry) -> None:
    """Append a finished fork-dispatch branch turn to its target session.

    Runs the write on the target's runner (between its turns). No-op while
    the branch's first turn is still running, once it is joined, or when the
    target is gone.
    """
    from app.adapters.base import StreamEvent, StreamEventType
    from app.core.branch_join import write_join

    try:
        branch = await db.get_session(branch_id, include_deleted=True)
    except KeyError:
        return
    if not branch.join_into_session_id or branch.joined_message_id:
        return
    try:
        target = await db.get_session(branch.join_into_session_id)
        agent = await db.get_agent(target.agent_id)
    except KeyError:
        logger.warning("join target gone branch=%s target=%s", branch_id, branch.join_into_session_id)
        return
    template = (agent.config or {}).get("branch_join_template")
    runner = await get_or_rehydrate(target, db, registry)
    if runner is None:
        row = await write_join(db, branch, template=template)
    else:
        row = await runner.run_between_turns(lambda: write_join(db, branch, template=template))
        if row is not None:
            runner.broadcast(StreamEvent(type=StreamEventType.STATUS, data=HISTORY_JOINED))
            # Possibly the last pending result: pending_joins changed.
            runner.broadcast(StreamEvent(type=StreamEventType.STATUS, data=SESSION_CHANGED))
    if row is not None:
        await reclaim_branch(branch_id, registry)
        if runner is not None and branch.join_into_session_id:
            # Only a result that actually joined counts as a turn; a failed or
            # dropped branch is written soft-deleted and adds nothing.
            try:
                joined = await db.get_session(branch_id, include_deleted=True)
            except KeyError:
                joined = None
            if joined is not None and joined.join_outcome == JoinOutcome.OK.value:
                await maybe_compress_after_join(runner, db, branch.join_into_session_id)


async def maybe_compress_after_join(runner: SessionRunner, db: IAgentDatabase, session_id: str) -> None:
    """Threshold compression for a dispatching host after a result joined.

    The host runs no turns of its own, so the end-of-turn check never fires
    for it. Each joined result is a completed turn; once the ones after the
    last range_summary reach the token or turn threshold, they are compressed
    the same way: one new range_summary, earlier summaries left in place.
    Nothing here may disturb the join: a failure is logged, nothing else.
    """
    try:
        session = await db.get_session(session_id)
        agent = await db.get_agent(session.agent_id)
        merged = globals().get("merged_runtime_config")
        if merged is not None:
            config = merged(ensure_session_config(session_id, agent.config), agent)
        else:
            config = _with_agent_keys(ensure_session_config(session_id, agent.config), agent, (
                "compression_token_threshold", "compression_turn_threshold"))
        token_threshold = config.get("compression_token_threshold")
        turn_threshold = config.get("compression_turn_threshold")
        due = False
        if token_threshold is not None:
            estimate = await runner.estimate_context_tokens()
            due = estimate["context_tokens"] >= token_threshold
        if not due and turn_threshold is not None:
            turns = await runner.turns_after_last_summary()
            due = turns >= turn_threshold
        if due:
            result = await runner.compress(after_last_summary=True)
            logger.info("compression after join session=%s result=%s", session_id, result.get("status"))
        # Whether or not that ran, the joined result may have made the
        # accumulated summaries due to merge (runner.compress merges after a
        # compression; this covers the case where it did not compress).
        await runner.merge_summaries()
    except Exception:
        logger.exception("compression after join failed session=%s", session_id)


async def reclaim_branch(branch_id: str, registry: AdapterRegistry) -> bool:
    """Drop a joined branch's runner once nothing is driving it.

    A fork-dispatch branch is finished as soon as its result is joined: no turn
    is running, nothing is queued, and the next message someone sends it goes
    through `get_or_rehydrate` like any other idle session. Meanwhile the
    runner pins the adapter, its tool instances, and whatever OS resources
    those own — a Node REPL subprocess, an xhs worker thread and its own HTTP
    client — none of which are released until `stop()` runs. A gateway that
    starts thousands of branches a day grew without bound on exactly that.

    Persisted rows are untouched: the branch keeps its history and status, so
    rehydration is invisible to clients.

    Returns whether a runner was actually removed. Nothing happens while a
    client is subscribed (its websocket holds this runner object) or while a
    turn is still running or queued.
    """
    try:
        runner = registry.get(branch_id)
    except KeyError:
        return False
    runner.on_turn_finished = None
    if runner.has_subscribers or runner.is_busy:
        logger.debug("keeping branch runner session=%s (subscribers=%s busy=%s)",
                     branch_id, runner.has_subscribers, runner.is_busy)
        return False
    await registry.remove(branch_id)
    logger.info("reclaimed joined branch session=%s", branch_id)
    return True


async def join_pending_branches(db: IAgentDatabase, registry: AdapterRegistry) -> int:
    """Redo joins a restart interrupted (the branch turn ended, no row yet)."""
    count = 0
    for session in await db.list_sessions():
        if session.join_into_session_id and not session.joined_message_id:
            try:
                await join_branch(session.id, db, registry)
                count += 1
            except Exception:
                logger.exception("pending join failed branch=%s", session.id)
    return count


async def get_or_rehydrate(
    session: Session,
    db: IAgentDatabase,
    registry: AdapterRegistry,
) -> SessionRunner | None:
    """Return a live runner or rebuild a persisted tool-use session."""
    try:
        return registry.get(session.id)
    except KeyError:
        pass

    agent = await db.get_agent(session.agent_id)
    if agent.agent_type != AgentType.TOOL_USE:
        return None
    logger.info("rehydrating runner for session=%s", session.id)
    # No live runner means the backend restarted: any in-flight turn or pending
    # tool confirm died with the old process (its Future is gone, so an approve
    # frame would be silently dropped). Reset the stale busy status so the
    # session is usable again instead of stuck in WAITING_CONFIRM/RUNNING.
    if session.status in (SessionStatus.RUNNING, SessionStatus.WAITING_CONFIRM,
                          SessionStatus.COMPRESSING):
        logger.warning("resetting stale status=%s session=%s", session.status, session.id)
        session = await db.update_session_status(session.id, SessionStatus.WAITING_USER)
    try:
        return await build_runner(
            session,
            agent,
            db,
            registry,
            additional_prompt=session.additional_prompt,
            additional_prompt_path=session.additional_prompt_path,
        )
    except (ValueError, RuntimeError):
        logger.exception("rehydrate failed session=%s", session.id)
        await db.update_session_status(session.id, SessionStatus.ERROR)
        return None
