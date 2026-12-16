"""Steward: tools for one agent to watch and steer other agent sessions.

The tools talk to Augentia over HTTP, so they work across several backends
(``base_url``s), not just this one. Each tool takes an optional ``endpoint``
(a configured name) or ``base_url`` (a URL), and falls back to the default
endpoint.

    steward__endpoints                  which endpoints are configured
    steward__list_sessions              all sessions, optionally per endpoint
    steward__session_status             one session's state + last activity
    steward__get_last_message           one session's newest input and its answer
    steward__get_user_messages          every user input in a session
    steward__show_text_responses        one turn's text output, step by step
    steward__show_tool_calls            one turn's (or one step's) tool calls
    steward__send_message               send a message to a session
    steward__stop_session               stop a session's running/queued turns
    steward__close_session              close a session for good (needs a handover doc)

Turn indexing is deliberately 1-based over *user input* only: summaries the
engine wrote, and tool output, never shift the number you used last time.
"""

from __future__ import annotations

import json
import os
from typing import Any
from urllib.parse import quote

from app.plugins.sdk import Plugin, ToolContext, tool

from . import format as fmt
from . import transcript as tx
from .client import ApiError, Client

_ENDPOINT_PROPS = {
    "endpoint": {
        "type": "string",
        "description": "Name of a configured endpoint (see steward__endpoints). "
                       "Defaults to the plugin's default_endpoint.",
    },
    "base_url": {
        "type": "string",
        "description": "An http(s) URL of an Augentia backend, instead of an endpoint name.",
    },
}

_ID_PROP = {
    "session_id": {
        "type": "string",
        "description": "Session id, a unique id prefix, or an exact title.",
    },
}

_MAX_TURN_CHARS = 20000

# A close cancels whatever the session is doing outright, so close_session
# refuses these and asks for stop_session first.
_BUSY_STATUSES = frozenset({"RUNNING", "INITIALIZING", "COMPRESSING", "WAITING_CONFIRM"})


def _as_int(value, name: str) -> int:
    """A tool argument as an int; a non-number is the model's mistake, not a crash."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a whole number, got {value!r}")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a whole number, got {value!r}") from None


def _client(ctx: ToolContext) -> Client:
    return Client.from_config(ctx.global_config)


def _target(ctx: ToolContext, endpoint: str | None, base_url: str | None):
    """(client, endpoint, None) or (None, None, error text).

    A misspelt endpoint name is the model's typo, not a crash: it becomes a
    tool result it can read and correct.
    """
    client = _client(ctx)
    try:
        return client, client.resolve(endpoint, base_url), None
    except ApiError as e:
        return None, None, f"Error: {e}"


def _index_prop(description: str) -> dict:
    return {"type": "integer", "minimum": 1, "description": description}


class StewardPlugin(Plugin):
    # ---- endpoints ----

    @tool(
        "endpoints",
        description=(
            "List the Augentia backends this plugin can reach (name, base_url, "
            "default, whether a token is set). Call this first when you are not "
            "sure which `endpoint` values are valid. Takes no parameters."
        ),
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        requires_approval=False,
    )
    async def endpoints(self, ctx: ToolContext) -> str:
        client = _client(ctx)
        lines = [f"{len(client.endpoints)} endpoint(s) configured:", client.describe()]
        try:
            default = client.default()
            health = await client.get(default, "/health")
            lines.append(f"default endpoint health: {json.dumps(health, ensure_ascii=False)}")
        except ApiError as e:
            lines.append(f"default endpoint unreachable: {e}")
        return "\n".join(lines)

    # ---- reading ----

    @tool(
        "list_sessions",
        description=(
            "List sessions on an endpoint: id, title, agent, status, last activity, "
            "and dispatch bookkeeping (pending_joins / failed_joins). Use it to find "
            "the session id for the other tools. Read-only.\n\n"
            "status RUNNING/INITIALIZING/COMPRESSING means work in progress; "
            "WAITING_USER only means its last turn ended (done, asking, or failed — "
            "read the messages to tell); WAITING_CONFIRM needs a human approval."
        ),
        parameters={
            "type": "object",
            "properties": {
                **_ENDPOINT_PROPS,
                "status": {
                    "type": "string",
                    "description": "Only sessions with this status (case-insensitive).",
                },
                "query": {
                    "type": "string",
                    "description": "Only sessions whose title or id contains this text.",
                },
                "limit": {
                    "type": "integer", "minimum": 1, "maximum": 200, "default": 50,
                    "description": "How many sessions to list (newest activity first).",
                },
            },
            "additionalProperties": False,
        },
        requires_approval=False,
    )
    async def list_sessions(self, ctx: ToolContext, endpoint: str | None = None,
                            base_url: str | None = None, status: str | None = None,
                            query: str | None = None, limit: int = 50) -> str:
        client, ep, error = _target(ctx, endpoint, base_url)
        if error:
            return error
        try:
            rows = await client.sessions(ep)
        except ApiError as e:
            return f"Error: {e}"

        if status:
            wanted = status.strip().upper()
            rows = [s for s in rows if str(s.get("status") or "").upper() == wanted]
        if query:
            needle = query.strip().lower()
            rows = [s for s in rows
                    if needle in str(s.get("title") or "").lower()
                    or needle in str(s.get("id") or "").lower()]
        rows.sort(key=lambda s: str(s.get("last_message_at") or s.get("created_at") or ""),
                  reverse=True)
        try:
            limit = max(1, min(_as_int(limit, "limit"), 200))
        except ValueError as e:
            return f"Error: {e}"
        rows = rows[:limit]
        if not rows:
            return f"{ep.label}: no session matches."

        lines = [f"{ep.label}: {len(rows)} session(s), newest activity first", ""]
        for s in rows:
            lines.append(f"- {s.get('id')}  {s.get('title') or '(untitled)'}")
            lines.append(f"  agent={s.get('agent_id') or '?'} "
                         f"status={s.get('status') or '?'} "
                         f"last_message_at={s.get('last_message_at') or '-'}")
            extra = []
            if s.get("pending_joins"):
                extra.append(f"pending_joins={s['pending_joins']}")
            if s.get("failed_joins"):
                extra.append(f"failed_joins={s['failed_joins']}")
            if s.get("dispatch_mode"):
                extra.append("dispatch_mode=on")
            if s.get("parent_session_id"):
                extra.append(f"parent={s['parent_session_id']}")
            if extra:
                lines.append("  " + " ".join(extra))
            if s.get("working_dir"):
                lines.append(f"  cwd={s['working_dir']}")
        return "\n".join(lines)

    @tool(
        "session_status",
        description=(
            "One session's current state: status (with what it means), title, agent, "
            "working dir, timestamps, dispatch bookkeeping, and — unless verbose is "
            "false — a compact digest of its turns (how many user turns and steps, "
            "and what the last turn's answer says). Read-only.\n\n"
            "This is the cheapest way to answer 'is it still working?' before "
            "pulling a whole transcript."
        ),
        parameters={
            "type": "object",
            "properties": {
                **_ENDPOINT_PROPS,
                **_ID_PROP,
                "verbose": {
                    "type": "boolean", "default": True,
                    "description": "Include the turn digest (needs one extra request).",
                },
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
        requires_approval=False,
    )
    async def session_status(self, ctx: ToolContext, session_id: str,
                             endpoint: str | None = None, base_url: str | None = None,
                             verbose: bool = True) -> str:
        client, ep, error = _target(ctx, endpoint, base_url)
        if error:
            return error
        try:
            session = await client.session(ep, session_id)
        except ApiError as e:
            if e.status != 404:
                return f"Error: {e}"
            try:
                resolved = await client.resolve_session_id(ep, session_id)
                session = await client.session(ep, resolved)
            except ApiError as inner:
                return f"Error: {inner}"
        transcript = None
        if verbose:
            try:
                transcript = tx.build(await client.messages(ep, str(session.get("id"))))
            except ApiError:
                transcript = None
        head = fmt.render_session_head(ep.label, session, transcript)
        if transcript is not None:
            head += "\n" + fmt.render_last_message(transcript, max_chars=600)
        return head

    @tool(
        "get_last_message",
        description=(
            "The newest user turn of a session: what was asked (including who "
            "sent it, if it came from another session) and the final text answer "
            "of that turn, plus the session status. Flags it when the answer looks "
            "like a question waiting on a human. Read-only.\n\n"
            "This is the tool to call on a WAITING_USER session to decide whether "
            "it finished, is asking, or failed."
        ),
        parameters={
            "type": "object",
            "properties": {
                **_ENDPOINT_PROPS,
                **_ID_PROP,
                "max_chars": {
                    "type": "integer", "minimum": 200, "maximum": 60000, "default": 4000,
                    "description": "Per-part character cap.",
                },
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
        requires_approval=False,
    )
    async def get_last_message(self, ctx: ToolContext, session_id: str,
                               endpoint: str | None = None, base_url: str | None = None,
                               max_chars: int = 4000) -> str:
        client, ep, error = _target(ctx, endpoint, base_url)
        if error:
            return error
        try:
            sid, rows = await client.messages_for(ep, session_id)
            session = await client.session(ep, sid)
        except ApiError as e:
            return f"Error: {e}"
        transcript = tx.build(rows)
        head = fmt.render_session_head(ep.label, session, transcript)
        return head + "\n\n" + fmt.render_last_message(
            transcript, max_chars=max(200, min(_as_int(max_chars, "max_chars"), 60000)))

    @tool(
        "get_user_messages",
        description=(
            "All user inputs of a session, oldest first, each numbered (#1, #2, …). "
            "These numbers are the `turn` arguments the other tools take. Engine "
            "summaries are excluded by default (include_summaries=true shows them "
            "instead of the input). Read-only.\n\n"
            "Use last_n to see only the most recent inputs of a long session."
        ),
        parameters={
            "type": "object",
            "properties": {
                **_ENDPOINT_PROPS,
                **_ID_PROP,
                "last_n": {
                    "type": "integer", "minimum": 1, "maximum": 500,
                    "description": "Only the newest N inputs (default: all).",
                },
                "max_chars": {
                    "type": "integer", "minimum": 100, "maximum": 20000, "default": 1500,
                    "description": "Per-message character cap.",
                },
                "include_summaries": {
                    "type": "boolean", "default": False,
                    "description": "Also list engine summaries (they are not turn numbers).",
                },
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
        requires_approval=False,
    )
    async def get_user_messages(self, ctx: ToolContext, session_id: str,
                                endpoint: str | None = None, base_url: str | None = None,
                                last_n: int | None = None, max_chars: int = 1500,
                                include_summaries: bool = False) -> str:
        client, ep, error = _target(ctx, endpoint, base_url)
        if error:
            return error
        try:
            sid, rows = await client.messages_for(ep, session_id)
        except ApiError as e:
            return f"Error: {e}"
        transcript = tx.build(rows)
        turns = transcript.inputs()
        if not turns:
            return f"{ep.label} / {sid}: no user input in this session yet."
        try:
            shown = turns[-max(1, _as_int(last_n, "last_n")):] if last_n is not None else turns
            limit = max(100, min(_as_int(max_chars, "max_chars"), 20000))
        except ValueError as e:
            return f"Error: {e}"
        lines = [f"{ep.label} / {sid}: {len(turns)} user turn(s)"
                 + (f", showing the newest {len(shown)}" if last_n else "")
                 + ", oldest first:"]
        for turn in shown:
            sender = f" from={turn.sender}" if turn.sender else ""
            lines.append(f"\n#{turn.number}{sender} at={turn.at or '?'}")
            lines.append(tx.clip(turn.text, limit) or "(empty)")
        if include_summaries:
            summaries = [t for t in transcript.turns if not t.is_input]
            if summaries:
                lines.append(f"\nEngine summaries in this transcript ({len(summaries)}):")
                for turn in summaries:
                    lines.append(f"  [{turn.kind}] at={turn.at or '?'} "
                                 f"{tx.one_line(turn.text, 200)}")
        return "\n".join(lines)

    @tool(
        "show_text_responses",
        description=(
            "One turn's text output, step by step, oldest first. A step is one model "
            "call inside the turn; tool-only steps are counted but not dumped. Use "
            "this to read what an agent said (its plan, its report, its question) "
            "without pulling tool output. Read-only.\n\n"
            "`turn` is the 1-based number from get_user_messages; omit it for the "
            "last turn."
        ),
        parameters={
            "type": "object",
            "properties": {
                **_ENDPOINT_PROPS,
                **_ID_PROP,
                "turn": _index_prop("Which user turn (1-based). Default: the last one."),
                "max_chars": {
                    "type": "integer", "minimum": 200, "maximum": 60000, "default": 6000,
                    "description": "Character cap per step's text.",
                },
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
        requires_approval=False,
    )
    async def show_text_responses(self, ctx: ToolContext, session_id: str,
                                  endpoint: str | None = None, base_url: str | None = None,
                                  turn: int | None = None, max_chars: int = 6000) -> str:
        client, ep, error = _target(ctx, endpoint, base_url)
        if error:
            return error
        try:
            sid, rows = await client.messages_for(ep, session_id)
        except ApiError as e:
            return f"Error: {e}"
        transcript = tx.build(rows)
        try:
            index = _as_int(turn, "turn") if turn is not None else None
            picked = (transcript.turn(index) if index is not None
                      else transcript.turn(len(transcript.inputs())))
            limit = max(200, min(_as_int(max_chars, "max_chars"), 60000))
        except (IndexError, ValueError) as e:
            return f"Error: {ep.label} / {sid}: {e}"
        return f"{ep.label} / {sid}\n" + fmt.render_text_steps(picked, max_chars=limit)

    @tool(
        "show_tool_calls",
        description=(
            "The tool calls of one turn (or one step of it): name, arguments summary, "
            "and the result of each, in order. This is how you judge what an agent "
            "actually did — which files it touched, which commands it ran, which "
            "tests it executed — as opposed to what it claims. Read-only.\n\n"
            "`turn` is the 1-based number from get_user_messages (default: the last "
            "turn); `step` narrows to one step of that turn."
        ),
        parameters={
            "type": "object",
            "properties": {
                **_ENDPOINT_PROPS,
                **_ID_PROP,
                "turn": _index_prop("Which user turn (1-based). Default: the last one."),
                "step": _index_prop("Only this step of the turn (1-based)."),
                "max_chars": {
                    "type": "integer", "minimum": 200, "maximum": 60000, "default": 2000,
                    "description": "Character cap per tool result.",
                },
                "total_chars": {
                    "type": "integer", "minimum": 1000, "maximum": 200000, "default": 30000,
                    "description": "Budget for the whole reply. Calls beyond it are listed "
                                   "by step number only; read those with step=<n>.",
                },
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
        requires_approval=False,
    )
    async def show_tool_calls(self, ctx: ToolContext, session_id: str,
                             endpoint: str | None = None, base_url: str | None = None,
                             turn: int | None = None, step: int | None = None,
                             max_chars: int = 2000, total_chars: int = 30000) -> str:
        client, ep, error = _target(ctx, endpoint, base_url)
        if error:
            return error
        try:
            sid, rows = await client.messages_for(ep, session_id)
        except ApiError as e:
            return f"Error: {e}"
        transcript = tx.build(rows)
        try:
            index = _as_int(turn, "turn") if turn is not None else None
            picked = (transcript.turn(index) if index is not None
                      else transcript.turn(len(transcript.inputs())))
            only_step = _as_int(step, "step") if step is not None else None
            limit = max(200, min(_as_int(max_chars, "max_chars"), 60000))
            budget = max(1000, min(_as_int(total_chars, "total_chars"), 200000))
        except (IndexError, ValueError) as e:
            return f"Error: {ep.label} / {sid}: {e}"
        return f"{ep.label} / {sid}\n" + fmt.render_tool_calls(
            picked, step=only_step, max_chars=limit, total_chars=budget)

    @tool(
        "overview",
        description=(
            "A digest of several sessions at once, grouped into 'needs you', "
            "'in flight' and 'idle / finished': status, last activity, and whether "
            "the last turn looks like it asks you something. This is the fastest "
            "way to answer 'what is going on right now across my work'. Read-only.\n\n"
            "Pass ids to look at specific sessions; without ids it covers the "
            "newest `limit` sessions on the endpoint."
        ),
        parameters={
            "type": "object",
            "properties": {
                **_ENDPOINT_PROPS,
                "ids": {
                    "type": "array", "items": {"type": "string"},
                    "description": "Session ids (or id prefixes/titles) to include.",
                },
                "limit": {
                    "type": "integer", "minimum": 1, "maximum": 50, "default": 15,
                    "description": "How many recent sessions to scan when ids is empty.",
                },
            },
            "additionalProperties": False,
        },
        requires_approval=False,
    )
    async def overview(self, ctx: ToolContext, endpoint: str | None = None,
                       base_url: str | None = None, ids: list[str] | None = None,
                       limit: int = 15) -> str:
        client, ep, error = _target(ctx, endpoint, base_url)
        if error:
            return error
        try:
            if ids:
                sessions = []
                for raw in ids:
                    try:
                        sid = await client.resolve_session_id(ep, raw)
                        sessions.append(await client.session(ep, sid))
                    except ApiError:
                        sessions.append({"id": raw, "title": "(not found)", "status": "?"})
            else:
                rows = await client.sessions(ep)
                rows.sort(key=lambda s: str(s.get("last_message_at")
                                            or s.get("created_at") or ""), reverse=True)
                sessions = rows[:max(1, min(_as_int(limit, "limit"), 50))]
        except ApiError as e:
            return f"Error: {e}"

        pairs: list[tuple[dict, tx.Transcript | None]] = []
        for session in sessions:
            transcript = None
            if str(session.get("status")) != "?":
                try:
                    transcript = tx.build(await client.messages(ep, str(session.get("id"))))
                except ApiError:
                    transcript = None
            pairs.append((session, transcript))
        return fmt.render_overview(ep.label, pairs)

    # ---- writing ----

    @tool(
        "send_message",
        description=(
            "Send a message to a session on an endpoint. Ask for a status update, "
            "relay a decision, or request a fix. The message is queued and this "
            "returns immediately; the target's reply arrives later (poll with "
            "get_last_message). Your session id is attached, so the target sees "
            "[from-session:<your id>] and can answer you with session_send.\n\n"
            "A stopped session is restarted automatically; a session in dispatch "
            "mode runs the message in a new branch and joins the result back."
        ),
        parameters={
            "type": "object",
            "properties": {
                **_ENDPOINT_PROPS,
                **_ID_PROP,
                "content": {"type": "string", "description": "The message text."},
                "from_session_id": {
                    "type": "string",
                    "description": "Sender id to record (defaults to this session). "
                                   "Set it when forwarding a decision on someone's behalf.",
                },
            },
            "required": ["session_id", "content"],
            "additionalProperties": False,
        },
        requires_approval=True,
    )
    async def send_message(self, ctx: ToolContext, session_id: str, content: str,
                           endpoint: str | None = None, base_url: str | None = None,
                           from_session_id: str | None = None) -> str:
        if not (content or "").strip():
            return "Error: content must not be empty."
        client, ep, error = _target(ctx, endpoint, base_url)
        if error:
            return error
        try:
            sid = await client.resolve_session_id(ep, session_id)
            body: dict[str, Any] = {"content": content}
            sender = from_session_id or ctx.session_id
            if sender:
                body["from_session_id"] = sender
            result = await client.post(ep, f"/api/v1/sessions/{sid}/messages", body)
        except ApiError as e:
            return f"Error: {e}"
        result = result if isinstance(result, dict) else {}
        if result.get("status") == "dispatched":
            return (f"Delivered to {sid} on {ep.name} ({len(content)} chars); dispatch mode, "
                    f"branch {result.get('branch_session_id')} joined back when it ends.")
        if result.get("status") == "added":
            return f"Added to {sid} on {ep.name} as context only ({len(content)} chars)."
        return f"Delivered to {sid} on {ep.name} ({len(content)} chars, queued)."

    @tool(
        "stop_session",
        description=(
            "Stop a session's work: cancel the turn that is running and, by "
            "default, drop the turns queued behind it, so the session is idle "
            "when this returns. The stopped turn keeps whatever it already "
            "wrote to disk; the conversation stays valid and the session can be "
            "given new work right away.\n\n"
            "Use it when a task is going the wrong way, is stuck, or is no "
            "longer wanted — not as a way to ask for a status update (that is "
            "send_message). A stopped turn usually says nothing useful "
            "afterwards, so say why you stopped it yourself when you report to "
            "the user.\n\n"
            "Body of the answer: whether a running turn was cancelled, how many "
            "queued turns were dropped, and the session's status afterwards."
        ),
        parameters={
            "type": "object",
            "properties": {
                **_ENDPOINT_PROPS,
                **_ID_PROP,
                "drop_queued": {
                    "type": "boolean", "default": True,
                    "description": "false: cancel only the running turn and let queued "
                                   "messages run afterwards.",
                },
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
        requires_approval=True,
    )
    async def stop_session(self, ctx: ToolContext, session_id: str,
                           endpoint: str | None = None, base_url: str | None = None,
                           drop_queued: bool = True) -> str:
        client, ep, error = _target(ctx, endpoint, base_url)
        if error:
            return error
        try:
            sid = await client.resolve_session_id(ep, session_id)
            result = await client.post(ep, f"/api/v1/sessions/{sid}/interrupt",
                                       {"drop_queued": bool(drop_queued)})
        except ApiError as e:
            if e.status == 404:
                return f"Error: {e}"
            if e.status == 405:
                return (f"Error: {ep.name} does not have POST /sessions/{{id}}/interrupt "
                        f"(older backend); upgrade that Augentia to stop sessions here.")
            return f"Error: {e}"
        result = result if isinstance(result, dict) else {}
        cancelled = bool(result.get("cancelled"))
        dropped = int(result.get("dropped") or 0)
        status = result.get("status") or "?"
        if not cancelled and not dropped:
            note = result.get("detail") or "nothing was running"
            return (f"{sid} on {ep.name} was not running ({note}); status={status}. "
                    f"Use send_message if you meant to give it work.")
        parts = []
        if cancelled:
            parts.append("cancelled the running turn")
        if dropped:
            parts.append(f"dropped {dropped} queued turn(s)")
        return (f"{sid} on {ep.name}: " + ", ".join(parts) + f"; status now {status}.")

    @tool(
        "close_session",
        description=(
            "Close (soft-delete) a session: it stops taking work for good. "
            "Closing is IRREVERSIBLE. Afterwards every read of it — session_status, "
            "get_last_message, show_tool_calls, list_subagents, list_sessions — "
            "answers 404, exactly as if it had never existed. The backend keeps "
            "the rows but exposes no way to read them, so the handover document "
            "is the only record left of what the session did.\n\n"
            "Think of it as a resignation: before you call this, have the session "
            "write a handover document (send_message), read it yourself, and only "
            "then close. `handover_path` must point at that document on THIS "
            "machine (the orchestrator's side), even for a remote `endpoint`.\n\n"
            "Refused, and nothing is closed, when: the session does not exist or "
            "is already closed; its status is RUNNING, INITIALIZING, COMPRESSING "
            "or WAITING_CONFIRM (stop it first and wait); it still has open "
            "child sessions (their ids and titles are listed — close or hand "
            "those over first); the handover file is missing or empty; or the "
            "target is the calling session itself.\n\n"
            "Answer: the closed session's id and title, its status just before "
            "closing, and the handover path. Put that path in sessions.md."
        ),
        parameters={
            "type": "object",
            "properties": {
                **_ENDPOINT_PROPS,
                **_ID_PROP,
                "handover_path": {
                    "type": "string",
                    "description": "Absolute path of the handover document for this "
                                   "session, on this machine. It must already exist "
                                   "and be non-empty; closing is refused otherwise.",
                },
            },
            "required": ["session_id", "handover_path"],
            "additionalProperties": False,
        },
        requires_approval=True,
    )
    async def close_session(self, ctx: ToolContext, session_id: str, handover_path: str,
                            endpoint: str | None = None, base_url: str | None = None) -> str:
        if not (session_id or "").strip():
            return "Error: session_id must not be empty."
        client, ep, error = _target(ctx, endpoint, base_url)
        if error:
            return error

        # a. The session must exist and be open. resolve_session_id only ever
        #    looks at GET /sessions, which leaves closed sessions out, so a
        #    closed id fails here with the same 404 as an unknown one.
        try:
            sid = await client.resolve_session_id(ep, session_id)
            session = await client.session(ep, sid)
        except ApiError as e:
            return f"Error: {e}"

        # e. Not the caller itself. Checked before anything else that would
        #    let a session talk itself into closing the one that runs it.
        if ctx.session_id and sid == ctx.session_id:
            return (f"Error: {sid} is the calling session; a session cannot close itself.")

        # b. Not busy. A close cancels a running turn outright (the single
        #    DELETE does not skip busy sessions the way /close-before does),
        #    so busy means: stop it first, let it settle, then close.
        status = str(session.get("status") or "?")
        if status in _BUSY_STATUSES:
            return (f"Error: {sid} ({session.get('title') or 'untitled'}) is {status}; "
                    "closing it now would cancel the turn it is in. Stop it with "
                    "stop_session, wait until it is WAITING_USER or COMPLETED, then close.")

        # c. No open child sessions. Closing does not cascade: the children
        #    would stay alive with a parent_session_id pointing at a closed
        #    session, and nothing would show they belong together any more.
        rows = await client.sessions(ep)
        children = [r for r in rows if r.get("parent_session_id") == sid]
        if children:
            listing = "\n".join(
                f"  - {r.get('id')}  {r.get('title') or 'untitled'}  ({r.get('status')})"
                for r in children)
            return (f"Error: {sid} ({session.get('title') or 'untitled'}) still has "
                    f"{len(children)} open child session(s); close or hand those over "
                    f"first. Closing does not cascade.\n{listing}")

        # d. The handover document must exist and be non-empty. Checked on this
        #    machine whatever the endpoint: the document lives on the
        #    orchestrator's side, not the backend's.
        if not os.path.isabs(handover_path):
            return (f"Error: handover_path must be absolute, got {handover_path!r}.")
        if not os.path.isfile(handover_path):
            return (f"Error: handover document not found: {handover_path}. Have the session "
                    "write it (send_message) and read it before closing.")
        if os.path.getsize(handover_path) == 0:
            return f"Error: handover document is empty: {handover_path}."

        try:
            await client.delete(ep, f"/api/v1/sessions/{quote(sid, safe='')}")
        except ApiError as e:
            return f"Error: {e}"

        return (f"Closed {sid} on {ep.name}: \"{session.get('title') or 'untitled'}\" "
                f"(status was {status}); handover at {handover_path}. "
                "Every read of it returns 404 from now on; the handover document is "
                "the only record.")
