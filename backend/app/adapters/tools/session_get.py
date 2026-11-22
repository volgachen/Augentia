import json
import logging
import os

import httpx

from app.auth import internal_auth_headers
from app.adapters.tools.base import BaseTool
from app.adapters.tools.registry import register_tool

logger = logging.getLogger("augentia.tool.session_get")

_GET_TIMEOUT = 15

# Fields of the gateway's Session that matter to an agent watching another
# session; the rest (prompt snapshots, branch bookkeeping) is noise here.
_FIELDS = (
    "id", "title", "agent_id", "status", "pending_joins", "failed_joins",
    "dispatch_mode", "parent_session_id", "working_dir",
    "created_at", "updated_at", "last_message_at",
)

_STATUS_HINTS = {
    "RUNNING": "a turn is in progress",
    "INITIALIZING": "the session is starting",
    "COMPRESSING": "busy compressing its history",
    "WAITING_USER": "idle: its last turn has ended (it may be done, asking a question, or reporting a failure; read its last messages to tell)",
    "WAITING_CONFIRM": "blocked: a tool call is waiting for a human to approve it",
    "DISPATCHING": "dispatch mode: branches are running or idle (see pending_joins)",
    "COMPLETED": "completed",
    "ERROR": "the session hit an error",
}


async def gateway_get(path: str) -> tuple[httpx.Response | None, str | None]:
    """GET `path` on the gateway: (response, None) or (None, error text)."""
    gateway_url = os.getenv("GATEWAY_URL", "http://localhost:12598")
    try:
        async with httpx.AsyncClient(timeout=_GET_TIMEOUT, trust_env=False) as client:
            resp = await client.get(
                f"{gateway_url.rstrip('/')}{path}", headers=internal_auth_headers(),
            )
    except httpx.TimeoutException:
        return None, f"Error: Gateway timeout on GET {path}."
    except httpx.ConnectError:
        return None, f"Error: Cannot connect to gateway at {gateway_url}. Is Augentia running?"
    except Exception as e:
        logger.exception("unexpected error on GET %s", path)
        return None, f"Error: Unexpected error: {e}"
    return resp, None


@register_tool
class SessionGetTool(BaseTool):
    name = "session_get"
    requires_approval = False
    description = (
        "Get the current state of another agent session: its status "
        "(RUNNING, WAITING_USER, WAITING_CONFIRM, ERROR, ...), title, agent, "
        "working directory and timestamps (last_message_at tells when it last "
        "made progress). Read-only.\n\n"
        "WAITING_USER only means the session's turn has ended; use "
        "session_last_messages to see whether it finished, is asking a "
        "question, or failed."
    )

    def parameters_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "The UUID of the session to inspect.",
                },
            },
            "required": ["session_id"],
            "additionalProperties": False,
        }

    async def execute(self, session_id: str) -> str:
        resp, error = await gateway_get(f"/api/v1/sessions/{session_id}")
        if error:
            return error
        if resp.status_code == 404:
            return f"Error: Session {session_id} not found."
        if resp.status_code != 200:
            return f"Error: Gateway returned {resp.status_code}: {resp.text[:300]}"
        try:
            session = resp.json()
        except ValueError:
            return f"Error: Gateway returned a non-JSON body: {resp.text[:300]}"
        view = {key: session.get(key) for key in _FIELDS if key in session}
        hint = _STATUS_HINTS.get(str(view.get("status")))
        if hint:
            view["status_meaning"] = hint
        return json.dumps(view, ensure_ascii=False, indent=2)
