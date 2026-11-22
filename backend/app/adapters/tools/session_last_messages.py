import logging

from app.adapters.tools.base import BaseTool
from app.adapters.tools.registry import register_tool
from app.adapters.tools.session_get import gateway_get

logger = logging.getLogger("augentia.tool.session_last_messages")

_MAX_N = 50
# Per-message cap so one huge tool output can't flood the caller's context.
_MAX_CHARS = 8000


@register_tool
class SessionLastMessagesTool(BaseTool):
    name = "session_last_messages"
    requires_approval = False
    description = (
        "Read the last N messages of another agent session's transcript "
        "(default N=1: only the latest message). Each message shows its role "
        "(user, agent, tool_call, tool), time, and sender session if it came "
        "from session_send. Read-only.\n\n"
        "Use this after session_get reports WAITING_USER to tell whether the "
        "session finished its task, is asking a question, or ran into an "
        "error. Raise N to see more context."
    )

    def parameters_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "The UUID of the session to read.",
                },
                "n": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": _MAX_N,
                    "default": 1,
                    "description": f"How many of the newest messages to return (1-{_MAX_N}, default 1).",
                },
            },
            "required": ["session_id"],
            "additionalProperties": False,
        }

    async def execute(self, session_id: str, n: int = 1) -> str:
        try:
            n = int(n)
        except (TypeError, ValueError):
            return f"Error: n must be an integer, got {n!r}."
        n = max(1, min(n, _MAX_N))

        resp, error = await gateway_get(f"/api/v1/sessions/{session_id}/messages")
        if error:
            return error
        if resp.status_code == 404:
            return f"Error: Session {session_id} not found."
        if resp.status_code != 200:
            return f"Error: Gateway returned {resp.status_code}: {resp.text[:300]}"
        try:
            messages = resp.json()
        except ValueError:
            return f"Error: Gateway returned a non-JSON body: {resp.text[:300]}"
        if not isinstance(messages, list):
            return f"Error: Unexpected response from gateway: {resp.text[:300]}"
        if not messages:
            return f"Session {session_id} has no messages yet."

        last = messages[-n:]
        parts = [
            f"Last {len(last)} of {len(messages)} message(s) in session {session_id}, oldest first:"
        ]
        for i, m in enumerate(last, start=len(messages) - len(last) + 1):
            header = f"--- #{i} role={m.get('role')} at={m.get('created_at')}"
            if m.get("from_session_id"):
                header += f" from={m['from_session_id']}"
            content = str(m.get("content") or "")
            if len(content) > _MAX_CHARS:
                content = (
                    content[:_MAX_CHARS]
                    + f"\n[... truncated, {len(content) - _MAX_CHARS} more chars]"
                )
            parts.append(f"{header} ---\n{content}")
        return "\n".join(parts)
