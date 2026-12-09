"""Turn the raw ``GET /messages`` rows into turns and steps.

The router hands back the client-facing transcript: framework marks
(``turn_end``, ``compression_started``) are already filtered out, so a turn
boundary is simply "a user row starts a new turn". Rows have these shapes
(``app/adapters/cagent_store.py``):

    user       content: plain text, possibly prefixed "[from-session:<id>] "
    agent      content: {"role": "assistant", "content": ..., "tool_calls": [...]}
    tool       content: {"role": "tool", "tool_call_id": ..., "content": ...}
    tool_call  legacy split row: {"name": ..., "args": {...}}

A summary (turn / range / branch summary) is a *user* row whose metadata
carries ``cagent_name``; it stands for rows a summary replaced and must not
count as a turn of its own.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

SUMMARY_NAMES = ("turn_summary", "range_summary", "branch_summary")
NAME_KEY = "cagent_name"
_SENDER_RE = re.compile(r"^\[from-session:([^\]]*)\]\s?")
_ONELINE_RE = re.compile(r"\s+")

DEFAULT_MAX_CHARS = 8000


def _loads(text: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def one_line(text: str, limit: int = 300) -> str:
    flat = _ONELINE_RE.sub(" ", text).strip()
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def clip(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    return f"{text[:limit]}\n[... {len(text) - limit} more chars truncated]"


# ---- one row ----


def summary_kind(row: dict) -> str | None:
    """turn_summary / range_summary / branch_summary, or None for real input."""
    name = (row.get("metadata") or {}).get(NAME_KEY)
    return name if name in SUMMARY_NAMES else None


def user_text(row: dict) -> tuple[str | None, str]:
    """(sender session id, text) with the "[from-session:...]" prefix split off."""
    content = str(row.get("content") or "")
    match = _SENDER_RE.match(content)
    if match:
        return match.group(1), content[match.end():]
    return row.get("from_session_id"), content


def decode_agent(row: dict) -> tuple[str, list[dict]]:
    """(text, tool calls as {"id", "name", "arguments"}) for an agent row."""
    payload = _loads(str(row.get("content") or ""))
    if not isinstance(payload, dict) or payload.get("role") != "assistant":
        # Legacy rows stored plain assistant text.
        return str(row.get("content") or ""), []
    text = payload.get("content")
    text = text if isinstance(text, str) else ""
    calls: list[dict] = []
    for raw in payload.get("tool_calls") or []:
        if not isinstance(raw, dict):
            continue
        function = raw.get("function") if isinstance(raw.get("function"), dict) else {}
        # Native wire format nests name/arguments under "function"; the
        # CAgent-internal shape ({"id","name","arguments"}) is accepted too.
        name = function.get("name") or raw.get("name") or "?"
        arguments = function.get("arguments") if "arguments" in function else raw.get("arguments")
        if isinstance(arguments, str):
            parsed = _loads(arguments)
            arguments = parsed if parsed is not None else arguments
        calls.append({
            "id": str(raw.get("id") or f"call_{len(calls)}"),
            "name": str(name),
            "arguments": arguments if arguments is not None else {},
        })
    return text, calls


def decode_tool(row: dict) -> tuple[str | None, str]:
    payload = _loads(str(row.get("content") or ""))
    if isinstance(payload, dict) and payload.get("role") == "tool":
        return payload.get("tool_call_id"), str(payload.get("content") or "")
    return row.get("tool_call_id"), str(row.get("content") or "")


# ---- turns ----


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: Any
    result: str | None = None
    result_from_step: int | None = None

    @property
    def has_result(self) -> bool:
        return self.result is not None

    def args_line(self, limit: int = 200) -> str:
        if isinstance(self.arguments, str):
            return one_line(self.arguments, limit)
        try:
            return one_line(json.dumps(self.arguments, ensure_ascii=False, sort_keys=False), limit)
        except (TypeError, ValueError):
            return one_line(str(self.arguments), limit)


@dataclass
class Step:
    """One model call inside a turn: its text and the tools it asked for."""

    index: int  # 1-based, for display
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    at: str | None = None

    def tool_names(self) -> list[str]:
        return [c.name for c in self.tool_calls]

    @property
    def has_text(self) -> bool:
        return bool(self.text.strip())


@dataclass
class Turn:
    index: int                      # position among all turns (summaries included)
    message_id: str | None = None
    sender: str | None = None
    text: str = ""
    kind: str | None = None          # summary kind, None for real input
    joined_from: dict | None = None  # branch_summary rows: dispatch result
    at: str | None = None
    steps: list[Step] = field(default_factory=list)
    # 1-based position among input turns only: the number the tools' `turn`
    # argument takes, so a listing and an index always agree.
    input_no: int | None = None

    @property
    def is_input(self) -> bool:
        return self.kind is None

    @property
    def number(self) -> int:
        """What to call this turn when showing it to a person.

        Input turns use their 1-based input position (the tools' `turn`
        argument). Anything else is named by its position in the transcript
        and printed differently, so the two never look like the same number.
        """
        return self.input_no if self.input_no is not None else self.index

    def text_steps(self) -> list[Step]:
        return [s for s in self.steps if s.has_text]

    def tool_calls(self) -> list[ToolCall]:
        return [call for step in self.steps for call in step.tool_calls]

    @property
    def final_text(self) -> str:
        texts = self.text_steps()
        return texts[-1].text if texts else ""


@dataclass
class Transcript:
    turns: list[Turn]
    messages: int
    orphan_results: list[str] = field(default_factory=list)

    def inputs(self) -> list[Turn]:
        """Only the turns a person (or another session) actually started."""
        return [t for t in self.turns if t.is_input]

    def turn(self, index: int) -> Turn:
        """1-based index over *input* turns (summaries are skipped)."""
        if isinstance(index, bool) or not isinstance(index, int):
            try:
                index = int(index)
            except (TypeError, ValueError):
                raise IndexError(f"turn must be a whole number, got {index!r}") from None
        inputs = self.inputs()
        if not inputs:
            raise IndexError("this transcript has no user input yet")
        if index < 1 or index > len(inputs):
            raise IndexError(
                f"turn must be 1..{len(inputs)} (oldest = 1); got {index}")
        return inputs[index - 1]


def build(messages: list[dict]) -> Transcript:
    turns: list[Turn] = []
    by_call: dict[str, ToolCall] = {}
    legacy: list[ToolCall] = []
    orphan: list[str] = []
    current: Turn | None = None

    for row in messages:
        if not isinstance(row, dict):
            continue
        role = str(row.get("role") or "")
        at = row.get("created_at")

        if role == "user":
            sender, text = user_text(row)
            metadata = row.get("metadata") or {}
            current = Turn(
                index=len(turns) + 1,
                message_id=row.get("id"),
                sender=sender,
                text=text,
                kind=summary_kind(row),
                joined_from=metadata.get("joined_from") if isinstance(metadata, dict) else None,
                at=at,
            )
            turns.append(current)
            continue

        if role not in ("agent", "tool", "tool_call"):
            # system / unknown rows carry no turn content.
            continue

        if current is None:
            # Output with no user row before it (a rewrite or an injected turn):
            # keep it under a synthetic turn so nothing is lost.
            current = Turn(index=len(turns) + 1, message_id=None, sender=None,
                           text="(no user input: earlier rows were replaced)", kind="orphan", at=at)
            turns.append(current)

        if role == "agent":
            text, calls = decode_agent(row)
            step = Step(index=len(current.steps) + 1, text=text, at=at)
            for call in calls:
                view = ToolCall(call["id"], call["name"], call["arguments"])
                by_call.setdefault(view.id, view)
                step.tool_calls.append(view)
            current.steps.append(step)
        elif role == "tool_call":
            # Legacy split rows (the removed engine): the call and its result
            # are two separate rows, so build the call here and let the next
            # "tool" row fill the result.
            payload = _loads(str(row.get("content") or "")) or {}
            name = str(payload.get("name") or "?")
            args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
            step = Step(index=len(current.steps) + 1, at=at)
            view = ToolCall(f"legacy_{len(legacy)}", name, args)
            legacy.append(view)
            step.tool_calls.append(view)
            current.steps.append(step)
        elif role == "tool":
            call_id, result = decode_tool(row)
            target = by_call.get(call_id) if call_id else None
            if target is None and legacy:
                # A legacy result with no call id: it answers the oldest
                # legacy call still waiting for one.
                target = legacy.pop(0)
            if target is None:
                orphan.append(one_line(result, 120))
                continue
            target.result = result
            target.result_from_step = len(current.steps)
        # Anything else (system, unknown) is ignored.

    for position, turn in enumerate((t for t in turns if t.is_input), start=1):
        turn.input_no = position
    return Transcript(turns=turns, messages=len(messages), orphan_results=orphan)
