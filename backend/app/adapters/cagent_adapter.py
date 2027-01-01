"""CAgent-backed tool-use adapter: the engine behind every tool_use session.

The agent loop runs on CAgent's ``run_turn`` (persist-first history, paired
tool results, cooperative interruption, turn-end marks). This adapter bridges
it onto Augentia's adapter/stream contract:

- ``stream()`` runs one ``run_turn`` as a background task and yields StreamEvents
  from a bounded queue (backpressure: the loop blocks until the consumer drains).
- The dynamic agent class (see cagent_agent) routes every tool call through
  ``gate_tool_call``: permission policy, human confirmation via TOOL_CONFIRM +
  a Future resolved by ``resolve_decision``, and supplementary instructions
  queued on ``ctx.pending_messages``.
- ``on_event`` (step_end) turns saved messages into the event stream clients
  read: ASSISTANT_MESSAGE / TEXT / TOOL_MESSAGE / TOOL_RESULT. The assistant
  message is announced from the gate before its first tool call so the confirm
  panel appears before the call runs.
- The adapter persists its own messages through AugentiaStore and broadcasts
  each turn's USER event itself; the runner only relays events.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from datetime import datetime

from openai import AsyncOpenAI

from cagent import Image, ToolResult, relocate_tool_images

from app.adapters.base import BaseAgentAdapter, StreamEvent, StreamEventType
from app.adapters.cagent_agent import make_agent_class, with_turn_overrides
from app.adapters.cagent_store import AugentiaStore, _wire_tool_calls
from app.adapters import plugin_hooks
from app.adapters.model_params import (
    DEFAULT_API_FORMAT, resolve_model_params, validate_api_format,
)
from app.adapters.openai_client import get_shared_client
from app.models.domain import MessageRole
from app.adapters.tools.base import (  # noqa: F401 — BaseTool for type hints
    IMAGE_OMITTED_MARKER, BaseTool, ToolOutput,
)
from app.adapters.tools.permissions import decide_tool_permission
from app.adapters.tools.registry import resolve_tools
from app.core import attachments
from app.plugins.hooks import HookFailed, HookRejected, HookRunner
from app.plugins.host import get_plugin_host
from app.plugins.sdk import IncomingMessage, ModelRequest, ToolCall, TurnSummary
from app.models.domain import SessionStatus

logger = logging.getLogger("augentia.adapter.cagent")

_TOOL_RESULT_MAX = 8000
_EVENT_QUEUE_MAX = 256
_FROM_SESSION_RE = re.compile(r"^\[from-session:([^\]]+)\]\s")
# No step limit by default: an absent key and an explicit null both mean
# "unlimited" (CAgent's None).
_DEFAULT_MAX_STEPS = None


def _max_steps(config: dict) -> int | None:
    """The step limit for the generated agent class.

    An absent key keeps the default (no limit); an explicit null also means
    no limit (CAgent's None). Never int(None).
    """
    if "max_steps" not in config:
        return _DEFAULT_MAX_STEPS
    value = config["max_steps"]
    return None if value is None else int(value)
# STATUS payload after a turn that compressed history (clients reload it).
HISTORY_COMPRESSED = "history_compressed"
# STATUS events around a summarizer call (the stored status is COMPRESSING
# in between); clients show it instead of RUNNING.
COMPRESSING_STARTED = "compressing"
COMPRESSING_ENDED = "compressing_done"
# Screenshots arrive every step in browser sessions; only the newest few are
# worth re-sending each turn. config.tool_image_limit overrides (null = all).
_DEFAULT_TOOL_IMAGE_LIMIT = 3


def _truncate_result(result: str) -> str:
    if len(result) <= _TOOL_RESULT_MAX:
        return result
    return result[:_TOOL_RESULT_MAX] + "\n...[truncated]"


# Key under which _make_model returns the response details; the adapter's
# wrapper strips it before CAgent sees the output.
RESPONSE_KEY = "augentia_response"


def _relocating_tool_images(model):
    """Wrap a model callable so tool images travel in a follow-up user message.

    For endpoints that enforce the Chat Completions schema (text-only tool
    messages); see cagent.relocate_tool_images.
    """

    async def relocated(*, messages, tools, **kwargs):
        return await model(messages=relocate_tool_images(messages), tools=tools, **kwargs)

    return relocated


def _make_model(client: AsyncOpenAI, model_name: str, params: dict | None = None):
    """Wrap an AsyncOpenAI client as a CAgent model callable.

    params (config.model_params, validated) are extra Chat Completions
    parameters such as temperature or reasoning_effort, merged into every
    request; the engine's own keys (model, messages, tools, tool_choice) are
    reserved and cannot be overridden.
    """
    params = dict(params or {})

    async def model(*, messages, tools, tool_choice=None):
        wire_messages = []
        for message in messages:
            wire = {"role": message["role"], "content": message["content"]}
            if message["role"] == "tool":
                wire["tool_call_id"] = message["tool_call_id"]
            if message.get("tool_calls"):
                wire["tool_calls"] = [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["name"],
                            "arguments": json.dumps(
                                call.get("arguments") or {}, ensure_ascii=False
                            ),
                        },
                    }
                    for call in message["tool_calls"]
                ]
            wire_messages.append(wire)
        call_kwargs: dict = {**params, "model": model_name, "messages": wire_messages}
        if tools:
            call_kwargs["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool["description"],
                        "parameters": tool["parameters"],
                    },
                }
                for tool in tools
            ]
            # Summarizer requests carry the agent's tools with tool_choice="none"
            # (CAgent COMPRESSION_SEND_TOOLS); only meaningful alongside tools.
            if tool_choice is not None:
                call_kwargs["tool_choice"] = tool_choice
        started = time.monotonic()
        response = await client.chat.completions.create(**call_kwargs)
        latency_ms = round((time.monotonic() - started) * 1000)
        # Some OpenAI-compatible gateways hand back a raw string body instead
        # of a ChatCompletion; fail loudly.
        if not hasattr(response, "choices"):
            raise RuntimeError(
                "LLM endpoint did not return a Chat Completions response. Check "
                "that OPENAI_BASE_URL points at an OpenAI-compatible "
                "/chat/completions endpoint, or switch the api_format to "
                "\"responses\" if the model is only served there."
            )
        message = response.choices[0].message
        calls = []
        for tool_call in message.tool_calls or []:
            arguments = json.loads(tool_call.function.arguments)
            if not isinstance(arguments, dict):
                raise ValueError("Tool arguments must be a JSON object")
            calls.append({
                "id": tool_call.id,
                "name": tool_call.function.name,
                "arguments": arguments,
            })
        usage = getattr(response, "usage", None)
        usage = usage.model_dump() if usage is not None else None
        return {
            "content": message.content or "",
            "tool_calls": calls,
            "usage": usage,
            # Kept on the saved reply as metadata.response (see AugentiaStore).
            RESPONSE_KEY: {
                "id": getattr(response, "id", None),
                "model": getattr(response, "model", None),
                "finish_reason": getattr(response.choices[0], "finish_reason", None),
                "usage": usage,
                "latency_ms": latency_ms,
            },
        }

    return model


# ---- Responses API (api_format "responses") ----
#
# CAgent hands the model callable Chat Completions-shaped messages (system /
# user / assistant with tool_calls / tool, content a string or text + image_url
# parts). The functions below translate them to Responses input items and the
# response back to CAgent's {content, tool_calls, usage}.


def _responses_content(content, text_type: str) -> str | list:
    """Message content as Responses content: a string stays a string; parts map
    text -> text_type, image_url -> input_image (order kept)."""
    if not isinstance(content, list):
        return content or ""
    parts = []
    for part in content:
        kind = part.get("type")
        if kind == "text":
            parts.append({"type": text_type, "text": part.get("text", "")})
        elif kind == "image_url":
            image = part.get("image_url") or {}
            if isinstance(image, str):
                image = {"url": image}
            parts.append({"type": "input_image", "image_url": image.get("url"),
                          "detail": image.get("detail") or "auto"})
        else:
            raise ValueError(f"Unsupported message content part for the Responses API: {kind!r}")
    return parts


def _responses_input(messages) -> tuple[str | None, list[dict]]:
    """(instructions, input items) for responses.create.

    Leading system messages become instructions; a later one stays a system
    message in the input. Assistant tool calls become function_call items, tool
    results function_call_output items (text, or input_text / input_image parts
    when the result carries images).
    """
    instructions: list[str] = []
    items: list[dict] = []
    for message in messages:
        role = message["role"]
        content = message.get("content")
        if role == "system" and not items and isinstance(content, str):
            instructions.append(content)
        elif role == "tool":
            output = _responses_content(content, "input_text")
            items.append({"type": "function_call_output",
                          "call_id": message["tool_call_id"], "output": output})
        elif role == "assistant":
            # Earlier replies are sent back as text; output_text marks them as
            # the model's own.
            if content:
                items.append({"role": "assistant",
                              "content": _responses_content(content, "output_text")})
            for call in message.get("tool_calls") or []:
                items.append({
                    "type": "function_call",
                    "call_id": call["id"],
                    "name": call["name"],
                    "arguments": json.dumps(call.get("arguments") or {}, ensure_ascii=False),
                })
        else:
            items.append({"role": role, "content": _responses_content(content, "input_text")})
    return ("\n\n".join(instructions) if instructions else None), items


def _responses_tools(tools) -> list[dict]:
    # strict=False: Responses defaults function tools to strict mode, which
    # rejects ordinary JSON schemas (optional properties, no
    # additionalProperties: false).
    return [
        {
            "type": "function",
            "name": tool["name"],
            "description": tool["description"],
            "parameters": tool["parameters"],
            "strict": False,
        }
        for tool in tools
    ]


_INCOMPLETE_FINISH = {"max_output_tokens": "length", "content_filter": "content_filter"}


def _responses_usage(usage) -> dict | None:
    """Responses usage plus the Chat Completions names the adapter reads
    (prompt_tokens / completion_tokens)."""
    if usage is None:
        return None
    usage = usage.model_dump() if hasattr(usage, "model_dump") else dict(usage)
    if "input_tokens" in usage:
        usage.setdefault("prompt_tokens", usage["input_tokens"])
    if "output_tokens" in usage:
        usage.setdefault("completion_tokens", usage["output_tokens"])
    return usage


def _field(obj, name, default=None):
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _parse_responses_output(response) -> tuple[str, list[dict], str | None]:
    """(text, tool calls, finish_reason) from a Responses response."""
    status = _field(response, "status")
    if status == "failed":
        error = _field(response, "error")
        message = _field(error, "message") if error is not None else None
        raise RuntimeError(f"Responses API request failed: {message or 'no error details'}")
    texts: list[str] = []
    calls: list[dict] = []
    for item in _field(response, "output") or []:
        kind = _field(item, "type")
        if kind == "message":
            for part in _field(item, "content") or []:
                part_type = _field(part, "type")
                if part_type == "output_text":
                    texts.append(_field(part, "text") or "")
                elif part_type == "refusal":
                    texts.append(_field(part, "refusal") or "")
        elif kind == "function_call":
            arguments = json.loads(_field(item, "arguments") or "{}")
            if not isinstance(arguments, dict):
                raise ValueError("Tool arguments must be a JSON object")
            calls.append({"id": _field(item, "call_id"), "name": _field(item, "name"),
                          "arguments": arguments})
        # reasoning and other item types are not part of the conversation.
    if status == "incomplete":
        details = _field(response, "incomplete_details")
        reason = _field(details, "reason") if details is not None else None
        finish = _INCOMPLETE_FINISH.get(reason, reason or "incomplete")
    elif calls:
        finish = "tool_calls"
    else:
        finish = "stop" if status in (None, "completed") else status
    return "".join(texts), calls, finish


def _make_responses_model(client: AsyncOpenAI, model_name: str, params: dict | None = None):
    """Like _make_model, over the Responses API (client.responses.create).

    params are merged into the request as they are (no renaming from Chat
    Completions names); input / instructions / tools / tool_choice are the
    engine's.
    """
    params = dict(params or {})

    async def model(*, messages, tools, tool_choice=None):
        instructions, items = _responses_input(messages)
        call_kwargs: dict = {**params, "model": model_name, "input": items}
        if instructions is not None:
            call_kwargs["instructions"] = instructions
        if tools:
            call_kwargs["tools"] = _responses_tools(tools)
            if tool_choice is not None:
                call_kwargs["tool_choice"] = tool_choice
        started = time.monotonic()
        response = await client.responses.create(**call_kwargs)
        latency_ms = round((time.monotonic() - started) * 1000)
        if not hasattr(response, "output"):
            raise RuntimeError(
                "LLM endpoint did not return a Responses API response. Check that "
                "the endpoint serves /responses for this model, or switch the "
                "api_format to \"chat\"."
            )
        content, calls, finish_reason = _parse_responses_output(response)
        usage = _responses_usage(getattr(response, "usage", None))
        return {
            "content": content,
            "tool_calls": calls,
            "usage": usage,
            RESPONSE_KEY: {
                "id": getattr(response, "id", None),
                "model": getattr(response, "model", None),
                "finish_reason": finish_reason,
                "usage": usage,
                "latency_ms": latency_ms,
            },
        }

    return model


class CAgentAdapter(BaseAgentAdapter):
    # The adapter (via AugentiaStore) is the single writer of conversation
    # rows; the runner only relays its events.

    def __init__(
        self,
        db,
        tool_names: list[str],
        model: str = "gpt-4o",
        base_url: str | None = None,
        api_key: str | None = None,
        session_id: str | None = None,
        working_dir: str | None = None,
        config: dict | None = None,
        model_callable=None,
        api_format: str | None = None,
    ) -> None:
        super().__init__(session_id)
        self._db = db
        self._tool_names = tool_names
        self._config = config or {}
        self._approval_overrides: dict[str, bool] = dict(self._config.get("tool_approvals") or {})
        self._requires_approval: dict[str, bool] = {}
        self._model_name = model
        self._base_url = base_url
        # "chat" or "responses"; config.compression_api_format may pick
        # another one for the summarizer (unset: this one).
        self._api_format = validate_api_format(api_format, "api_format") or DEFAULT_API_FORMAT
        self._api_key = api_key
        # Test injection point; None builds the AsyncOpenAI-backed model.
        self._model_callable = model_callable
        self._working_dir = working_dir
        self._tools: list = []
        # Tools the agent lists but that are unavailable (e.g. a disabled
        # plugin); shown once as a STATUS line at the start of the next turn.
        self._tool_warnings: list[str] = []
        # Plugin hooks (app/plugins/README.md §7.2); built in start().
        self._hooks: HookRunner | None = None
        # call_id -> (arguments after tool.before hooks, plugin ids that changed them).
        self._arg_overrides: dict[str, tuple[dict, list[str]]] = {}
        # Per-turn bookkeeping for the turn.end summary.
        self._turn_steps = 0
        self._turn_tool_calls = 0
        self._turn_last_text: str | None = None
        self._turn_last_usage: dict | None = None
        self._client: AsyncOpenAI | None = None
        self._model = None
        self._compression_model = None
        self._compression_model_name: str | None = None
        self._store: AugentiaStore | None = None
        self._agent_cls = None
        self._system_prompt: str | None = None
        self._pending: str | None = None
        self._pending_images: list[dict] | None = None
        self._pending_from_session: str | None = None
        self._pending_overrides: dict | None = None
        self._pending_metadata: dict | None = None
        self._pending_confirms: dict[str, tuple[asyncio.Future, str]] = {}
        self._events: asyncio.Queue | None = None
        # Console messages accepted for delivery before the next model step
        # (SessionRunner.inject); drained by the agent class's pre_run_step.
        self._injections: list[dict] = []
        # >0 while a summarizer call runs (compressing()); injections wait.
        self._compressing = 0
        # Broadcasts a STATUS event outside a turn (manual compression); set
        # by the SessionRunner that owns this adapter.
        self.on_status = None
        # Called with (client_id, content) for each injected message the
        # turn saved; set by the runner, which stops counting it as pending.
        self.on_injection_delivered: "Callable[[str | None, str], None] | None" = None
        # A manual compression's upper bound (see compress(until=...)); read
        # by the agent class's select_compression_range.
        self._turn_task: asyncio.Task | None = None
        self._announced_assistant_id: str | None = None
        self._call_info: dict[str, dict] = {}
        self._context_tokens = 0
        self._alive = False
        # Image settings from the config bag (agent-level plus whatever the
        # session's config.json sets); reload_config re-reads them.
        self._apply_image_config()

    def _apply_image_config(self) -> None:
        """Read the image keys from self._config (validating them)."""
        cfg = self._config
        self._vision = bool(cfg.get("vision"))
        detail = cfg.get("image_detail")
        self._image_detail = detail if detail in ("auto", "low", "high") else None
        limit = cfg.get("tool_image_limit", _DEFAULT_TOOL_IMAGE_LIMIT)
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
            raise ValueError("config.tool_image_limit must be a non-negative integer or null")
        self._tool_image_limit = limit
        # A null key means "not set", like an absent one: the Config tab
        # writes explicit nulls for every field the user left empty.
        mode = cfg.get("tool_image_mode") or "inline"
        if mode not in ("inline", "user_message"):
            raise ValueError("config.tool_image_mode must be 'inline' or 'user_message'")
        self._tool_image_mode = mode

    def _build_agent_cls(self) -> type:
        """The per-session BaseAgent subclass, from the current self._config.

        Called once in start() and again by reload_config: max_steps, the
        compression thresholds and the instruction texts are class attributes
        CAgent reads at the start of run_turn, so rebuilding the class is what
        makes a config edit take effect on the next turn.
        """
        return make_agent_class(
            self,
            name="Augentia Agent",
            system_prompt=self._system_prompt or "",
            # None (key absent, or null in the config) means no step limit.
            # Never int(None).
            max_steps=_max_steps(self._config),
            compression_token_threshold=self._config.get("compression_token_threshold"),
            compression_turn_threshold=self._config.get("compression_turn_threshold"),
            summary_token_threshold=self._config.get("summary_token_threshold"),
            summary_tiers=self._config.get("summary_tiers"),
            turn_compression_tool_call_threshold=self._config.get(
                "turn_compression_tool_call_threshold"),
            turn_compression_instruction=self._config.get("turn_compression_instruction"),
            turn_compression_marker=self._config.get("turn_compression_marker"),
            compression_instruction=self._config.get("compression_instruction"),
            compression_send_tools=self._config.get("compression_send_tools"),
            tool_image_limit=self._tool_image_limit,
            step_reminder_at=self._config.get("step_reminder_at"),
            step_reminder=self._config.get("step_reminder"),
            tool_limit_at=self._config.get("tool_limit_at"),
            tool_limit_message=self._config.get("tool_limit_message"),
            # Tools that keep running at tool_limit_at (validated on save; a
            # list in config, None / missing = none).
            tool_limit_exempt_tools=self._config.get("tool_limit_exempt_tools"),
            # Always set: with None CAgent would summarize through the hooked
            # agent model. (Same callable as before hooks existed otherwise.)
            compression_model=self._compression_model,
            borrowed_ids=lambda: self._store.borrowed_ids if self._store is not None else set(),
        )

    # ---- properties used by the generated agent class ----

    @property
    def tools(self) -> list:
        return self._tools

    # ---- BaseAgentAdapter contract ----

    async def start(self, system_prompt: str) -> None:
        base_url = self._base_url or os.getenv("OPENAI_BASE_URL")
        api_key = self._api_key or os.getenv("OPENAI_API_KEY")
        self._model_name = (
            self._model_name if self._model_name != "gpt-4o"
            else os.getenv("OPENAI_MODEL", self._model_name)
        )
        # One client — and so one connection pool — per endpoint for the whole
        # process, not one per session: see app.adapters.openai_client. This
        # session never closes it; stop() only drops the reference.
        self._client = get_shared_client(base_url, api_key)
        self._tools, self._tool_warnings = resolve_tools(self._tool_names)
        for warning in self._tool_warnings:
            logger.warning("session=%s %s", self.session_id, warning)
        for tool in self._tools:
            tool.session_id = self.session_id
            tool.working_dir = self._working_dir
        self._requires_approval = {
            tool.name: self._approval_overrides.get(tool.name, tool.requires_approval)
            for tool in self._tools
        }
        self._system_prompt = system_prompt
        self._hooks = HookRunner(
            get_plugin_host(), self.session_id or "",
            working_dir=self._working_dir, on_warning=self._hook_warning,
        )
        self._store = AugentiaStore(self._db, self.session_id)
        # Read at save time, so a prompt edited mid-session is attributed to
        # its new version from the next reply on.
        self._store.system_prompt_id = lambda: self.system_prompt_id
        # Extra request parameters (config.model_params / compression_model_params);
        # validated here so a bad config fails at start, not on the first call.
        params, compression_params = resolve_model_params(self._config)
        model = (
            self._model_callable
            if self._model_callable is not None
            else self._build_model(self._model_name, params)
        )
        # Agent steps go through the plugin hooks; the summarizer never does.
        base_model = self._wrap_model(model)
        self._model = self._hooking_model(base_model)
        # Optional summarizer model (config.compression_model, a model name on
        # the agent's own endpoint/key). Unset -> same model as the agent.
        compression_name = self._config.get("compression_model")
        if compression_name is not None and (
                not isinstance(compression_name, str) or not compression_name.strip()):
            raise ValueError("config.compression_model must be a non-empty string or null")
        self._compression_model_name = (compression_name or "").strip() or self._model_name
        compression_format = validate_api_format(
            self._config.get("compression_api_format"),
            "config.compression_api_format") or self._api_format
        if self._model_callable is None and (
                compression_name or compression_params is not params
                or compression_format != self._api_format):
            self._compression_model = self._wrap_model(
                self._build_model(self._compression_model_name, compression_params,
                                  compression_format),
                record_response=False)
        else:
            self._compression_model = base_model
        self._agent_cls = self._build_agent_cls()
        self._alive = True
        logger.info(
            "started cagent engine model=%s api_format=%s compression_model=%s "
            "compression_api_format=%s base_url=%s tools=%s",
            self._model_name, self._api_format, self._compression_model_name,
            compression_format, base_url, [t.name for t in self._tools],
        )

    def _build_model(self, model_name: str, params: dict, api_format: str | None = None):
        # Only pass params when set, so _make_model stand-ins taking
        # (client, name) keep working.
        api_format = api_format or self._api_format
        factory = _make_responses_model if api_format == "responses" else _make_model
        if params:
            return factory(self._client, model_name, params)
        return factory(self._client, model_name)

    def _wrap_model(self, model, *, record_response: bool = True):
        if self._tool_image_mode == "user_message":
            model = _relocating_tool_images(model)
        return self._recording_response(model) if record_response else model

    def _hooking_model(self, model):
        """Wrap the agent model with the model.before / message.generated hooks.

        Wraps outside _recording_response, so the reply metadata (usage,
        latency) is recorded from the real call. A Reject or a failing
        on_error="fail" hook raises here, which CAgent records as a failed
        turn (turn_end with the error) and the adapter reports as ERROR.
        """

        async def hooking(*, messages, tools, **kwargs):
            self._turn_steps += 1
            step = self._turn_steps
            hooks = self._hooks
            if hooks is not None and hooks.has("model.before"):
                request = ModelRequest(step=step, messages=messages, tools=tools)
                request = await hooks.run(
                    "model.before", request, validate=plugin_hooks.check_request)
                messages, tools = request.messages, request.tools
            output = await model(messages=messages, tools=tools, **kwargs)
            if hooks is not None and isinstance(output, dict) and hooks.has("message.generated"):
                reply = plugin_hooks.reply_from_output(step, output)
                new = await hooks.run(
                    "message.generated", reply, validate=plugin_hooks.check_reply)
                if new is not reply:
                    output = plugin_hooks.apply_reply(output, new)
            if isinstance(output, dict):
                self._turn_last_text = output.get("content") or ""
                self._turn_last_usage = output.get("usage")
                self._turn_tool_calls += len(output.get("tool_calls") or [])
            return output

        return hooking

    async def _hook_warning(self, message: str) -> None:
        # Only while a turn is streaming; outside it there is no event queue.
        if self._events is not None:
            await self._emit(StreamEventType.STATUS, f"Warning: {message}")

    def _recording_response(self, model):
        """Hand each agent-model response's details to the store.

        The store attaches them to the reply CAgent saves next. A distinct
        summarizer is not wrapped (its usage is already on the summary row);
        when it shares this callable, its details are consumed by the summary
        row saved next, so they never land on a reply.
        """

        async def recording(*, messages, tools, **kwargs):
            output = await model(messages=messages, tools=tools, **kwargs)
            if isinstance(output, dict):
                response = output.pop(RESPONSE_KEY, None)
                if response is None and output.get("usage") is not None:
                    # Model callables without details (tests): keep the usage.
                    response = {"usage": output["usage"]}
                self._store.pending_response = response
            return output

        return recording

    async def send(self, message: str, images: list[dict] | None = None,
                   turn_overrides: dict | None = None, metadata: dict | None = None,
                   source: str | None = None) -> None:
        # turn_overrides: validated settings for this turn only (see
        # cagent_agent.validate_turn_overrides); the routers check them.
        self._pending = message
        self._pending_images = list(images) if images else None
        self._pending_overrides = dict(turn_overrides) if turn_overrides else None
        self._pending_metadata = dict(metadata) if metadata else None
        # source: a sender without a text prefix ("plugin:<id>"); otherwise
        # the sender is read from the "[from-session:<id>]" prefix.
        match = _FROM_SESSION_RE.match(message)
        if source:
            self._pending_from_session = source
        elif match:
            self._pending_from_session = match.group(1)

    async def stream(self):
        if self._pending is None or self._agent_cls is None:
            return
        content, self._pending = self._pending, None
        images, self._pending_images = self._pending_images, None
        overrides, self._pending_overrides = self._pending_overrides, None
        from_session, self._pending_from_session = self._pending_from_session, None
        if not content.strip() and not images:
            return
        self._announced_assistant_id = None
        self._call_info = {}
        self._arg_overrides = {}
        self._turn_steps = 0
        self._turn_tool_calls = 0
        self._turn_last_text = None
        self._turn_last_usage = None
        self._events = asyncio.Queue(maxsize=_EVENT_QUEUE_MAX)
        if self._hooks is not None and self._hooks.has("message.received"):
            async for event in self._received_hooks(content, images, overrides, from_session):
                if isinstance(event, tuple):
                    content, images = event
                    break
                yield event
                if event.type == StreamEventType.DONE:
                    return
        self._store.pending_from_session = from_session
        # Recorded on the turn's user row as metadata.turn_overrides.
        self._store.pending_turn_overrides = overrides
        self._store.pending_user_metadata, self._pending_metadata = self._pending_metadata, None
        # The runner leaves the USER broadcast to us: CAgent
        # saves the user row inside run_turn, and only then is its id known.
        self._user_announced = False

        async def _announce_user(row) -> None:
            self._user_announced = True
            await self._emit(StreamEventType.USER, content, images=images, message_id=row.id)

        self._store.on_turn_user_saved = _announce_user
        warnings, self._tool_warnings = self._tool_warnings, []
        for warning in warnings:
            await self._emit(StreamEventType.STATUS, f"Warning: {warning}; the session runs without it")
        turn_task = asyncio.create_task(self._run_turn_task(content, images, overrides))
        self._turn_task = turn_task
        try:
            while True:
                event = await self._events.get()
                yield event
                if event.type == StreamEventType.DONE:
                    break
        finally:
            self._turn_task = None
            if not turn_task.done():
                turn_task.cancel()
            try:
                await turn_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("cagent turn task crashed session=%s", self.session_id)

    async def _received_hooks(self, content: str, images: list[dict] | None,
                              overrides: dict | None, from_session: str | None):
        """Run message.received; yields the events to stream, then (content, images).

        A rejected message ends the turn here: nothing is saved, the user
        sees their input plus the reason. Hook warnings emitted meanwhile are
        streamed first. The from-session prefix is part of the content the
        hook sees (it is what the model will read).
        """
        hooks, events = self._hooks, self._events
        assert hooks is not None and events is not None  # set by start() / stream()
        source = f"session:{from_session}" if from_session else None
        if from_session and from_session.startswith("plugin:"):
            source = from_session
        message = IncomingMessage(content=content, images=list(images) if images else None,
                                  source=source, turn_overrides=overrides)
        try:
            message = await hooks.run(
                "message.received", message, validate=plugin_hooks.check_incoming)
        except (HookRejected, HookFailed) as exc:
            yield StreamEvent(type=StreamEventType.USER, data=content, images=images)
            text = (f"Message not sent: {exc.reason}" if isinstance(exc, HookRejected)
                    else str(exc))
            yield StreamEvent(type=StreamEventType.ERROR if isinstance(exc, HookFailed)
                              else StreamEventType.STATUS, data=text)
            yield StreamEvent(type=StreamEventType.DONE, data="")
            return
        finally:
            while not events.empty():
                yield events.get_nowait()
        yield (message.content, message.images or None)

    async def resolve_decision(self, call_id: str, approved: bool, supplementary_msg: str = "") -> None:
        entry = self._pending_confirms.get(call_id)
        if entry is not None:
            future, _ = entry
            if not future.done():
                self._pending_confirms[call_id] = (future, supplementary_msg)
                future.set_result(approved)

    # ---- mid-turn injection (console messages to a running turn) ----

    def can_inject(self) -> bool:
        """Whether the running turn can still take a message before its next
        model step: a turn is running, it is not ending (no stop set, not at
        its last step), and it is not waiting for a person or compressing.
        The checks read the turn task and the stored status only; the agent
        class re-checks ctx when it drains (see SessionAgent.pre_run_step).
        """
        turn_task = self._turn_task
        if turn_task is None or turn_task.done() or self._store is None:
            return False
        if self._compressing or self._pending_confirms:
            return False
        return True

    async def inject(self, content: str, images: list[dict] | None = None,
                     client_id: str | None = None) -> None:
        """Hold a console message for the running turn's next model step.

        Raises ValueError when the turn cannot take it; the runner then
        queues it as a normal turn instead. Nothing is saved here: the
        message becomes history only when the turn delivers it, or when the
        turn is stopped (runner.persist_injections).
        """
        if not self.can_inject():
            raise ValueError("the running turn cannot take a message now")
        self._injections.append({"content": content, "images": list(images) if images else None,
                                 "client_id": client_id})

    def release_injections(self) -> list[dict]:
        """Hand the held injections back to the runner (it will save them)."""
        items, self._injections = self._injections, []
        return items

    async def save_injected(self, content: str, images: list[dict] | None = None,
                            client_id: str | None = None) -> None:
        """Save one injected message as a user row now and show it to clients.

        Called by the runner for messages a stopped turn never delivered.
        Nothing reaches a model: the row is plain history for the next turn.
        """
        if self._store is None:
            raise RuntimeError("the adapter has no store")
        saved = await self._save_injection(content, images)
        await self._emit_outside_turn(StreamEventType.USER, content, images=images,
                                      message_id=saved["id"], client_id=client_id)

    async def _save_injection(self, content: str, images: list[dict] | None) -> dict:
        metadata = {"images": list(images)} if images else None
        row = await self._db.add_message(self.session_id, MessageRole.USER, content,
                                         metadata=metadata)
        return AugentiaStore._user_record(row)

    async def _emit_outside_turn(self, event_type: StreamEventType, data, *,
                                 images=None, message_id=None, client_id=None) -> None:
        """Send an event straight to the session's subscribers.

        Unlike _emit this never goes through the turn's event queue: that
        queue is drained by the turn's own stream(), which stops as soon as
        the turn is cancelled, so an event put there while a stop is in
        progress would be lost. on_status is the runner's broadcast channel
        (set by the runner that owns this adapter).
        """
        event = StreamEvent(type=event_type, data=data, images=images, message_id=message_id,
                            client_id=client_id)
        if self.on_status is not None:
            self.on_status(event)

    async def deliver_injections(self, ctx) -> list[dict]:
        """Drain every held injection into ctx as saved user rows (pre_run_step).

        Each message is saved on its own with its real id, appended to
        ctx.messages so the model sees it on this step, and announced to
        clients with its id and client_id. Returns what was delivered (the
        runner is told per message through on_injection_delivered); held
        items that could not be saved are kept for the next turn.
        """
        items, self._injections = self._injections, []
        if not items or self._store is None:
            self._injections = items if self._store is None else []
            return []
        delivered: list[dict] = []
        for item in items:
            try:
                record = await self._save_injection(item["content"], item.get("images"))
            except Exception:
                logger.exception("could not save injected message session=%s", self.session_id)
                self._injections.append(item)
                continue
            ctx.add_messages([record])
            await self._emit(StreamEventType.USER, item["content"], images=item.get("images"),
                             message_id=record["id"], client_id=item.get("client_id"))
            delivered.append(item)
        return delivered

    async def reload_config(self, config: dict) -> None:
        self._config = config or {}
        self._approval_overrides = dict(self._config.get("tool_approvals") or {})
        self._requires_approval = {
            tool.name: self._approval_overrides.get(tool.name, tool.requires_approval)
            for tool in self._tools
        }
        # Run-time keys (max_steps, the compression thresholds, the instruction
        # texts, image settings) are read into the generated agent class and
        # into _apply_image_config; rebuilding here makes them take effect on
        # the next turn. The model and summarizer model are not rebuilt: those
        # are fixed at start (the routers restart the runner for model changes).
        self._apply_image_config()
        if self._alive:
            self._agent_cls = self._build_agent_cls()
        logger.info("reloaded session config tools=%s", list(self._requires_approval))

    async def stop(self) -> None:
        self._alive = False
        task = self._turn_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("cagent turn task crashed during stop session=%s", self.session_id)
        self._turn_task = None
        if self._hooks is not None:
            # Give turn.end hooks of the last turn a moment to finish.
            await self._hooks.drain()
        for future, _ in self._pending_confirms.values():
            if not future.done():
                future.cancel()
        self._pending_confirms.clear()
        for tool in self._tools:
            try:
                await tool.aclose()
            except Exception:
                logger.exception("tool aclose failed: %s", tool.name)
        # The client is shared by every session on this endpoint (see
        # app.adapters.openai_client); closing it here would cut off every
        # other session mid-turn. Drop the reference and nothing more — the
        # app closes it once, at shutdown.
        self._client = None

    def current_system_prompt(self) -> str | None:
        return self._system_prompt

    async def set_system_prompt(self, system_prompt: str) -> None:
        # run_turn is called without system_prompt, so CAgent resolves it from
        # SessionAgent.SYSTEM_PROMPT on every turn; compress() passes
        # self._system_prompt explicitly. Updating both covers all requests.
        self._system_prompt = system_prompt
        if self._agent_cls is not None:
            self._agent_cls.SYSTEM_PROMPT = system_prompt or "You are a helpful assistant."

    @contextlib.asynccontextmanager
    async def compressing(self):
        """Report COMPRESSING while the summarizer runs, then the prior status.

        Clients hear a STATUS event at both ends: on the turn's event queue
        during a turn, else through on_status (set by the runner, for a
        manual compression).
        """
        db = self._db
        session_id = self.session_id
        prior = None
        self._compressing += 1
        if db is not None and session_id:
            try:
                prior = (await db.get_session(session_id)).status
                await db.update_session_status(session_id, SessionStatus.COMPRESSING)
            except KeyError:
                prior = None
        await self._status_event(COMPRESSING_STARTED)
        try:
            yield
        finally:
            self._compressing -= 1
            if prior is not None:
                try:
                    await db.update_session_status(session_id, prior)
                except KeyError:
                    pass
            await self._status_event(COMPRESSING_ENDED)

    async def _status_event(self, data: str) -> None:
        if self._turn_task is not None and self._events is not None:
            await self._emit(StreamEventType.STATUS, data)
        elif self.on_status is not None:
            self.on_status(StreamEvent(type=StreamEventType.STATUS, data=data))

    async def compress(self, *, since: datetime | None = None,
                       instruction: str | None = None,
                       until: datetime | None = None,
                       span: tuple[str, str] | None = None,
                       after_last_summary: bool | str = False,
                       summary_kind: str | None = None) -> dict:
        """Manually compress this session's history in place (CAgent compress_session).

        Same summarizer and image handling as threshold-triggered compression.
        since / until / span go to CAgent's compress_session: since limits it
        to the turns from that time on (a range_summary row, earlier history
        kept); until (needs since) stops at the last completed turn that ended
        before it; span (first_id, last_id) compresses exactly those whole
        turns. A range summary takes the place of what it covers. instruction
        replaces the summarizer instruction. A branch never compresses the
        history it borrows (SessionAgent).
        after_last_summary compresses the completed turns after the last live
        range_summary into one new range_summary, leaving earlier summaries
        in place (the same selection the threshold uses; see SessionAgent).
        The caller (SessionRunner) guarantees no turn is running.
        Returns {"status": "compressed"|"skipped"|"failed", "kind", "reason", tokens...}.
        """
        if self._agent_cls is None or self._store is None or self._compression_model is None:
            return {"status": "failed", "reason": "engine is not started"}
        if after_last_summary:
            return await self._compress_after_last_summary(
                instruction, after_last_summary=after_last_summary, summary_kind=summary_kind)
        options = {k: v for k, v in (("since", since), ("until", until), ("span", span),
                                     ("instruction", instruction)) if v is not None}
        try:
            ctx = await self._agent_cls.compress_session(
                session_id=self.session_id, store=self._store, model=self._compression_model,
                system_prompt=self._system_prompt, **options,
            )
        except ValueError as exc:
            return {"status": "skipped", "reason": str(exc)}
        result = self._compress_result(ctx)
        if result.get("status") == "compressed":
            await self._merge_summaries(instruction)
        return result

    async def merge_summaries(self) -> None:
        """Public entry for the runner: fold accumulated range summaries."""
        await self._merge_summaries(None)

    async def _merge_summaries(self, instruction: str | None = None) -> None:
        """Fold accumulated range summaries (SessionAgent.merge_summaries) on
        the session's current history. Best effort: a failure is logged."""
        from cagent import Context

        try:
            ctx = Context(self.session_id, system_prompt=self._system_prompt or "",
                          token_count_is_estimate=True, tool_image_limit=self._tool_image_limit)
            ctx.add_messages(await self._store.list_messages(self.session_id))
            ctx.stop("completed")
            await self._agent_cls.merge_summaries(self._store, ctx, self._compression_model,
                                                  instruction=instruction)
        except Exception:
            logger.exception("summary merge failed session=%s", self.session_id)

    async def _compress_after_last_summary(self, instruction: str | None,
                                           after_last_summary=True, summary_kind: str | None = None) -> dict:
        """The incremental range: what follows the last range_summary (of any
        kind, or of kind `after_last_summary` when that is a string) becomes
        one new range_summary; earlier summaries stay.

        Mirrors CAgent's compress_session around SessionAgent's selection
        (status check, RUNNING while it runs, the prior status back when
        nothing was compressed), but ends in compress_range directly. The new
        summary is labelled summary_kind: the explicit one, else the kind
        the selection started after.
        """
        from cagent import Context
        from cagent.storage import maybe_await

        agent_cls, store = self._agent_cls, self._store
        kind = after_last_summary if isinstance(after_last_summary, str) else None
        session = await maybe_await(store.get_session(self.session_id))
        if session["deleted_at"] is not None or session["status"] not in ("IDLE", "FAILED"):
            return {"status": "skipped", "reason": "External compression requires an idle session"}
        ctx = Context(self.session_id, system_prompt=self._system_prompt or "",
                      token_count_is_estimate=True, tool_image_limit=self._tool_image_limit)
        ctx.restore_status = session["status"] if session["status"] != "IDLE" else None
        ctx.add_messages(await maybe_await(store.list_messages(self.session_id)))
        selected = agent_cls.select_after_last_summary(ctx, kind)
        if selected is None:
            return {"status": "skipped",
                    "reason": ctx.compression_skip_reason or "no completed turns after the last summary"}
        ctx.stop("completed")
        await maybe_await(store.set_status(self.session_id, "RUNNING"))
        store.pending_summary_kind = summary_kind or kind
        try:
            await agent_cls.compress_range(store, ctx, self._compression_model, *selected,
                                           instruction=instruction or agent_cls.COMPRESSION_INSTRUCTION)
        finally:
            store.pending_summary_kind = None
            await agent_cls.post_run_turn(store, ctx)
        result = self._compress_result(ctx)
        if result.get("status") == "compressed":
            await self._merge_summaries(instruction)
        return result

    def _compress_result(self, ctx) -> dict:
        """The API result for a finished compress_session / compress_range ctx."""
        if ctx.compression_applied:
            kind = getattr(ctx, "compression_kind", None) or "session"
            role, name = (("user", "range_summary") if kind == "range"
                          else ("mark", "compression_completed"))
            completion = next(
                (m for m in reversed(ctx.messages)
                 if m["role"] == role and m.get("name") == name),
                None,
            )
            meta = (completion or {}).get("metadata") or {}
            self._context_tokens = ctx.num_tokens or self._context_tokens
            return {
                "status": "compressed",
                "kind": kind,
                "model": self._compression_model_name,
                "num_tokens_before": meta.get("num_tokens_before"),
                "num_tokens_after": meta.get("num_tokens_after"),
                "token_count_is_estimate": meta.get("token_count_is_estimate"),
            }
        if ctx.compression_error:
            return {"status": "failed", "reason": ctx.compression_error}
        if ctx.stop_reason in ("interrupted", "cancelled"):
            return {"status": "skipped", "reason": "compression was interrupted"}
        return {"status": "skipped",
                "reason": ctx.compression_skip_reason or "nothing to compress"}

    @property
    def context_tokens(self) -> int:
        return self._context_tokens

    @property
    def is_alive(self) -> bool:
        return self._alive

    # ---- context size estimate (GET /sessions/{id}/context-tokens) ----

    async def estimate_context_tokens(self) -> dict:
        """The context the next model call would see, counted the way the
        compression threshold is: Context.model_messages() over the live
        history plus the agent's tool definitions, through
        BaseAgent.count_context_tokens.

        The history is read through AugentiaStore, so it is what a turn
        would load: summaries stand in for the rows they replaced, a branch
        borrows its source's prefix, and an assistant tool call whose result
        has not been saved yet gets a synthesized result instead of failing
        projection (a running turn or WAITING_CONFIRM must not 500 here).

        Returns {"context_tokens": int, "is_estimate": bool,
        "summary_breakdown": [...]}; the caller adds
        compression_token_threshold. Raises ValueError when the history
        cannot be projected at all (e.g. a missing compression boundary).
        """
        from cagent import BaseAgent, Context

        if self._store is None:
            raise ValueError("engine is not started")
        agent_cls = self._agent_cls
        if agent_cls is None:
            raise ValueError("engine is not started")
        records = await self._store.list_messages(self.session_id)
        ctx = Context(self.session_id, messages=records,
                      system_prompt=self._system_prompt or "",
                      tool_image_limit=self._tool_image_limit)
        messages = ctx.model_messages()
        tools = agent_cls.tool_definitions(ctx)
        tokens = await BaseAgent.count_context_tokens(messages, tools, None)
        return {"context_tokens": tokens, "is_estimate": True,
                "summary_breakdown": agent_cls.summary_breakdown(ctx)}

    @property
    def compression_token_threshold(self) -> int | None:
        """The session's effective threshold (config.json over the agent's)."""
        value = self._config.get("compression_token_threshold")
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    async def turns_after_last_summary(self) -> int:
        """Completed turns after the last range_summary, as the threshold counts."""
        from cagent import Context

        if self._store is None or self._agent_cls is None:
            raise ValueError("engine is not started")
        records = await self._store.list_messages(self.session_id)
        ctx = Context(self.session_id, messages=records, system_prompt=self._system_prompt or "",
                      tool_image_limit=self._tool_image_limit)
        return self._agent_cls.turns_after_last_summary(ctx)

    # ---- turn execution ----

    async def _run_turn_task(self, content: str, images: list[dict] | None = None,
                             overrides: dict | None = None) -> None:
        try:
            agent_cls = with_turn_overrides(self._agent_cls, overrides or {})
            ctx = await agent_cls.run_turn(
                content,
                session_id=self.session_id,
                store=self._store,
                model=self._model,
                on_event=self._on_event,
                # None (not []) for text-only turns: CAgent rejects empty text
                # unless at least one image is attached.
                images=images or None,
            )
        except asyncio.CancelledError:
            self._notify_turn_end("cancelled")
            raise
        except Exception as exc:
            logger.exception("cagent turn failed session=%s", self.session_id)
            if not self._user_announced:
                # Failed before the user row was saved: still show the input.
                self._user_announced = True
                self._store.on_turn_user_saved = None
                await self._emit(StreamEventType.USER, content, images=images)
            self._notify_turn_end("failed")
            # ERROR must be followed by DONE or the stream consumer never
            # finishes and the session sticks in RUNNING.
            await self._emit(StreamEventType.ERROR, f"CAgent turn failed: {exc}")
            await self._emit(StreamEventType.DONE, "")
            return
        self._notify_turn_end(ctx.stop_reason or "completed")
        usage = ctx.usage[-1] if ctx.usage else None
        prompt_tokens = usage.get("prompt_tokens") if isinstance(usage, dict) else None
        completion_tokens = usage.get("completion_tokens") if isinstance(usage, dict) else None
        if isinstance(prompt_tokens, int) and isinstance(completion_tokens, int):
            context_tokens = prompt_tokens + completion_tokens
        else:
            context_tokens = ctx.num_tokens or 0
        self._context_tokens = context_tokens
        await self._emit(StreamEventType.USAGE, {
            "context_tokens": context_tokens,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        })
        if ctx.turn_compression_applied or ctx.compression_applied:
            # The rows a summary replaced are now soft-deleted; clients holding
            # them live should reload the transcript.
            await self._emit(StreamEventType.STATUS, HISTORY_COMPRESSED)
        await self._emit(StreamEventType.DONE, "")

    def _notify_turn_end(self, stop_reason: str) -> None:
        if self._hooks is None or not self._hooks.has("turn.end"):
            return
        self._hooks.notify("turn.end", TurnSummary(
            stop_reason=stop_reason,
            final_text=self._turn_last_text,
            steps=self._turn_steps,
            tool_calls=self._turn_tool_calls,
            usage=self._turn_last_usage,
        ))

    # ---- image resolution (called by the generated agent class) ----

    async def resolve_image(self, image: dict) -> str:
        # File I/O off the event loop; CAgent caches the result per turn.
        return await asyncio.to_thread(attachments.data_url, image["ref"])

    async def tool_output_result(self, output: ToolOutput):
        """Turn a tool's ToolOutput into what the CAgent loop records.

        Images are stored in the attachment store and passed on as references
        (CAgent ToolResult.images). Without config.vision the model may not
        accept images at all, so only the text goes through, with a note.
        Images the store rejects (format/size) are dropped with a note too.

        Interleaved output (images with an ``at`` offset) is passed to CAgent
        as an interleaved content list, so the model sees text and images in
        the tool's order; a dropped image leaves a marker in its place.
        """
        if not output.images:
            return output.text
        if not self._vision:
            return output.text_without_images("this agent does not accept images (config.vision is off)")
        interleaved = output.is_interleaved
        parts: list = []  # interleaved content for CAgent: str and Image
        refs: list[dict] = []
        problems: list[str] = []
        for segment in output.segments():
            if isinstance(segment, str):
                parts.append(segment)
                continue
            try:
                stored = await asyncio.to_thread(attachments.save_attachment, segment.data)
            except attachments.AttachmentError as exc:
                problems.append(str(exc))
                if interleaved:
                    parts.append(IMAGE_OMITTED_MARKER)
                continue
            detail = segment.detail if segment.detail in ("auto", "low", "high") else self._image_detail
            image = Image(stored.ref, detail) if detail else Image(stored.ref)
            parts.append(image)
            refs.append(image.as_dict())
        note = f"\n[{len(problems)} image(s) dropped: {'; '.join(problems)}]" if problems else ""
        if not refs:
            text = "".join(p for p in parts if isinstance(p, str)) if interleaved else output.text
            return text + note
        if interleaved:
            return ToolResult(parts + [note] if note else parts)
        return ToolResult(output.text + note, images=refs)

    # ---- gating (called by the generated agent class) ----

    async def gate_tool_call(self, store, ctx, tool_call) -> str | None:
        call_id = tool_call["id"]
        name = tool_call["name"]
        arguments = tool_call.get("arguments") or {}

        # Announce the assistant message before its first tool call so the
        # confirm panel shows the model's text above the call it asks about.
        assistant = self._find_call_assistant(ctx, call_id)
        if assistant is not None and assistant["id"] != self._announced_assistant_id:
            await self._announce_assistant(assistant)

        # tool.before runs before policy and the human: both judge (and the
        # call then runs with) the arguments as the plugins left them.
        if self._hooks is not None and self._hooks.has("tool.before"):
            call = ToolCall(id=call_id, name=name, arguments=dict(arguments),
                            message_id=assistant["id"] if assistant else None)
            changed_by: list[str] = []
            try:
                call = await self._hooks.run(
                    "tool.before", call, validate=plugin_hooks.check_tool_call, changed_by=changed_by)
            except HookRejected as exc:
                logger.info("tool %s rejected by plugin %s: %s", name, exc.plugin_id, exc.reason)
                return f"rejected by plugin '{exc.plugin_id}': {exc.reason}"
            if changed_by:
                arguments = call.arguments
                self._arg_overrides[call_id] = (arguments, changed_by)
                if call_id in self._call_info:
                    self._call_info[call_id]["args"] = arguments

        permission = decide_tool_permission(name, arguments, self._working_dir, self._config)
        if permission is not None and permission.action == "deny":
            logger.info("tool %s denied by policy: %s", name, permission.reason)
            return f"denied by policy: {permission.reason}"
        # Two independent reasons to ask, and either one is enough: the
        # permission policy says "ask", or the user turned approval on for
        # this tool (config.tool_approvals, falling back to the tool's own
        # default). A policy "allow" only means the policy has no objection;
        # it must not silence an explicit tool_approvals {"<tool>": true}.
        # Without that, the default allow-everything policy would quietly
        # cancel every approval the user asked for.
        policy_asks = permission is not None and permission.action == "ask"
        approval_asks = self._requires_approval.get(name, False)
        if not (policy_asks or approval_asks):
            return None

        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending_confirms[call_id] = (future, "")
        await self._emit(StreamEventType.TOOL_CONFIRM, {
            "call_id": call_id, "name": name, "args": arguments,
        })
        try:
            approved = await future
            supplementary = self._pending_confirms.get(call_id, (None, ""))[1]
        except asyncio.CancelledError:
            # The turn was cancelled while waiting for the human. Flip the
            # framework status so the executor pairs the remaining calls and
            # stops the turn cooperatively instead of leaving dangling history.
            await store.set_status(ctx.session_id, "INTERRUPTED")
            return "等待人工确认时本轮被取消，未执行"
        finally:
            self._pending_confirms.pop(call_id, None)

        if supplementary:
            # Delivered as an extra user message after this batch's tool
            # results, before the next model step (CAgent pending_messages).
            ctx.pending_messages.append(supplementary)
            await self._emit(StreamEventType.USER, supplementary)
            logger.info("queued supplementary message len=%d", len(supplementary))
        return None if approved else "用户拒绝执行该工具调用"

    def call_arguments(self, call_id: str | None, arguments: dict) -> tuple[dict, list[str]]:
        """(arguments to run the call with, plugin ids that changed them)."""
        override = self._arg_overrides.pop(call_id, None) if call_id else None
        if override is None:
            return arguments, []
        return dict(override[0]), list(override[1])

    async def after_tool_hooks(self, name: str, call_id: str | None, arguments: dict, result):
        """Run tool.after on a tool's str / ToolOutput result; returns the (new) result."""
        hooks = self._hooks
        if hooks is None or not hooks.has("tool.after"):
            return result
        view = plugin_hooks.tool_result_from(result)
        if view is None:
            return result
        call = ToolCall(id=call_id or "", name=name, arguments=dict(arguments),
                        message_id=None)
        try:
            new = await hooks.run("tool.after", view, call, validate=plugin_hooks.check_tool_result,
                                  reject_allowed=False)
        except HookFailed as exc:
            # The tool already ran; failing the turn would hide its effect.
            # Keep its result and tell the model the hook failed.
            note = f"\n[{exc}]"
            if isinstance(result, ToolOutput):
                return ToolOutput(result.text + note, list(result.images))
            return f"{result}{note}"
        return result if new is view else plugin_hooks.tool_value_from(new)

    def _find_call_assistant(self, ctx, call_id: str) -> dict | None:
        for message in reversed(ctx.messages):
            if message["role"] == "assistant":
                if any(call["id"] == call_id for call in message.get("tool_calls") or []):
                    return message
        return None

    async def _announce_assistant(self, message: dict) -> None:
        self._announced_assistant_id = message["id"]
        for call in message.get("tool_calls") or []:
            self._call_info[call["id"]] = {
                "name": call["name"], "args": call.get("arguments") or {},
            }
        wire: dict = {
            "role": "assistant",
            "content": message.get("content") or "",
            "refusal": None,
        }
        if message.get("tool_calls"):
            wire["tool_calls"] = _wire_tool_calls(message["tool_calls"])
        # CAgent persists before step_end/gating, so message["id"] is the DB
        # row id; carrying it lets the live UI diverge from this reply.
        await self._emit(
            StreamEventType.ASSISTANT_MESSAGE, json.dumps(wire, ensure_ascii=False),
            message_id=message.get("id"),
        )
        if message.get("content"):
            await self._emit(StreamEventType.TEXT, message["content"])

    # ---- event bridge ----

    async def _on_event(self, event: dict) -> None:
        if event.get("event") != "step_end":
            return
        for message in event.get("messages", []):
            role = message.get("role")
            if role == "assistant":
                if message.get("id") != self._announced_assistant_id:
                    await self._announce_assistant(message)
            elif role == "tool":
                call_id = message.get("tool_call_id")
                info = self._call_info.get(call_id, {})
                await self._emit(StreamEventType.TOOL_MESSAGE, json.dumps({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": message.get("content", ""),
                }, ensure_ascii=False))
                await self._emit(StreamEventType.TOOL_RESULT, {
                    "call_id": call_id,
                    "name": info.get("name", "unknown"),
                    "result": _truncate_result(message.get("content", "")),
                }, images=(message.get("metadata") or {}).get("images") or None)

    async def _emit(
        self, event_type: StreamEventType, data, images: list[dict] | None = None,
        message_id: str | None = None, client_id: str | None = None,
    ) -> None:
        if not isinstance(data, str):
            data = json.dumps(data, ensure_ascii=False)
        # Bounded queue: the agent loop blocks until the consumer drains, which
        # keeps a long turn from outrunning the runner's event relay.
        await self._events.put(StreamEvent(
            type=event_type, data=data, images=images, message_id=message_id,
            client_id=client_id,
        ))
