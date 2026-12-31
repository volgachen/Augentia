"""Offline checks for file-backed agent templates (app/core/agent_files.py).

Hermetic: an isolated AUGENTIA_HOME and database. Drives the real FastAPI
app over an ASGI transport so the HTTP contract is what is tested, plus
the overlay directly where the HTTP layer would only get in the way.

Covers:
  - a template exported to a file takes over its table row; the file is
    re-read on every request (a hot edit shows at once); removing the
    directory hands the template back to the table
  - a template that exists only as a file creates and runs sessions
    (create session, set the session's config), and is listed
  - GET /agents marks every template with source / path / state / error
  - a broken file: GET /agents/{id}, POST /sessions, PUT /sessions/{id}/config
    answer 422 with the file and the reason; GET /agents lists a
    state="error" placeholder and keeps the other templates
  - PUT / DELETE /agents/{id} on a file-backed id answer 409; POST with a
    taken id answers 409; the prompt history of a file-backed template is []
  - YAML rules: unknown key, an id key, a missing or empty prompt, a prompt
    path escaping the directory, a bad tool name, a bad config, a bad
    agent_type, a non-mapping file
  - export_agents.py --check round-trips the exported files

Run from backend/:  python scripts/test_agent_files.py
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path

import httpx

import _common  # noqa: F401 — sys.path + logging
from _common import fail, ok, section, use_isolated_state

ROOT = use_isolated_state("augentia-agent-files-")
os.environ["AUGENTIA_AUTH_ENABLED"] = "false"

import app.adapters.tools  # noqa: E402,F401 — registers built-in tools
from app.core.agent_files import (  # noqa: E402
    AGENT_FILE, AgentFileError, AgentFileOverlay, agent_dir, agents_root, export_template,
    is_file_backed, load_agent_file,
)
from app.db.deps import get_db  # noqa: E402
from app.models.domain import AgentTemplate, AgentType  # noqa: E402

FAILURES: list[str] = []


def check(condition: bool, label: str) -> None:
    if condition:
        ok(label)
    else:
        fail(label)
        FAILURES.append(label)


def write_agent(agent_id: str, yaml_text: str, prompt: str = "You are a test agent.") -> Path:
    d = agent_dir(agent_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / AGENT_FILE).write_text(yaml_text, encoding="utf-8")
    (d / "prompt.md").write_text(prompt, encoding="utf-8")
    return d


def client() -> httpx.AsyncClient:
    import app.main  # noqa: F401 — registers routes and the error handler
    from app.main import app
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def make_template(**kw) -> AgentTemplate:
    fields = dict(name="DB Agent", description="row", agent_type=AgentType.TOOL_USE,
                  system_prompt="db prompt", tool_names=["read"], config={}, openai_model="gpt-4o")
    fields.update(kw)
    return AgentTemplate(**fields)


async def test_takeover_and_fallback():
    section("takeover, hot reload, fallback")
    db = get_db()
    base = make_template(id="takeover-1", name="Row Name")
    await db._db.create_agent(base)  # the raw table, past the overlay
    overlay = AgentFileOverlay(db._db)
    got = await overlay.get_agent("takeover-1")
    check(got.source == "db" and got.path is None and got.state == "loaded",
          f"a table row reports source=db: {got.source}/{got.state}")

    y, p, wrote = export_template(base)
    check(wrote and y.is_file() and p.is_file(), "export writes agent.yaml and prompt.md")
    got = await overlay.get_agent("takeover-1")
    check(got.source == "file" and got.path == str(y) and got.state == "loaded" and got.error is None,
          "the exported template is read from its file")
    check(got.system_prompt == "db prompt" and got.system_prompt_id is None,
          "prompt comes from prompt.md; no version id for a file")
    check(got.created_at.tzinfo is not None, "created_at is the yaml's mtime (aware)")

    # Hot edit: no cache, the next read sees the file as it is now.
    write_agent("takeover-1", "name: Edited Name\nmodel: gpt-x\ntool_names: [read]\n", prompt="edited")
    got = await overlay.get_agent("takeover-1")
    check(got.name == "Edited Name" and got.openai_model == "gpt-x" and got.system_prompt == "edited",
          "a hot edit to agent.yaml / prompt.md is visible on the next read")

    # Removing the directory hands the template back to the untouched row.
    shutil.rmtree(agent_dir("takeover-1"))
    check(not is_file_backed("takeover-1"), "no directory: not file-backed")
    got = await overlay.get_agent("takeover-1")
    check(got.source == "db" and got.name == "Row Name", "the table row is back")


async def test_file_only_agent_runs_sessions():
    section("a file-only template creates and configures sessions")
    write_agent("file-only", "name: File Only\nmodel: gpt-4o\ntool_names: [read]\n"
                "config:\n  compression_token_threshold: 600000\n", prompt="file prompt")
    db = get_db()
    check(db.get_agent.__self__.__class__.__name__ == "AgentFileOverlay" if hasattr(db.get_agent, "__self__") else True,
          "get_db() hands out the overlay")
    async with client() as c:
        r = await c.get("/api/v1/agents/file-only")
        check(r.status_code == 200, f"GET /agents/file-only: {r.status_code} {r.text[:120]}")
        body = r.json()
        check(body["source"] == "file" and body["state"] == "loaded" and body["path"].endswith("agent.yaml"),
              f"detail carries source/path/state: {body.get('source')}/{body.get('state')}")
        r = await c.post("/api/v1/sessions", json={"agent_id": "file-only"})
        check(r.status_code == 201, f"create a session on a file-only template: {r.status_code} {r.text[:160]}")
        sid = r.json()["id"]
        check(str(r.json().get("system_prompt_snapshot", "")).startswith("file prompt"),
              "the session snapshot starts with the file's prompt (runtime context appended as usual)")
        r = await c.put(f"/api/v1/sessions/{sid}/config", json={"config": {"max_steps": 7}})
        check(r.status_code == 200, f"PUT /sessions/{{id}}/config on a file-backed agent: {r.status_code} {r.text[:160]}")
        r = await c.get(f"/api/v1/sessions/{sid}/context-tokens")
        check(r.status_code == 200 and "context_tokens" in r.json(),
              f"offline context tokens work for a file-backed agent: {r.status_code}")
        r = await c.get(f"/api/v1/agents/file-only/system-prompt/history")
        check(r.status_code == 200 and r.json() == [], "prompt history of a file-backed template is []")
        r = await c.get("/api/v1/sessions")
        check(r.status_code == 200 and any(s["id"] == sid for s in r.json()), "the session is listed")


async def test_list_marks_every_template():
    section("GET /agents marks every template")
    write_agent("list-ok", "name: Listed\nmodel: gpt-4o\ntool_names: [read]\n")
    bad = agent_dir("list-bad")
    bad.mkdir(parents=True)
    (bad / AGENT_FILE).write_text("name: [unclosed\n", encoding="utf-8")
    async with client() as c:
        r = await c.get("/api/v1/agents")
        check(r.status_code == 200, f"one broken file does not break the list: {r.status_code}")
        by_id = {a["id"]: a for a in r.json()}
        check("main-agent" in by_id and by_id["main-agent"]["source"] == "db"
              and by_id["main-agent"]["path"] is None and by_id["main-agent"]["state"] == "loaded"
              and by_id["main-agent"]["error"] is None,
              "a table row: source=db, path=null, state=loaded, error=null")
        good = by_id.get("list-ok", {})
        check(good.get("source") == "file" and good.get("state") == "loaded" and good.get("error") is None
              and str(good.get("path", "")).endswith("agent.yaml"),
              "a good file: source=file, path=<agent.yaml>, state=loaded, error=null")
        err = by_id.get("list-bad", {})
        check(err.get("state") == "error" and err.get("source") == "file" and err.get("name") == "list-bad"
              and err.get("tool_names") == [] and err.get("config") == {} and "YAML" in str(err.get("error")),
              f"a broken file: state=error placeholder with the reason: {err.get('error')}")
        check(len(by_id) >= 3, "every template, broken or not, is in the list")


async def test_broken_file_blocks_single_reads():
    section("a broken file blocks single reads with 422")
    d = agent_dir("broken")
    d.mkdir(parents=True)
    (d / AGENT_FILE).write_text("name: Broken\nmodel: gpt-4o\ntool_names: [read]\n", encoding="utf-8")
    # prompt.md is missing: that is the defect.
    async with client() as c:
        r = await c.get("/api/v1/agents/broken")
        check(r.status_code == 422, f"GET /agents/broken -> 422: {r.status_code} {r.text[:160]}")
        det = r.json().get("detail", {})
        check(det.get("agent_file", "").endswith("prompt.md") and "missing" in det.get("error", ""),
              f"422 detail names the file and the reason: {det}")
        r = await c.post("/api/v1/sessions", json={"agent_id": "broken"})
        check(r.status_code == 422, f"POST /sessions on a broken file -> 422 (not 404): {r.status_code} {r.text[:160]}")
        r = await c.get("/api/v1/agents/broken/system-prompt/history")
        check(r.status_code == 422, f"prompt history of a broken file -> 422: {r.status_code}")
        # A session that already exists on this agent cannot be configured either.
        row = make_template(id="has-session")
        await get_db()._db.create_agent(row)
        r = await c.post("/api/v1/sessions", json={"agent_id": "has-session"})
        sid = r.json()["id"]
        write_agent("has-session", "name: Now Broken\ntool_names: [no_such_tool]\n")
        r = await c.put(f"/api/v1/sessions/{sid}/config", json={"config": {"max_steps": 3}})
        check(r.status_code == 422 and "agent_file" in r.text,
              f"PUT /sessions/{{id}}/config -> 422 naming the agent file when it is broken: {r.status_code} {r.text[:160]}")
        r = await c.get(f"/api/v1/sessions/{sid}/context-tokens")
        check(r.status_code == 422, f"offline context-tokens -> 422 for a broken agent file: {r.status_code}")
        r = await c.delete(f"/api/v1/sessions/{sid}")
        check(r.status_code == 204, "deleting the session still works")


async def test_writes_refused():
    section("409 on writes to a file-backed id")
    write_agent("managed", "name: Managed\ntool_names: [read]\n")
    bad = agent_dir("managed-bad")
    bad.mkdir(parents=True)  # a directory without agent.yaml is still managed
    row = make_template(id="row-agent")
    await get_db()._db.create_agent(row)
    async with client() as c:
        r = await c.put("/api/v1/agents/managed", json={"name": "x"})
        check(r.status_code == 409 and "managed by" in r.text and agent_dir("managed").name in r.text,
              f"PUT a file-backed id -> 409 naming the file: {r.status_code} {r.text[:160]}")
        r = await c.delete("/api/v1/agents/managed")
        check(r.status_code == 409, f"DELETE a file-backed id -> 409: {r.status_code}")
        r = await c.put("/api/v1/agents/managed-bad", json={"name": "x"})
        check(r.status_code == 409, f"a directory without agent.yaml is still refused: {r.status_code}")
        r = await c.post("/api/v1/agents", json={"id": "managed", "name": "x", "agent_type": "tool_use"})
        check(r.status_code == 409, f"POST with a file-backed id -> 409: {r.status_code} {r.text[:120]}")
        r = await c.put("/api/v1/agents/row-agent", json={"name": "Renamed"})
        check(r.status_code == 200 and r.json()["name"] == "Renamed", "a table row is still editable")
        r = await c.delete("/api/v1/agents/row-agent")
        check(r.status_code == 204, "a table row is still deletable")
        r = await c.post("/api/v1/agents", json={"name": "Fresh", "agent_type": "tool_use", "tool_names": ["read"]})
        check(r.status_code == 201 and r.json()["source"] == "db", "creating a table row still works")


async def test_yaml_rules():
    section("YAML rules")
    cases = [
        ("unknown-key", "name: X\nunknown_key: 1\ntool_names: [read]\n", "unknown key"),
        ("id-key", "id: elsewhere\nname: X\ntool_names: [read]\n", "unknown key"),
        ("empty-name", "name: '   '\ntool_names: [read]\n", "name is required"),
        ("bad-type", "name: X\nagent_type: other\ntool_names: [read]\n", "agent_type"),
        ("bad-tool", "name: X\ntool_names: [no_such_tool]\n", "Unknown tools"),
        ("bad-config", "name: X\ntool_names: [read]\nconfig:\n  engine: legacy\n", "engine"),
        ("bad-approvals", "name: X\ntool_names: [read]\nconfig:\n  tool_approvals: [read]\n",
         "tool_approvals must be an object"),
        ("bad-api-format", "name: X\ntool_names: [read]\napi_format: grpc\n", "api_format"),
        ("non-mapping", "- a\n- b\n", "must be a mapping"),
        ("escape", "name: X\ntool_names: [read]\nsystem_prompt_file: ../../prompt.md\n",
         "escapes the agent directory"),
        ("absolute", "name: X\ntool_names: [read]\nsystem_prompt_file: /etc/passwd\n",
         ("relative to the agent directory", "escapes the agent directory")),
        ("bad-name-type", "name: [x]\ntool_names: [read]\n", "name must be a string"),
        ("bad-tools-type", "name: X\ntool_names: read\n", "tool_names must be a list"),
    ]
    for agent_id, text, needle in cases:
        write_agent(agent_id, text)
        try:
            load_agent_file(agent_id)
            check(False, f"{agent_id}: refused")
        except AgentFileError as e:
            needles = needle if isinstance(needle, tuple) else (needle,)
            check(any(n in e.reason for n in needles) and e.path.endswith(AGENT_FILE),
                  f"{agent_id}: '{needle}' in reason ({e.reason[:70]})")
    # A missing prompt file, an empty one, and a non-UTF-8 one.
    d = write_agent("no-prompt", "name: X\ntool_names: [read]\n")
    (d / "prompt.md").unlink()
    try:
        load_agent_file("no-prompt")
        check(False, "missing prompt refused")
    except AgentFileError as e:
        check("missing" in e.reason and e.path.endswith("prompt.md"), "missing prompt.md names the file")
    write_agent("empty-prompt", "name: X\ntool_names: [read]\n", prompt="   \n")
    try:
        load_agent_file("empty-prompt")
        check(False, "empty prompt refused")
    except AgentFileError as e:
        check("empty" in e.reason, "empty prompt.md is refused")
    d = write_agent("binary-prompt", "name: X\ntool_names: [read]\n")
    (d / "prompt.md").write_bytes(b"\xff\xfe\x00bad")
    try:
        load_agent_file("binary-prompt")
        check(False, "non-utf8 prompt refused")
    except AgentFileError as e:
        check("UTF-8" in e.reason, "a non-UTF-8 prompt.md is refused")
    # A directory without agent.yaml.
    agent_dir("no-yaml").mkdir(parents=True)
    try:
        load_agent_file("no-yaml")
        check(False, "missing agent.yaml refused")
    except AgentFileError as e:
        check("agent.yaml is missing" in e.reason, "a directory without agent.yaml is refused")
    # The defaults: no model, no tools, no config, a custom prompt file name.
    write_agent("defaults", "name: Defaults\n", prompt="p")
    got = load_agent_file("defaults")
    check(got.openai_model == "gpt-4o" and got.tool_names == [] and got.config == {}
          and got.agent_type == AgentType.TOOL_USE and got.system_prompt == "p",
          "defaults: gpt-4o, no tools, empty config, tool_use, prompt.md")
    d = write_agent("custom-prompt", "name: Custom\nsystem_prompt_file: system.txt\n")
    (d / "system.txt").write_text("custom prompt", encoding="utf-8")
    check(load_agent_file("custom-prompt").system_prompt == "custom prompt",
          "system_prompt_file names another file in the directory")


async def test_export_check():
    """export_agents.py works against the backend's own database type; the
    app in this script runs on the mock, so give the script a throwaway
    sqlite database (what a real AUGENTIA_HOME would sit next to)."""
    section("export_agents.py --check round-trips")
    from app.db.sqlite import SqliteDatabase

    db_path = ROOT / "export.db"
    home = os.environ["AUGENTIA_HOME"]
    os.environ["DB_TYPE"] = "sqlite"
    os.environ["SQLITE_PATH"] = str(db_path)
    os.environ["AUGENTIA_HOME"] = str(ROOT / "export-home")
    row = make_template(id="export-me", name="Export Me", description="d",
                        tool_names=["read", "write"], config={"vision": True},
                        openai_model="gpt-x", openai_base_url="http://x", openai_api_format="responses")
    sdb = SqliteDatabase(str(db_path))
    try:
        await sdb.create_agent(row)
    finally:
        await sdb.close()
    spec = importlib.util.spec_from_file_location(
        "export_agents", Path(__file__).resolve().parent / "export_agents.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    from app.config import get_settings
    get_settings.cache_clear()
    try:
        rc = await mod.export(["export-me"], force=False)
        check(rc == 0 and (agent_dir("export-me") / AGENT_FILE).is_file(),
              f"export writes the files (home={agents_root()})")
        rc = await mod.export(["export-me"], force=False)
        check(rc == 0, "a second export without --force skips and still succeeds")
        got = load_agent_file("export-me")
        check(got.openai_api_format == "responses" and got.openai_base_url == "http://x"
              and got.config == {"vision": True} and got.tool_names == ["read", "write"]
              and got.system_prompt == "db prompt",
              "the exported file reproduces the row (model, base_url, api_format, tools, config, prompt)")
        rc = await mod.check(["export-me"])
        check(rc == 0, "--check: the file matches the table row")
        (agent_dir("export-me") / AGENT_FILE).write_text(
            "name: Drifted\ntool_names: [read]\n", encoding="utf-8")
        rc = await mod.check(["export-me"])
        check(rc == 1, "--check: a drifted file is reported")
        rc = await mod.check(["not-exported"])
        check(rc == 1, "--check: an id without a directory is reported")
        rc = await mod.export(["not-in-db"], force=False)
        check(rc == 1, "export: an id not in the table is reported")
    finally:
        # Back to the app's mock database for the remaining sections.
        os.environ["DB_TYPE"] = "mock"
        os.environ["SQLITE_PATH"] = str(ROOT / "test.db")
        os.environ["AUGENTIA_HOME"] = home
        get_settings.cache_clear()


async def test_seed_skips_file_backed():
    section("seed leaves file-backed templates alone")
    write_agent("main-agent", "name: My Main\nmodel: gpt-4o\ntool_names: [read]\n")
    from app.db.sqlite import SqliteDatabase
    path = os.environ["SQLITE_PATH"]
    if Path(path).exists():
        Path(path).unlink()
    db = SqliteDatabase(path)
    try:
        rows = {a.id for a in await db.list_agents()}
    finally:
        await db.close()
    check("main-agent" not in rows and "work-assistant" in rows,
          "a file-backed seed id gets no row; the others are seeded")
    # Restore the directory-less state for later runs of this script.
    shutil.rmtree(agent_dir("main-agent"))


def main() -> int:
    asyncio.run(test_takeover_and_fallback())
    asyncio.run(test_file_only_agent_runs_sessions())
    asyncio.run(test_list_marks_every_template())
    asyncio.run(test_broken_file_blocks_single_reads())
    asyncio.run(test_writes_refused())
    asyncio.run(test_yaml_rules())
    asyncio.run(test_export_check())
    asyncio.run(test_seed_skips_file_backed())
    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s):")
        for item in FAILURES:
            print(f"  - {item}")
        return 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
