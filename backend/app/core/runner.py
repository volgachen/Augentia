import asyncio
import json
import logging
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import AsyncIterator, Awaitable, Callable

from app.adapters.base import BaseAgentAdapter, StreamEvent, StreamEventType
from app.db.interface import IAgentDatabase
from app.models.domain import SessionStatus

logger = logging.getLogger("augentia.runner")

_SUBSCRIBER_QUEUE_MAX = 256


@dataclass
class _InboxItem:
    content: str
    from_session_id: str | None = None
    # Validated image references for this turn ([{"ref", "detail"?}]); routers
    # check vision support before anything reaches the inbox.
    images: list[dict] | None = None
    # The console client's id for this message (POST /messages "client_id"),
    # echoed on the delivery receipt and on the USER frame so the client can
    # match what it sent to what was saved.
    client_id: str | None = None
    # Validated per-turn settings (max_steps, step_reminder_at, ...).
    turn_overrides: dict | None = None
    # Extra metadata for the turn's user row (e.g. plugin_label from a plugin).
    metadata: dict | None = None
    # Set for a manual compression job instead of a user turn: the loop runs
    # adapter.compress() and resolves this future with its result dict.
    compress_result: "asyncio.Future[dict] | None" = None
    # Manual compression options, passed to adapter.compress(**compress_options).
    compress_options: dict | None = None
    # Work that must run between turns (e.g. appending a joined branch's
    # result): the loop awaits job() and resolves job_result with its value.
    job: "Callable[[], Awaitable[object]] | None" = None
    job_result: "asyncio.Future | None" = None


class SessionRunner:
    """Owns a single adapter and serializes turns through it.

    The adapter contract is single-consumer (`send` then iterate `stream`),
    so we can't let WS handlers and HTTP handlers both drive it. The runner
    is the one consumer; everyone else is a producer (`submit`) or a
    subscriber (`subscribe`). This is what makes HTTP-initiated turns
    visible to dashboard WS clients.
    """

    def __init__(
        self,
        session_id: str,
        adapter: BaseAgentAdapter,
        db: IAgentDatabase,
    ) -> None:
        self._session_id = session_id
        self._adapter = adapter
        self._db = db
        self._inbox: asyncio.Queue[_InboxItem] = asyncio.Queue()
        # Console messages accepted for mid-turn delivery (runner.inject). The
        # adapter drains them at the start of its next model step; whatever it
        # could not deliver before the turn ended is moved back to the inbox
        # (see _requeue_injections), so an accepted message is never lost.
        self._injections: list[_InboxItem] = []
        self._subscribers: set[asyncio.Queue[StreamEvent | None]] = set()
        self._task: asyncio.Task | None = None
        self._turn_task: asyncio.Task | None = None
        # TOOL_CONFIRM events are broadcast-only (not persisted), so a client
        # that connects/reconnects while a tool is awaiting approval would never
        # see the confirm panel. Cache the currently-pending confirm events here
        # (keyed by call_id) and replay them to each new subscriber; cleared once
        # the human decides or the turn moves past the gate.
        self._pending_confirms: dict[str, StreamEvent] = {}
        # Called (no arguments, awaited in a task) after each turn ends,
        # whatever its outcome; build_runner sets it for fork-dispatch
        # branches so their result is joined back. Errors are only logged.
        self.on_turn_finished: "Callable[[], Awaitable[None]] | None" = None
        # Status events the adapter raises outside a turn (e.g. compressing
        # during a manual compression) go to this session's subscribers.
        if hasattr(adapter, "on_status"):
            adapter.on_status = self._broadcast
        if hasattr(adapter, "on_injection_delivered"):
            adapter.on_injection_delivered = self._injection_saved

    async def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._loop(), name=f"runner:{self._session_id}")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("runner task crashed during stop session=%s", self._session_id)
            self._task = None

        for q in list(self._subscribers):
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass
        self._subscribers.clear()
        self._pending_confirms.clear()

        try:
            await self._adapter.stop()
        except Exception:
            logger.exception("adapter.stop raised session=%s", self._session_id)

    async def submit(
        self,
        content: str,
        from_session_id: str | None = None,
        images: list[dict] | None = None,
        turn_overrides: dict | None = None,
        metadata: dict | None = None,
        client_id: str | None = None,
    ) -> None:
        await self._inbox.put(_InboxItem(
            content=content, from_session_id=from_session_id, images=images or None,
            turn_overrides=turn_overrides or None, metadata=metadata or None,
            client_id=client_id,
        ))

    async def inject(
        self,
        content: str,
        images: list[dict] | None = None,
        client_id: str | None = None,
    ) -> bool:
        """Accept a console message for delivery before the running turn's next
        model step. False when the turn cannot take it (not running, ending,
        waiting for a person, compressing): the caller then submits it as a
        normal queued turn instead. Nothing is accepted unless the adapter
        has taken it, and what it takes is re-queued if the turn ends first.
        """
        turn_task = self._turn_task
        if turn_task is None or turn_task.done():
            return False
        item = _InboxItem(content=content, images=images or None, client_id=client_id)
        self._injections.append(item)
        try:
            await self._adapter.inject(item.content, images=item.images, client_id=item.client_id)
        except Exception:
            self._injections.remove(item)
            logger.exception("mid-turn injection refused session=%s", self._session_id)
            return False
        return True

    @property
    def pending_injections(self) -> int:
        """Console messages accepted for this turn but not yet saved by it."""
        return len(self._injections)

    @property
    def queued_turns(self) -> int:
        """User turns waiting behind the running one, plus injections the
        turn did not deliver and that will run first."""
        waiting = sum(1 for item in list(self._inbox._queue)  # noqa: SLF001 — asyncio.Queue's deque
                      if item.job is None and item.compress_result is None)
        return waiting + len(self._injections)

    def _injection_saved(self, client_id: str | None, content: str) -> None:
        """The adapter saved an injected message: it is no longer pending."""
        for item in list(self._injections):
            if item.client_id == client_id and item.content == content:
                self._injections.remove(item)
                return

    def _requeue_injections(self) -> int:
        """Put injections the ended turn did not deliver back at the front of
        the inbox, in order, so they run as the next turns before anything
        that was queued behind them. Returns how many."""
        # The adapter may still hold copies it never drained (the turn ended
        # before its next pre_run_step); those are the same messages as the
        # runner's list, so drop them or the next turn would deliver them twice.
        self._adapter.release_injections()
        items, self._injections = self._injections, []
        kept: list[_InboxItem] = []
        while not self._inbox.empty():
            try:
                kept.append(self._inbox.get_nowait())
            except asyncio.QueueEmpty:  # pragma: no cover — raced with the loop
                break
        for item in items + kept:
            self._inbox.put_nowait(item)
        return len(items)

    async def persist_injections(self) -> int:
        """Save injections the adapter still holds as user rows now, before a
        stop discards the turn. Used by interrupt(): the messages were
        accepted, so they become part of the history (the turn_end of the
        cancelled turn is written after this, by the cancellation itself).
        Returns how many were saved. One that could not be saved stays
        pending, so the next turn still delivers it."""
        items = self._adapter.release_injections()
        saved = 0
        for item in items:
            try:
                await self._adapter.save_injected(item["content"], images=item.get("images"),
                                                  client_id=item.get("client_id"))
            except Exception:
                logger.exception("could not save injected message session=%s", self._session_id)
                continue
            self._injection_saved(item.get("client_id"), item["content"])
            saved += 1
        return saved

    async def run_between_turns(self, job: "Callable[[], Awaitable[object]]") -> object:
        """Queue `job` behind any pending turns and await its result.

        It runs on the session's loop, so never during a turn: rows it writes
        can't land between a turn's tool calls and their results.
        """
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        await self._inbox.put(_InboxItem(content="", job=job, job_result=future))
        return await future

    def broadcast(self, event: StreamEvent) -> None:
        """Send an event to this session's subscribers (not persisted)."""
        self._broadcast(event)

    @property
    def is_busy(self) -> bool:
        return self._turn_task is not None or not self._inbox.empty()

    @property
    def has_subscribers(self) -> bool:
        """A client websocket is attached to this runner.

        Callers that may stop the runner (e.g. reclaiming a finished branch)
        check this first: a subscriber holds this object for the life of its
        connection, so stopping it would leave that viewer silently dead.
        """
        return bool(self._subscribers)

    @property
    def has_turn(self) -> bool:
        """A turn is running or queued (between-turns jobs and compressions
        don't count: they wait their turn on the queue anyway)."""
        return self._turn_task is not None or any(
            item.job is None and item.compress_result is None
            for item in list(self._inbox._queue))  # noqa: SLF001 — asyncio.Queue's deque

    async def compress(self, **options) -> dict:
        """Queue a manual compression behind any pending turns and await it.

        options (since, instruction) go to the adapter's compress().
        """
        future: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
        await self._inbox.put(_InboxItem(content="", compress_result=future,
                                         compress_options=options))
        return await future

    async def cancel_turn(self) -> None:
        turn_task = self._turn_task
        if turn_task is not None and not turn_task.done():
            turn_task.cancel()
            with suppress(asyncio.CancelledError):
                await turn_task
        self._pending_confirms.clear()

    async def interrupt(self) -> dict:
        """Stop this session's work: the running turn and/or queued turns.

        The WS ``{"cancel": true}`` frame only cancels the turn that is
        running right now, because a person at the console can see that turn
        and nothing else. An agent steering another session from outside
        cannot see which of the queued messages is the one to keep, so this
        drops the queue too: "stop" from a steward means the session is idle
        when it returns, not "one turn later".

        Compressions and between-turns jobs stay queued: they must run for
        the history to stay consistent, and they do not run a model turn.

        Returns {"cancelled": bool, "dropped": int, "status": str}.
        """
        dropped = 0
        kept: list[_InboxItem] = []
        while not self._inbox.empty():
            try:
                item = self._inbox.get_nowait()
            except asyncio.QueueEmpty:  # pragma: no cover — raced with the loop
                break
            if item.job is None and item.compress_result is None:
                dropped += 1
            else:
                kept.append(item)
        cancelled = self._turn_task is not None and not self._turn_task.done()
        for item in kept:
            self._inbox.put_nowait(item)

        # Injections the running turn accepted but had not delivered yet are
        # not "queued turns": the console was told they were taken. Save them
        # as history before the turn is cancelled, so the cancelled turn's
        # turn_end follows them and nothing the user typed is lost. (Without
        # a running turn nothing can be held, but persist anyway: it is a
        # no-op then, and keeps "accepted means saved" unconditional.)
        try:
            await self.persist_injections()
        except Exception:
            logger.exception("could not persist injections before interrupt session=%s",
                             self._session_id)
        await self.cancel_turn()
        # A status left at RUNNING (or blocked on a confirm) with nothing
        # actually running is a lie the caller would read as "still working",
        # which is the opposite of what it asked for. Nothing of this session
        # is running any more, so settle it to idle. A status that is already
        # idle (WAITING_USER, ERROR, ...) is left as it is.
        if cancelled or dropped or await self._is_stale_busy():
            # The loop may still be finishing the cancelled turn; make the
            # stored status sure to read idle whatever it settles on.
            try:
                await self._db.update_session_status(
                    self._session_id, SessionStatus.WAITING_USER)
            except Exception:
                logger.exception("failed to mark session idle after interrupt session=%s",
                                 self._session_id)
        try:
            status = (await self._db.get_session(self._session_id)).status.value
        except Exception:
            status = "?"
        logger.info("interrupt session=%s cancelled=%s dropped=%d status=%s",
                    self._session_id, cancelled, dropped, status)
        return {"cancelled": cancelled, "dropped": dropped, "status": status}

    async def _is_stale_busy(self) -> bool:
        """The stored status says work is happening but nothing here is running.

        Only the statuses that claim activity count: a stale RUNNING or
        WAITING_CONFIRM after a crash or a backend restart. Idle ones
        (WAITING_USER, ERROR, COMPLETED, INITIALIZING) are not stale.
        """
        try:
            session = await self._db.get_session(self._session_id)
        except Exception:
            return False
        return session.status in (SessionStatus.RUNNING, SessionStatus.WAITING_CONFIRM,
                                  SessionStatus.COMPRESSING)

    async def resolve_decision(self, call_id: str, approved: bool, supplementary_msg: str = "") -> None:
        # Routed from a WS client's approve/deny frame. This resolves the adapter's
        # Future first. If a supplementary message is provided, we queue it as a
        # follow-up user message after the tool result. If denied without a message,
        # we signal to skip the next LLM call.
        self._pending_confirms.pop(call_id, None)
        await self._adapter.resolve_decision(call_id, approved, supplementary_msg)

    async def reload_config(self, config: dict) -> None:
        await self._adapter.reload_config(config)

    def current_system_prompt(self) -> str | None:
        return self._adapter.current_system_prompt()

    async def estimate_context_tokens(self) -> dict:
        """The live adapter's context estimate (see CAgentAdapter)."""
        return await self._adapter.estimate_context_tokens()

    async def turns_after_last_summary(self) -> int:
        """Completed turns after the last range_summary (see SessionAgent)."""
        return await self._adapter.turns_after_last_summary()

    async def merge_summaries(self) -> None:
        """Fold accumulated range summaries by tier (see CAgentAdapter)."""
        await self._adapter.merge_summaries()

    @property
    def compression_token_threshold(self) -> int | None:
        return self._adapter.compression_token_threshold

    async def set_system_prompt(self, system_prompt: str, prompt_id: str | None = None) -> None:
        """Swap the live adapter's system prompt; NotImplementedError if unsupported.

        prompt_id is the stored version it came from, recorded on later replies.
        """
        await self._adapter.set_system_prompt(system_prompt)
        self._adapter.system_prompt_id = prompt_id

    def _remember_confirm(self, event: StreamEvent) -> None:
        # event.data is JSON: {"call_id", "name", "args"}. Key the cache by
        # call_id so a resolved/expired confirm can be dropped individually.
        try:
            call_id = json.loads(event.data).get("call_id")
        except (ValueError, TypeError):
            call_id = None
        if call_id:
            self._pending_confirms[call_id] = event

    @asynccontextmanager
    async def subscribe(self) -> AsyncIterator[AsyncIterator[StreamEvent]]:
        q: asyncio.Queue[StreamEvent | None] = asyncio.Queue(maxsize=_SUBSCRIBER_QUEUE_MAX)
        self._subscribers.add(q)
        # Replay any pending confirm so a (re)connecting client can render the
        # approval panel immediately instead of only seeing WAITING_CONFIRM.
        for ev in self._pending_confirms.values():
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                pass
        try:
            yield self._iter(q)
        finally:
            self._subscribers.discard(q)

    async def _iter(self, q: asyncio.Queue[StreamEvent | None]) -> AsyncIterator[StreamEvent]:
        while True:
            ev = await q.get()
            if ev is None:
                return
            yield ev

    def _broadcast(self, event: StreamEvent) -> None:
        # TOOL_MESSAGE is an internal persistence event for OpenAI-native tool
        # result messages. ASSISTANT_MESSAGE is now also sent to UI subscribers so
        # the frontend receives content and tool_calls as one assistant payload,
        # matching restored websocket history after a backend restart.
        if event.type == StreamEventType.TOOL_MESSAGE:
            return
        for q in list(self._subscribers):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                logger.warning(
                    "subscriber queue full session=%s dropping %s",
                    self._session_id, event.type,
                )

    async def _run_compress(self, future: "asyncio.Future[dict]", options: dict) -> None:
        # Runs on the loop like a turn, so it never overlaps one. CAgent's
        # compress_session flips RUNNING/IDLE itself; DB status follows it.
        try:
            result = await self._adapter.compress(**options)
        except asyncio.CancelledError:
            if not future.done():
                future.cancel()
            raise
        except Exception as e:
            logger.exception("manual compression crashed session=%s", self._session_id)
            result = {"status": "failed", "reason": str(e)}
            await self._db.update_session_status(self._session_id, SessionStatus.WAITING_USER)
        if not future.done():
            future.set_result(result)

    async def _loop(self) -> None:
        while True:
            item = await self._inbox.get()
            if item.compress_result is not None:
                await self._run_compress(item.compress_result, item.compress_options or {})
                continue
            if item.job is not None:
                await self._run_job(item)
                continue
            await self._db.update_session_status(self._session_id, SessionStatus.RUNNING)
            self._turn_task = asyncio.create_task(
                self._run_turn(item), name=f"turn:{self._session_id}"
            )
            try:
                await self._turn_task
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                await self._db.update_session_status(
                    self._session_id, SessionStatus.WAITING_USER
                )
                self._broadcast(StreamEvent(type=StreamEventType.DONE, data="cancelled"))
            except Exception as e:
                logger.exception("runner turn crashed session=%s", self._session_id)
                self._broadcast(StreamEvent(type=StreamEventType.ERROR, data=str(e)))
                try:
                    await self._db.update_session_status(self._session_id, SessionStatus.ERROR)
                except Exception:
                    logger.exception("failed to mark session ERROR session=%s", self._session_id)
            finally:
                self._turn_task = None
                # What the turn did not deliver runs next, before the turns
                # queued behind it (see _requeue_injections).
                if self._requeue_injections():
                    self._broadcast(StreamEvent(type=StreamEventType.STATUS, data="session_changed"))
                self._after_turn()

    def _after_turn(self) -> None:
        callback = self.on_turn_finished
        if callback is None:
            return

        async def run() -> None:
            try:
                await callback()
            except Exception:
                logger.exception("on_turn_finished failed session=%s", self._session_id)

        asyncio.get_running_loop().create_task(run(), name=f"after-turn:{self._session_id}")

    async def _run_job(self, item: _InboxItem) -> None:
        future = item.job_result
        try:
            result = await item.job()
        except asyncio.CancelledError:
            if future is not None and not future.done():
                future.cancel()
            raise
        except Exception as e:
            logger.exception("between-turns job failed session=%s", self._session_id)
            if future is not None and not future.done():
                future.set_exception(e)
            return
        if future is not None and not future.done():
            future.set_result(result)

    async def _run_turn(self, item: _InboxItem) -> None:
        # The adapter (CAgentAdapter) persists every conversation row through
        # its Store and broadcasts the turn's USER event itself, carrying the
        # saved row id; the runner relays its events and tracks status. A
        # message from another session has the from-session prefix baked into
        # the delivered text (the model reads who sent it). Plugins write
        # their own text, so their source ("plugin:<id>") is passed alongside
        # instead and only lands in the row's from_session_id.
        from_plugin = bool(item.from_session_id and item.from_session_id.startswith("plugin:"))
        delivered = (
            f"[from-session:{item.from_session_id}] {item.content}"
            if item.from_session_id and not from_plugin
            else item.content
        )
        saw_native_messages = False
        errored = False
        awaiting_confirm = False
        send_kwargs: dict = {}
        if item.images:
            send_kwargs["images"] = item.images
        if item.turn_overrides:
            send_kwargs["turn_overrides"] = item.turn_overrides
        if item.metadata:
            send_kwargs["metadata"] = item.metadata
        if from_plugin:
            send_kwargs["source"] = item.from_session_id
        await self._adapter.send(delivered, **send_kwargs)
        # The adapter's own USER frame for this turn's input carries the saved
        # row id but not the console client_id (it does not know it). Tag the
        # first such frame so a console can match what it sent to the saved
        # row, whether the message was queued outright or re-queued after the
        # turn that first took it ended. Later USER frames (injections the
        # turn delivers) carry their own client_ids and are left alone, as is
        # the approval note's frame, which has no message_id.
        own_user_tagged = item.client_id is None
        async for event in self._adapter.stream():
            if (not own_user_tagged and event.type == StreamEventType.USER
                    and event.message_id is not None and event.client_id is None):
                event = event.model_copy(update={"client_id": item.client_id})
                own_user_tagged = True
            should_broadcast = True
            # Reflect a pending confirm in the session status so the
            # dashboard shows "waiting for approval"; flip back to RUNNING
            # once the gate clears (the tool result or next event arrives).
            if event.type == StreamEventType.TOOL_CONFIRM:
                awaiting_confirm = True
                self._remember_confirm(event)
                await self._db.update_session_status(
                    self._session_id, SessionStatus.WAITING_CONFIRM
                )
            elif awaiting_confirm:
                awaiting_confirm = False
                # The confirm has cleared (user made a decision or tool executed).
                # Don't clear _pending_confirms here — resolve_decision already
                # removed the entry when the user approved/denied. If we clear here,
                # a disconnect before TOOL_RESULT arrives would prevent replay on
                # reconnect.
                await self._db.update_session_status(
                    self._session_id, SessionStatus.RUNNING
                )
            if event.type == StreamEventType.ASSISTANT_MESSAGE:
                saw_native_messages = True
            elif event.type == StreamEventType.TEXT and saw_native_messages:
                # The assistant message already carries this text.
                should_broadcast = False
            elif event.type == StreamEventType.ERROR:
                errored = True
            if should_broadcast:
                self._broadcast(event)

        if errored:
            await self._db.update_session_status(self._session_id, SessionStatus.ERROR)
        else:
            await self._db.update_session_status(self._session_id, SessionStatus.WAITING_USER)
