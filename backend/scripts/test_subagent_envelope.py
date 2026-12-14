"""Offline checks for the subagent "envelope": the child session must know
who dispatched it.

Fully isolated: MockMemoryDatabase, scripted model, and a recording fake in
place of httpx.AsyncClient — no network, no server, never touches
backend/.env's real database or the running gateway on :12598.

Covers:
  - runtime_context_prompt: a session with parent_session_id gets the two
    "Dispatched by session" / "Reply to that session" lines with the right id
  - runtime_context_prompt: a session without a parent is byte-identical to
    the pre-change output (the expected string is spelled out below)
  - effective_system_prompt: a template with config.append_runtime_context=false
    does not get the lines either (the two xhs templates)
  - replace_runtime_working_dir still rewrites the working-directory line in
    a prompt that carries the new lines
  - SubagentTool.execute: the first task message carries from_session_id =
    the parent session id, and omits the key entirely without a parent

Run from backend/:  python scripts/test_subagent_envelope.py
"""
import asyncio
import json
import os
import platform
import shutil
import sys
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="augentia-envelope-"))
# Must be set before _common loads .env (load_dotenv does not override).
os.environ["DB_TYPE"] = "sqlite"
os.environ["SQLITE_PATH"] = str(_TMP / "test.db")
os.environ["AUGENTIA_HOME"] = str(_TMP / "home")
os.environ["AUGENTIA_AUTH_ENABLED"] = "false"
os.environ["GATEWAY_URL"] = "http://gateway.invalid:1"

import _common  # noqa: E402,F401 — sys.path + logging
from _common import fail, info, ok, section  # noqa: E402

import httpx  # noqa: E402

from app.core.session_prompt import (  # noqa: E402
    effective_system_prompt,
    replace_runtime_working_dir,
    runtime_context_prompt,
)
from app.db.mock import MockMemoryDatabase  # noqa: E402
from app.models.domain import AgentTemplate, AgentType, MessageRole, Session  # noqa: E402

FAILURES: list[str] = []

PARENT_ID = "parent-session-0001"
AGENT_ID = "agent-envelope"
CHILD_ID = "child-session-0001"


def check(condition: bool, label: str, detail: str = "") -> None:
    if condition:
        ok(label)
    else:
        fail(label)
        FAILURES.append(label)
        if detail:
            info(detail)


def make_agent(config: dict) -> AgentTemplate:
    return AgentTemplate(id=AGENT_ID, name="envelope", description="",
                         agent_type=AgentType.TOOL_USE, system_prompt="BASE",
                         tool_names=[], config=config, openai_model="test-model")


# The exact text added when (and only when) session.parent_session_id is set.
PARENT_LINES = (
    f"- Dispatched by session: {PARENT_ID}\n"
    "- Reply to that session with the session_send tool "
    "(target_session_id = that id) when the task is done, when you are "
    "blocked, or when you need a decision."
)


def shell_note() -> str:
    """The Windows shell note runtime_context_prompt appends, recomputed here
    so the byte-for-byte comparison below does not depend on this host."""
    if os.name != "nt":
        return ""
    bash_path = os.environ.get("AGENT_BASH_PATH") or shutil.which("bash")
    if bash_path:
        return (
            "\n- The bash tool resolves to Git Bash-compatible execution on this "
            "Windows host. POSIX shell syntax is supported."
            "\n- Use Windows drive-slash paths such as E:/Projects/AgentZoo "
            "for shell-compatible local paths."
            f"\n- Resolved bash executable: "
            f"{bash_path.replace(chr(92), '/')}"
        )
    return (
        "\n- The bash tool could not resolve a bash executable from "
        "AGENT_BASH_PATH or PATH, so it will fall back to the platform "
        "default shell. POSIX shell syntax may not be supported."
    )


def expected_no_parent_prompt(session: Session) -> str:
    """The runtime context as it was before this change, written out in full
    (copied from the pre-change runtime_context_prompt) so that "unchanged"
    is a byte-for-byte claim rather than "does not contain"."""
    working_dir = (session.working_dir or os.getcwd()).replace("\\", "/") \
        if os.name == "nt" else (session.working_dir or os.getcwd())
    return (
        "# Runtime context\n"
        f"- Operating system: {platform.platform()}\n"
        f"- Current working directory: {working_dir}\n"
        f"- Session start time: {session.created_at.isoformat()}"
        f"{shell_note()}"
    )


# ------------------------------------------------------------ runtime context

async def test_runtime_context(db: MockMemoryDatabase) -> None:
    section("runtime_context_prompt: a dispatched session learns its parent")
    wd = str(_TMP / "wd")
    child = await db.create_session(AGENT_ID, working_dir=wd, session_id=CHILD_ID,
                                    parent_session_id=PARENT_ID)
    out = runtime_context_prompt(child)
    info(out)
    check(f"- Dispatched by session: {PARENT_ID}" in out,
          f"contains '- Dispatched by session: {PARENT_ID}'")
    check(
        "- Reply to that session with the session_send tool "
        "(target_session_id = that id) when the task is done, when you are "
        "blocked, or when you need a decision." in out,
        "contains the session_send reply instruction",
    )
    check(out.endswith(PARENT_LINES + shell_note()),
          "the two lines sit right after the start time, before the shell note")
    check(PARENT_ID in out and "other-session" not in out, "no other session id leaks in")

    section("runtime_context_prompt: an operator session is byte-identical to before")
    plain = await db.create_session(AGENT_ID, working_dir=wd, session_id="s-plain")
    plain_out = runtime_context_prompt(plain)
    expected = expected_no_parent_prompt(plain)
    if plain_out == expected:
        ok("output equals the hard-coded pre-change string")
    else:
        check(False, "output equals the hard-coded pre-change string",
              f"got:\n{plain_out!r}\nwant:\n{expected!r}")
    check("Dispatched by session" not in plain_out and "session_send" not in plain_out,
          "no parent wording appears without a parent")

    section("runtime_context_prompt: empty-string parent is treated as no parent")
    blank = Session(agent_id=AGENT_ID, working_dir=wd, parent_session_id="")
    check(runtime_context_prompt(blank) == expected_no_parent_prompt(blank),
          "parent_session_id='' produces the no-parent prompt")


# -------------------------------------------------------- effective prompt

async def test_effective_system_prompt(db: MockMemoryDatabase) -> None:
    section("effective_system_prompt with append_runtime_context=false (xhs templates)")
    wd = str(_TMP / "wd")
    child = await db.create_session(AGENT_ID, working_dir=wd, session_id="s-child-2",
                                    parent_session_id=PARENT_ID)
    clean_agent = make_agent({"append_runtime_context": False})
    prompt = effective_system_prompt(clean_agent, child, additional_prompt="EXTRA")
    check(prompt == "BASE\n\nEXTRA",
          "append_runtime_context=false keeps the prompt clean",
          f"got {prompt!r}")
    check("Dispatched by session" not in prompt and PARENT_ID not in prompt,
          "the parent lines are not appended when the block is off")

    section("effective_system_prompt with the runtime block on")
    on_agent = make_agent({})
    prompt = effective_system_prompt(on_agent, child)
    check(prompt == "BASE\n\n" + runtime_context_prompt(child),
          "the runtime block (with the parent lines) is appended")
    check(PARENT_LINES in prompt, "both parent lines reach the system prompt")


# ------------------------------------------------------ replace_runtime_working_dir

async def test_replace_working_dir(db: MockMemoryDatabase) -> None:
    section("replace_runtime_working_dir still works next to the new lines")
    wd = str(_TMP / "wd")
    child = await db.create_session(AGENT_ID, working_dir=wd, session_id="s-child-3",
                                    parent_session_id=PARENT_ID)
    snapshot = effective_system_prompt(make_agent({}), child)
    new = replace_runtime_working_dir(snapshot, wd, "E:/elsewhere")
    if new is None:
        check(False, "the working-dir line is rewritten in a dispatched session's prompt",
              "replace_runtime_working_dir returned None")
    else:
        check("- Current working directory: E:/elsewhere" in new,
              "the working-dir line is rewritten in a dispatched session's prompt")
        check(new.count("- Current working directory: ") == 1, "still exactly one working-dir line")
        check(PARENT_LINES in new, "the parent lines survive the rewrite")
        check(new.replace("- Current working directory: E:/elsewhere",
                          f"- Current working directory: {wd.replace(chr(92), '/')}")
              == snapshot, "nothing but the working-dir line changed")
    check(replace_runtime_working_dir(snapshot, "D:/not-the-old-dir", "E:/x") is None,
          "a mismatched old dir is still refused (None)")


# ------------------------------------------------------------ subagent tool

class _Recorder:
    """Stands in for httpx.AsyncClient: records each request and answers it."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def factory(self, *args, **kwargs):
        recorder = self

        class Client:
            async def __aenter__(self_inner):
                return self_inner

            async def __aexit__(self_inner, *exc):
                return None

            async def post(self_inner, url, headers=None, content=None, **kw):
                recorder.requests.append(httpx.Request("POST", url, headers=headers, content=content))
                if url.endswith("/sessions"):
                    return httpx.Response(201, json={"id": CHILD_ID}, request=recorder.requests[-1])
                return httpx.Response(202, json={"ok": True}, request=recorder.requests[-1])

            async def get(self_inner, url, headers=None, **kw):
                recorder.requests.append(httpx.Request("GET", url, headers=headers))
                return httpx.Response(200, json={"working_dir": None}, request=recorder.requests[-1])

        return Client()


async def test_subagent_first_message() -> None:
    section("SubagentTool.execute: the first message carries from_session_id")
    import app.adapters.tools.subagent as sa

    real_client = sa.httpx.AsyncClient
    recorder = _Recorder()
    try:
        sa.httpx.AsyncClient = recorder.factory  # type: ignore[assignment]
        tool = sa.SubagentTool()

        # With a parent.
        tool.session_id = PARENT_ID
        result = await tool.execute(agent_id=AGENT_ID, task="do the thing")
        info(result.splitlines()[0])
        posts = [r for r in recorder.requests if r.method == "POST"]
        check(len(posts) == 2, f"two POSTs made (create + first message); got {len(posts)}")
        first = json.loads(posts[-1].content)
        check(first.get("from_session_id") == PARENT_ID,
              f"first message body has from_session_id={PARENT_ID!r}",
              f"body was {first!r}")
        check(first.get("content") == "do the thing", "the task text is unchanged")

        # Without a parent (no session context on the tool).
        recorder.requests.clear()
        tool_none = sa.SubagentTool()
        tool_none.session_id = None
        await tool_none.execute(agent_id=AGENT_ID, task="no parent")
        posts = [r for r in recorder.requests if r.method == "POST"]
        body = json.loads(posts[-1].content)
        check("from_session_id" not in body,
              "no parent -> the first message body has no from_session_id key",
              f"body was {body!r}")
        create = json.loads(posts[0].content)
        check("parent_session_id" not in create,
              "no parent -> the create body has no parent_session_id (unchanged)")
    finally:
        sa.httpx.AsyncClient = real_client  # type: ignore[assignment]


async def test_gateway_prefix(db: MockMemoryDatabase) -> None:
    """The existing gateway behavior the tool now relies on: a from_session_id
    on a message is stored on the row and prefixed into the text."""
    section("MockMemoryDatabase.add_message records from_session_id (what the tool relies on)")
    await db.create_session(AGENT_ID, working_dir=str(_TMP / "wd"), session_id="s-row",
                            parent_session_id=PARENT_ID)
    row = await db.add_message("s-row", MessageRole.USER,
                               f"[from-session:{PARENT_ID}] do it",
                               from_session_id=PARENT_ID)
    check(row.from_session_id == PARENT_ID, "the message row records from_session_id")
    check(row.content.startswith(f"[from-session:{PARENT_ID}] "),
          "the text carries the [from-session:<id>] prefix")


async def main() -> None:
    db = MockMemoryDatabase()
    await db.create_agent(make_agent({}))

    await test_runtime_context(db)
    await test_effective_system_prompt(db)
    await test_replace_working_dir(db)
    await test_subagent_first_message()
    await test_gateway_prefix(db)


if __name__ == "__main__":
    asyncio.run(main())
    print()
    if FAILURES:
        print(f"{len(FAILURES)} CHECK(S) FAILED")
        sys.exit(1)
    print("ALL SUBAGENT-ENVELOPE CHECKS PASSED")
