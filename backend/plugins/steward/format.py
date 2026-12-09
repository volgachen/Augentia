"""Render turns and steps as compact text for the model.

Everything here is pure string shaping so it can be tested without a backend.
The guiding rule: one line per fact, no tables, and headings that say what the
reader is looking at, because a steward reads many sessions in one turn and the
output has to stay skimmable.
"""

from __future__ import annotations

from .transcript import Step, ToolCall, Transcript, Turn, clip, one_line

STATUS_MEANING = {
    "RUNNING": "a turn is in progress",
    "INITIALIZING": "starting up",
    "COMPRESSING": "busy compressing its history",
    "WAITING_USER": "idle: the last turn ended (done, asking, or failed — read the messages)",
    "WAITING_CONFIRM": "blocked: a tool call is waiting for a human approval",
    "DISPATCHING": "dispatch mode: branches run per message (see pending_joins)",
    "COMPLETED": "completed",
    "ERROR": "the session hit an error",
}

# Phrases that mean the agent ended its turn expecting an answer. Chinese has
# no question mark requirement of its own here, so the A-not-A and 是否/吗 forms
# are listed explicitly; they are what a coding agent actually writes.
_ASK_MARKERS = (
    "?", "？", "吗", "请确认", "需要你", "需要您", "是否", "要不要", "可以吗",
    "怎么办", "请决定", "等你", "等你决定", "你来定", "按建议",
    "which", "should i", "shall i", "do you want", "confirm", "your call",
    "awaiting", "waiting for", "please decide", "let me know", "what do you think",
)


def status_line(status: str | None) -> str:
    status = str(status or "?")
    meaning = STATUS_MEANING.get(status)
    return f"{status} ({meaning})" if meaning else status


def looks_like_question(text: str) -> bool:
    """Cheap heuristic: did the turn end waiting on a human decision?"""
    tail = (text or "").strip()
    if not tail:
        return False
    tail = tail[-600:].lower()
    return any(marker in tail for marker in _ASK_MARKERS)


# ---- turns ----


def turn_heading(turn: Turn, label: str = "turn") -> str:
    sender = f" from={turn.sender}" if turn.sender else ""
    kind = f" [{turn.kind}]" if turn.kind else ""
    marker = f"#{turn.number}" if turn.is_input else f"row {turn.index} (not a user turn)"
    head = f"{label} {marker}{kind}{sender} at={turn.at or '?'}"
    summary = one_line(turn.text, 160)
    return f"{head}\n  input: {summary}" if summary else head


def step_line(step: Step) -> str:
    text = one_line(step.text, 120)
    tools = ", ".join(step.tool_names())
    bits = []
    if text:
        bits.append(f'"{text}"')
    if tools:
        bits.append(f"tools: {tools}")
    return f"  step {step.index}: " + (" | ".join(bits) if bits else "(empty)")


def render_turn_index(transcript: Transcript, *, limit: int | None = None,
                      include_summaries: bool = False) -> str:
    """One block per user input, for picking which turn to read next."""
    turns = transcript.turns if include_summaries else transcript.inputs()
    if limit is not None and limit > 0:
        turns = turns[-limit:]
    if not turns:
        return "No user input in this session yet."
    lines = [f"{len(turns)} turn(s), oldest first:"]
    for turn in turns:
        sender = f" from={turn.sender}" if turn.sender else ""
        tools = sum(len(s.tool_calls) for s in turn.steps)
        kind = f" [{turn.kind}]" if turn.kind else ""
        lines.append(
            f"#{turn.number}{kind}{sender} at={turn.at or '?'} "
            f"steps={len(turn.steps)} tools={tools}"
        )
        lines.append(f"    {one_line(turn.text, 220) or '(empty)'}")
    return "\n".join(lines)


def render_text_steps(turn: Turn, *, max_chars: int) -> str:
    """The turn's text output, step by step, tool-only steps named but not dumped."""
    lines = [turn_heading(turn)]
    if not turn.steps:
        lines.append("  (no model output recorded for this turn)")
        return "\n".join(lines)
    texts = [s for s in turn.steps if s.has_text]
    skipped = len(turn.steps) - len(texts)
    if not texts:
        lines.append(f"  (no text output: all {len(turn.steps)} step(s) were tool calls only)")
        for step in turn.steps:
            lines.append(step_line(step))
        return "\n".join(lines)
    for step in texts:
        lines.append(f"  --- step {step.index} ({step.at or '?'}) ---")
        lines.append(clip(step.text, max_chars))
    if skipped:
        lines.append(f"  [{skipped} other step(s) had no text; use the tool-call reader for those]")
    return "\n".join(lines)


# A whole turn's tool dump must not swamp the steward's context: one long
# coding turn can hold dozens of calls. Per-result caps alone don't bound the
# total, so the renderer also stops at the budget and says what it left out.
DEFAULT_TOTAL_CHARS = 30000


def render_tool_calls(turn: Turn, *, step: int | None = None, max_chars: int = 1200,
                      total_chars: int = DEFAULT_TOTAL_CHARS) -> str:
    """Every tool call in a turn (or one step), with an argument summary and result."""
    steps = turn.steps if step is None else [s for s in turn.steps if s.index == step]
    if step is not None and not steps:
        available = [s.index for s in turn.steps]
        return (f"turn #{turn.number} has no step {step}; "
                f"steps present: {available or 'none'}")
    lines = [turn_heading(turn)]
    total = 0
    budget = max(total_chars, max_chars)
    omitted: list[int] = []
    for current in steps:
        for call in current.tool_calls:
            total += 1
            header = f"  step {current.index} · {call.name}({call.args_line(300)})"
            if call.result is None:
                body = "    result: (not recorded: the turn was stopped or is still running)"
            else:
                rendered = clip(call.result, max_chars)
                body = (f"    result ({len(call.result)} chars):\n"
                        + "\n".join(f"      {line}" for line in rendered.splitlines() or [""]))
            if len(header) + len(body) > budget:
                omitted.append(current.index)
                continue
            budget -= len(header) + len(body)
            lines.append(header)
            lines.append(body)
    if total == 0:
        lines.append("  (this turn made no tool calls)")
    elif omitted:
        lines.append(f"  [{len(omitted)} call(s) left out to keep the reply small "
                     f"(steps {_ranges(sorted(set(omitted)))}); "
                     f"call again with step=<n> to read one]")
    return "\n".join(lines)


def _ranges(values: list[int]) -> str:
    """[10,11,12,20] -> "10-12, 20": a long omission list must stay one line."""
    if not values:
        return ""
    parts: list[str] = []
    start = previous = values[0]
    for value in values[1:]:
        if value == previous + 1:
            previous = value
            continue
        parts.append(f"{start}" if start == previous else f"{start}-{previous}")
        start = previous = value
    parts.append(f"{start}" if start == previous else f"{start}-{previous}")
    return ", ".join(parts)


# ---- sessions ----


def render_session_head(ep_label: str, session: dict, transcript: Transcript | None) -> str:
    rows = [
        f"endpoint: {ep_label}",
        f"session: {session.get('id')}  {session.get('title') or '(untitled)'}",
        f"agent: {session.get('agent_id') or '?'}",
        f"status: {status_line(session.get('status'))}",
    ]
    for key in ("working_dir", "last_message_at", "created_at",
                "pending_joins", "failed_joins", "parent_session_id"):
        value = session.get(key)
        if value not in (None, 0, ""):
            rows.append(f"{key}: {value}")
    if session.get("dispatch_mode"):
        rows.append("dispatch_mode: on (each message runs in a new branch)")
    if transcript is not None:
        inputs = transcript.inputs()
        steps = sum(len(t.steps) for t in transcript.turns)
        rows.append(f"transcript: {len(inputs)} user turn(s), {steps} step(s), "
                    f"{transcript.messages} row(s)")
    return "\n".join(rows)


def render_last_message(transcript: Transcript, *, max_chars: int = 2000) -> str:
    """The newest input turn: what was asked and what came back."""
    inputs = transcript.inputs()
    if not inputs:
        return "no user input yet."
    turn = inputs[-1]
    lines = [f"last input (#{turn.number}) at={turn.at or '?'}"
             + (f" from={turn.sender}" if turn.sender else "")]
    lines.append(clip(turn.text, max_chars) or "(empty)")
    final = turn.final_text
    if final.strip():
        asked = " (looks like it ends with a question)" if looks_like_question(final) else ""
        lines.append(f"last output (turn #{turn.number}, step {turn.text_steps()[-1].index}){asked}:")
        lines.append(clip(final, max_chars))
    elif turn.steps:
        lines.append(f"last output: (no text; {len(turn.tool_calls())} tool call(s) — "
                     f"the turn may still be running or was stopped)")
    return "\n".join(lines)


def render_overview(ep_label: str, rows: list[tuple[dict, Transcript | None]]) -> str:
    """A digest of several sessions: status, last activity, what needs a human."""
    if not rows:
        return f"{ep_label}: no sessions."
    need_attention: list[str] = []
    in_flight: list[str] = []
    done: list[str] = []
    for session, transcript in rows:
        sid = str(session.get("id") or "?")
        title = session.get("title") or "(untitled)"
        status = str(session.get("status") or "?")
        short = sid[:8]
        last = ""
        question = False
        if transcript is not None:
            inputs = transcript.inputs()
            if inputs:
                last = one_line(inputs[-1].final_text or inputs[-1].text, 140)
                question = looks_like_question(inputs[-1].final_text)
        entry = f"- {title} [{short}] {status}"
        if session.get("pending_joins"):
            entry += f" pending_joins={session['pending_joins']}"
        if session.get("failed_joins"):
            entry += f" failed_joins={session['failed_joins']}"
        if last:
            entry += f"\n    last: {last}"
        if status == "WAITING_CONFIRM":
            need_attention.append(entry + "\n    -> a tool call is waiting for your approval")
        elif status == "ERROR":
            need_attention.append(entry + "\n    -> the session is in ERROR")
        elif question:
            need_attention.append(entry + "\n    -> the last turn looks like it asks you something")
        elif status in ("RUNNING", "INITIALIZING", "COMPRESSING", "DISPATCHING"):
            in_flight.append(entry)
        else:
            done.append(entry)
    parts = [f"endpoint: {ep_label}"]
    for heading, group in (("needs you", need_attention),
                           ("in flight", in_flight),
                           ("idle / finished", done)):
        if group:
            parts.append(f"\n{heading} ({len(group)}):")
            parts.extend(group)
    return "\n".join(parts)
