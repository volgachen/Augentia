import json
import logging
import os
import httpx

from app.auth import internal_auth_headers
from app.adapters.tools.base import BaseTool
from app.adapters.tools.registry import register_tool

logger = logging.getLogger("augentia.tool.subagent")

_CREATE_SESSION_TIMEOUT = 30
_POST_MESSAGE_TIMEOUT = 15
_GET_SESSION_TIMEOUT = 15


@register_tool
class SubagentTool(BaseTool):
    name = "subagent"
    description = (
        "Launch a new subagent session to handle a task in the background. The subagent runs independently — "
        "you get back a session ID immediately and continue your work without waiting."
    )

    def parameters_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "agent_id": {
                    "type": "string",
                    "description": (
                        "Agent template ID to spawn. Only templates registered "
                        "in the gateway are available."
                    ),
                },
                "task": {
                    "type": "string",
                    "description": (
                        "The task for the subagent to perform. Be specific — include "
                        "what to do, what output format you expect, and any "
                        "constraints. This is sent as the first message."
                    ),
                },
                "description": {
                    "type": "string",
                    "description": "Short label (3-5 words) describing the task, for logging.",
                },
                "working_dir": {
                    "type": "string",
                    "description": (
                        "Directory the subagent works in. Must already exist. "
                        "A relative path resolves against the caller's working "
                        "directory. Omit to inherit the caller's working "
                        "directory (the usual choice)."
                    ),
                },
            },
            "required": ["agent_id", "task"],
            "additionalProperties": False,
        }

    async def execute(
        self,
        agent_id: str,
        task: str,
        description: str | None = None,
        working_dir: str | None = None,
    ) -> str:
        parent_session_id = self.session_id
        gateway_url = os.getenv("GATEWAY_URL", "http://localhost:12598")
        base = gateway_url.rstrip("/")

        # ---- Build create-session body ----
        body: dict = {"agent_id": agent_id}
        if parent_session_id:
            body["parent_session_id"] = parent_session_id

        # Where the subagent works: an explicit working_dir, else the caller's.
        # Resolved before anything is created, so a bad path costs no session.
        source_dir, error = self._resolve_working_dir(working_dir)
        if error:
            return error
        if source_dir is None:
            # No explicit dir and the caller has none either: fall back to the
            # parent session's (kept for callers that only pass an id).
            source_dir = await self._parent_working_dir(base, parent_session_id)

        if source_dir:
            body["source_dir"] = source_dir
            body["create_mode"] = "use_existing_directory"

        label = description or f"subagent:{agent_id}"
        # Persist the task description as the session's title so spawned
        # sub-sessions are identifiable in the UI (not just an auto agent-name
        # label). Falls back to the same string used for logging.
        body["title"] = label
        logger.info(
            "launching %s agent=%s parent=%s",
            label, agent_id, parent_session_id,
        )

        # ---- 1) Create the session ----
        # trust_env=False: these calls always target our own gateway on
        # localhost, so they must bypass any HTTP(S)_PROXY / system proxy (a VPN
        # proxy would otherwise intercept the loopback request and 502).
        try:
            async with httpx.AsyncClient(
                timeout=_CREATE_SESSION_TIMEOUT, trust_env=False
            ) as client:
                resp = await client.post(
                    f"{base}/api/v1/sessions",
                    headers={"content-type": "application/json", **internal_auth_headers()},
                    content=json.dumps(body),
                )
        except httpx.TimeoutException:
            return "Error: Gateway timeout while creating subagent session."
        except httpx.ConnectError:
            return (
                f"Error: Cannot connect to gateway at {gateway_url}. "
                "Is Augentia running?"
            )
        except Exception as e:
            logger.exception("unexpected error creating subagent session")
            return f"Error: Unexpected error creating subagent session: {e}"

        if resp.status_code != 201:
            return self._format_create_error(resp, agent_id, parent_session_id)

        session = resp.json()
        new_id = session["id"]
        logger.info("subagent session created id=%s label=%s", new_id, label)

        # ---- 2) Send the first task ----
        # from_session_id makes the gateway prefix the stored row with
        # "[from-session:<parent>] " and record the column, so the child knows
        # which session dispatched it.
        msg_body: dict = {"content": task}
        if parent_session_id:
            msg_body["from_session_id"] = parent_session_id
        try:
            async with httpx.AsyncClient(
                timeout=_POST_MESSAGE_TIMEOUT, trust_env=False
            ) as client:
                msg_resp = await client.post(
                    f"{base}/api/v1/sessions/{new_id}/messages",
                    headers={"content-type": "application/json", **internal_auth_headers()},
                    content=json.dumps(msg_body),
                )
        except httpx.TimeoutException:
            return (
                f"Session created (id={new_id}) but posting the first message "
                f"timed out. The session exists but has no task yet."
            )
        except Exception as e:
            logger.exception("unexpected error posting first message to %s", new_id)
            return (
                f"Session created (id={new_id}) but posting the first message "
                f"failed: {e}. The session exists but has no task yet."
            )

        if msg_resp.status_code != 202:
            body_text = msg_resp.text
            logger.warning(
                "post message returned %d for session=%s: %s",
                msg_resp.status_code, new_id, body_text,
            )
            return (
                f"Session created (id={new_id}) but posting first message returned "
                f"{msg_resp.status_code}: {body_text[:300]}. "
                "The session may not have received the task."
            )

        # ---- Result ----
        lines = [
            f"Subagent launched: {label}",
            f"  session_id: {new_id}",
        ]
        if source_dir:
            lines.append(f"  working_dir: {source_dir}")

        return "\n".join(lines)

    def _resolve_working_dir(self, working_dir: str | None) -> tuple[str | None, str | None]:
        """(absolute existing directory or None, error text or None).

        A relative path resolves against the caller's own working directory, so
        an agent can say "the sibling repo next to me" without knowing absolute
        paths. A missing directory is refused here rather than left to the
        gateway: the model gets a message it can act on, and no session is
        created for a typo.
        """
        if not working_dir or not str(working_dir).strip():
            return None, None
        raw = os.path.expanduser(str(working_dir).strip())
        base = self.working_dir
        relative = not os.path.isabs(raw)
        if relative and base:
            raw = os.path.join(base, raw)
        path = os.path.abspath(raw)
        if not os.path.isdir(path):
            hint = f" (resolved against your working directory {base})" if relative and base else ""
            return None, (
                f"Error: working_dir does not exist: {path}{hint}. "
                "Pass an existing directory, or omit working_dir to inherit yours."
            )
        return path, None

    @staticmethod
    def _format_create_error(
        resp: httpx.Response, agent_id: str, parent_session_id: str | None
    ) -> str:
        detail = "unknown error"
        try:
            detail = resp.json().get("detail", detail)
        except Exception:
            detail = resp.text[:500]

        if resp.status_code == 404:
            return (
                f"Error: {detail} (agent_id='{agent_id}' or "
                f"parent_session_id='{parent_session_id}' not found)."
            )
        if resp.status_code == 400:
            return f"Error: {detail}"
        if resp.status_code == 409:
            return f"Error: {detail}"
        logger.error("create session failed status=%d body=%s", resp.status_code, detail)
        return f"Error: Gateway returned {resp.status_code}: {detail}"

    async def _parent_working_dir(
        self, base: str, parent_session_id: str | None
    ) -> str | None:
        if not parent_session_id:
            return None
        try:
            async with httpx.AsyncClient(
                timeout=_GET_SESSION_TIMEOUT, trust_env=False
            ) as client:
                resp = await client.get(
                    f"{base}/api/v1/sessions/{parent_session_id}",
                    headers=internal_auth_headers(),
                )
        except Exception:
            logger.exception(
                "failed to fetch parent session %s", parent_session_id
            )
            return None
        if resp.status_code != 200:
            logger.warning(
                "parent session %s lookup returned %d", parent_session_id, resp.status_code
            )
            return None
        return resp.json().get("working_dir")
