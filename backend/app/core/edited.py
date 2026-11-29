"""Manual edits of past transcript rows.

An edit never changes a row in place (see app.core.borrowed: rows are only
ever soft-deleted with a reason). It swaps the row for a copy in one step
(db.replace_message):

- the old row is soft-deleted with metadata.edited_to = <new id>;
- the new row keeps the old row's role, from_session_id, created_at (so it
  sits in the same place) and metadata, plus edit_from = <old id> and
  edited_at = when the edit happened. Edits of edits chain through
  edit_from; the old row's deleted_at equals the new row's edited_at.

Editable: user input, agent replies (only their text; tool_calls stay, or
the history would hold unpaired calls), turn / range / branch summaries and
whole-history summaries (compression_completed marks; only their text).
Tool results, framework marks and deleted rows are not.

CAgent fields an edit must carry over unchanged (re-check them when CAgent
changes its record format): cagent_name (user-row name: turn_summary,
range_summary, ...), replaced_message_ids (what a summary covers),
through_message_id and compression_id (a compression_completed mark's
boundary and its compression_started mark), tool_calls (agent rows). They
survive because the whole metadata / payload is copied and only the text
is replaced.

Readers that follow edits: as_of (a branch made before the edit keeps the
old version), compressed_messages (an edited summary still expands to what
the original covered: the covered rows name the first id of the chain in
compressed_by), locate_message (edited_to leads from an old id to the
current row).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from app.core.compressed import is_completed_mark, mark_payload
from app.models.domain import Message, MessageRole

EDIT_FROM = "edit_from"
EDITED_TO = "edited_to"
EDITED_AT = "edited_at"


class NotEditable(ValueError):
    """The row's kind can't be edited."""


def replacement(message: Message, text: str) -> tuple[str, dict]:
    """(content, metadata) of the edited copy of `message`."""
    if message.role == MessageRole.USER:
        content = text
    elif message.role == MessageRole.AGENT:
        try:
            payload = json.loads(message.content)
        except (ValueError, TypeError):
            payload = None
        if not isinstance(payload, dict):
            raise NotEditable("this reply is stored in a legacy format and cannot be edited")
        content = json.dumps({**payload, "content": text}, ensure_ascii=False)
    elif is_completed_mark(message):
        content = json.dumps({**mark_payload(message), "content": text}, ensure_ascii=False)
    elif message.role == MessageRole.MARK:
        raise NotEditable("internal marks cannot be edited")
    else:
        raise NotEditable("only user messages, replies and summaries can be edited")
    metadata = {
        **(message.metadata or {}),
        EDIT_FROM: message.id,
        EDITED_AT: datetime.now(timezone.utc).isoformat(),
    }
    return content, metadata


def current_text(message: Message) -> str:
    """The editable text of a row (what replacement() replaces)."""
    if message.role == MessageRole.AGENT:
        try:
            payload = json.loads(message.content)
        except (ValueError, TypeError):
            return message.content
        return (payload.get("content") or "") if isinstance(payload, dict) else message.content
    if message.role == MessageRole.MARK:
        return (mark_payload(message) or {}).get("content") or ""
    return message.content


def edited_after(message: Message, snapshot: datetime) -> bool:
    """`message` is an edited copy written after `snapshot`."""
    stamp = (message.metadata or {}).get(EDITED_AT)
    if not stamp:
        return False
    try:
        edited = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return False
    if edited.tzinfo is None:
        edited = edited.replace(tzinfo=timezone.utc)
    return edited > snapshot


def original_id(rows_by_id: dict[str, Message], message_id: str) -> str:
    """The first id of `message_id`'s edit chain (follows edit_from back)."""
    seen = {message_id}
    current = rows_by_id.get(message_id)
    while current is not None:
        previous = (current.metadata or {}).get(EDIT_FROM)
        if not previous or previous in seen:
            break
        seen.add(previous)
        message_id = previous
        current = rows_by_id.get(previous)
    return message_id
