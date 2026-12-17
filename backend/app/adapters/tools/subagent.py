import asyncio
import json
import logging
import os
import uuid
import httpx

from app.auth import internal_auth_headers
from app.adapters.tools.base import BaseTool
from app.adapters.tools.registry import register_tool

logger = logging.getLogger("augentia.tool.subagent")

_CREATE_SESSION_TIMEOUT = 30
_POST_MESSAGE_TIMEOUT = 15
_GET_SESSION_TIMEOUT = 15
_GIT_TIMEOUT = 30


def _worktree_root() -> str:
    # AUGENTIA_WORKTREE_ROOT lets operators relocate subagent worktrees
    # globally. Resolved at call time (not import) so the env var stays mutable.
    default = os.path.join(
        os.path.dirname(__file__), "..", "..", "..", "tmp", "sessions"
    )
    return os.getenv("AUGENTIA_WORKTREE_ROOT", default)


@register_tool
class SubagentTool(BaseTool):
    name = "subagent"
    description = (
        "Launch a new subagent session to handle a complex, multi-step task "
        "in the background. The subagent runs independently — you get back a "
        "session ID immediately and continue your work without waiting.\n\n"
        "The subagent is told, in its own system prompt, to report back to you "
        "with session_send when it is done, blocked, or needs a decision — but "
        "nothing enforces that, and a model may skip it. Do not count on a "
        "message arriving: poll the session with session_get / "
        "session_last_messages (or list_subagents), or send it a follow-up "
        "with session_send.\n\n"
        "You can only launch available agent templates.\n\n"
        "Where it works:\n"
        "- working_dir given: the subagent works there (a relative path resolves "
        "against your own working directory). The directory must already exist; "
        "nothing is created for a missing path.\n"
        "- working_dir omitted: it inherits your working directory, which is "
        "usually right and is the default.\n\n"
        "Choose isolation=\"worktree\" when the subagent needs its own isolated "
        "copy of the code (e.g. for tasks that commit changes you want to "
        "review and merge separately). This creates a real git worktree on a "
        "new branch (subagent/<id>), based on working_dir (or on your working "
        "directory when that is omitted), so the subagent sees the current code "
        "and its commits land on that branch for you to merge later. If the "
        "source is not a git repo, it falls back to an isolated empty "
        "directory. Omit isolation to share the same directory."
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
                        "directory (the usual choice). With isolation='worktree' "
                        "this is the source the worktree is made from."
                    ),
                },
                "isolation": {
                    "type": "string",
                    "description": (
                        "'worktree' creates a git worktree on a new branch "
                        "(subagent/<id>) based on working_dir (or the caller's "
                        "working directory), so the subagent sees the current "
                        "code and commits there. Falls back to an isolated empty "
                        "directory when the source is not a git repo. Omit to "
                        "run in the same directory."
                    ),
                    "enum": ["worktree"],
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
        isolation: str | None = None,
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

        work_dir: str | None = None
        branch: str | None = None
        if isolation == "worktree":
            work_dir, branch = await self._make_worktree(source_dir)
            body["source_dir"] = work_dir
            body["create_mode"] = "use_existing_directory"
            logger.info(
                "worktree isolation: base=%s work_dir=%s branch=%s",
                source_dir, work_dir, branch,
            )
        elif source_dir:
            body["source_dir"] = source_dir
            body["create_mode"] = "use_existing_directory"

        label = description or f"subagent:{agent_id}"
        # Persist the task description as the session's title so spawned
        # sub-sessions are identifiable in the UI (not just an auto agent-name
        # label). Falls back to the same string used for logging.
        body["title"] = label
        logger.info(
            "launching %s agent=%s parent=%s isolation=%s",
            label, agent_id, parent_session_id, isolation or "none",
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
        if parent_session_id:
            lines.append(
                f"  parent_session_id: {parent_session_id} "
                "(it is told to report back with session_send, but that is not "
                "guaranteed — poll it or send it a follow-up)"
            )
        lines.append(f"  agent_id: {agent_id}")
        if isolation == "worktree":
            if branch:
                lines.append(f"  isolation: worktree (git, branch={branch})")
            else:
                lines.append(
                    "  isolation: worktree (scratch dir — the source directory "
                    "is not a git repo)"
                )
        elif isolation:
            lines.append(f"  isolation: {isolation}")
        if work_dir:
            lines.append(f"  working_dir: {work_dir}")
        elif source_dir:
            lines.append(
                f"  working_dir: {source_dir}"
                + (" (inherited)" if not working_dir else "")
            )
        lines.append("")
        if branch:
            lines.append(
                f"The subagent's commits land on branch '{branch}'. When it's "
                f"done, run `git merge {branch}` in your working directory to "
                "integrate them."
            )
        lines.append(f"Check progress: GET {base}/api/v1/sessions/{new_id}")
        lines.append(f"Send follow-up: POST {base}/api/v1/sessions/{new_id}/messages")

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

    async def _make_worktree(
        self, parent_dir: str | None
    ) -> tuple[str, str | None]:
        # Returns (work_dir, branch). branch is non-None only when we built a
        # real git worktree; otherwise we fall back to an empty scratch dir and
        # branch is None. work_dir always ends up created on disk (by git for
        # the worktree case, by os.makedirs for the fallback).
        short_id = uuid.uuid4().hex[:8]
        work_dir = os.path.abspath(os.path.join(_worktree_root(), short_id))

        if parent_dir and await self._is_git_repo(parent_dir):
            branch = f"subagent/{short_id}"
            # base = parent's current HEAD: the subagent continues from the
            # parent's working state, not from a remote ref. git creates work_dir.
            ok = await self._run_git(
                parent_dir,
                "worktree", "add", "-b", branch, work_dir, "HEAD",
            )
            if ok:
                return work_dir, branch
            logger.warning(
                "git worktree add failed for parent=%s; falling back to scratch dir",
                parent_dir,
            )

        # Fallback: isolated empty directory, no git.
        os.makedirs(work_dir, exist_ok=False)
        return work_dir, None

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
                "failed to fetch parent session %s for worktree", parent_session_id
            )
            return None
        if resp.status_code != 200:
            logger.warning(
                "parent session %s lookup returned %d", parent_session_id, resp.status_code
            )
            return None
        return resp.json().get("working_dir")

    @staticmethod
    async def _is_git_repo(path: str) -> bool:
        return await SubagentTool._run_git(
            path, "rev-parse", "--is-inside-work-tree"
        )

    @staticmethod
    async def _run_git(cwd: str, *args: str) -> bool:
        # exec (not shell) — no injection surface. Returns True on exit code 0.
        try:
            proc = await asyncio.create_subprocess_exec(
                "git", "-C", cwd, *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=_GIT_TIMEOUT
            )
        except (OSError, asyncio.TimeoutError):
            logger.exception("git %s in %s failed to run", " ".join(args), cwd)
            return False
        if proc.returncode != 0:
            logger.warning(
                "git %s in %s exited %s: %s",
                " ".join(args), cwd, proc.returncode,
                stderr.decode(errors="replace").strip()[:300],
            )
            return False
        return True
