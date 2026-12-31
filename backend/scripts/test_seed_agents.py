"""Offline checks for the built-in templates under backend/agents/ and the
seed logic that turns them into database rows (app/db/seed_agents.py).

Hermetic: an isolated AUGENTIA_HOME and SQLite database per scenario.

Covers:
  - every directory under backend/agents/ passes app.core.agent_files'
    loader (the same validation a user's file-backed template gets), has
    no id key, and its prompt is a non-empty file
  - the seed rows reproduce the files field for field
  - ops-agent is configured exactly as specified: the five tools, every
    tool_approvals entry false, compression_token_threshold 600000,
    model gpt-5.5, no base_url, api_format chat
  - a fresh SQLite database is seeded with every template
  - an "old" database that already has main-agent (customised) gets
    ops-agent added on the next start, and its main-agent row and prompt
    version are left untouched
  - a template the user took over as {AUGENTIA_HOME}/agents/<id>/ is not
    seeded (the other ids still are)
  - SEED_AGENT_ROWS is found from backend/agents/ whatever the cwd, and
    the rows are read once and then cached
  - a broken template file under backend/agents/ is raised, not skipped

Run from backend/:  python scripts/test_seed_agents.py
"""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path

import _common  # noqa: F401 — sys.path + logging
from _common import fail, ok, section, use_isolated_state

ROOT = use_isolated_state("augentia-seed-agents-")
os.environ["AUGENTIA_AUTH_ENABLED"] = "false"

import app.adapters.tools  # noqa: E402,F401 — registers built-in tools
from app.core.agent_files import (  # noqa: E402
    AGENT_FILE, AgentFileError, agent_dir, load_agent_dir, load_agent_file,
)
from app.db.seed_agents import (  # noqa: E402
    SEED_AGENTS_DIR, SEED_AGENT_ROWS, seed_agent_rows, seed_agent_templates,
)
from app.models.domain import AgentType  # noqa: E402

FAILURES: list[str] = []


def check(condition: bool, label: str, detail: object = "") -> None:
    if condition:
        ok(label)
    else:
        msg = f"{label} ({detail})" if detail != "" else label
        fail(msg)
        FAILURES.append(label)


def await_(coro):
    return asyncio.run(coro)


def fresh_db(name: str) -> Path:
    """A new SQLite database file path under ROOT, with nothing else open."""
    path = ROOT / f"{name}.db"
    if path.exists():
        path.unlink()
    return path


def seed_ids() -> list[str]:
    return sorted(r["id"] for r in SEED_AGENT_ROWS)


# ---------------------------------------------------------------- files

def test_every_directory_validates() -> None:
    section("every backend/agents/<id>/ passes the agent_files loader")
    ids = sorted(p.name for p in SEED_AGENTS_DIR.iterdir()
                 if p.is_dir() and not p.name.startswith("."))
    check(ids, f"backend/agents/ has template directories (found {ids})")
    for agent_id in ids:
        directory = SEED_AGENTS_DIR / agent_id
        try:
            template = load_agent_dir(agent_id, directory)
        except AgentFileError as e:
            check(False, f"{agent_id}: loads through agent_files", e.reason)
            continue
        check(True, f"{agent_id}: loads through agent_files")
        check(template.id == agent_id, f"{agent_id}: id is the directory name", template.id)
        check(template.source == "file" and template.state == "loaded",
              f"{agent_id}: marked source=file state=loaded")
        check(bool(template.system_prompt.strip()), f"{agent_id}: prompt is non-empty")
        check((directory / AGENT_FILE).is_file(), f"{agent_id}: agent.yaml present")
        text = (directory / AGENT_FILE).read_text(encoding="utf-8")
        # The id must never be inside the YAML: the directory is the id.
        has_id_key = any(line.split(":", 1)[0].strip() == "id" for line in text.splitlines())
        check(not has_id_key, f"{agent_id}: agent.yaml has no id key")


def test_rows_match_files() -> None:
    section("seed rows reproduce the files")
    rows = {r["id"]: r for r in SEED_AGENT_ROWS}
    for agent_id in seed_ids():
        template = load_agent_dir(agent_id, SEED_AGENTS_DIR / agent_id)
        row = rows[agent_id]
        same = (row["name"] == template.name
                and row["description"] == template.description
                and row["agent_type"] == template.agent_type.value
                and row["system_prompt"] == template.system_prompt
                and row["tool_names"] == list(template.tool_names)
                and row["config"] == template.config
                and row["openai_model"] == template.openai_model
                and row["openai_base_url"] == template.openai_base_url
                and row["openai_api_format"] == template.openai_api_format)
        check(same, f"{agent_id}: row == file (name, prompt, tools, config, model)")
    templates = {t.id: t for t in seed_agent_templates()}
    check(set(templates) == set(rows), "seed_agent_templates() covers the same ids")
    for agent_id, t in templates.items():
        check(t.agent_type == AgentType.TOOL_USE and t.system_prompt == rows[agent_id]["system_prompt"],
              f"{agent_id}: seed_agent_templates() matches the row")


def test_ops_agent_config() -> None:
    section("ops-agent is configured as specified")
    row = next((r for r in SEED_AGENT_ROWS if r["id"] == "ops-agent"), None)
    if row is None:
        check(False, "ops-agent is a seed template", f"have {seed_ids()}")
        return
    check(True, "ops-agent is a seed template")
    check(row["name"] == "Ops Agent", "name is 'Ops Agent'", row["name"])
    check(row["description"] ==
          "运维模板：仅按清单执行指定的重启与运维脚本，并记录运维日志，不改动业务代码。",
          "description is the specified one", row["description"])
    check(row["agent_type"] == "tool_use", "agent_type is tool_use", row["agent_type"])
    check(row["openai_model"] == "gpt-5.5", "model is gpt-5.5", row["openai_model"])
    check(row["openai_base_url"] is None, "no base_url", row["openai_base_url"])
    check(row["openai_api_format"] == "chat", "api_format is chat", row["openai_api_format"])
    check(row["tool_names"] == ["bash", "read", "edit", "write", "session_send"],
          "exactly the five tools, in order", row["tool_names"])
    config = row["config"]
    check(config.get("compression_token_threshold") == 600000,
          "compression_token_threshold is 600000", config.get("compression_token_threshold"))
    approvals = config.get("tool_approvals")
    check(approvals == {"bash": False, "read": False, "edit": False, "write": False, "session_send": False},
          "tool_approvals: all five tools explicitly false", approvals)
    check(set(approvals or ()) == set(row["tool_names"]),
          "tool_approvals covers exactly the tool list", approvals)
    check("subagent" not in row["tool_names"]
          and not any(n.startswith("task_") or n.startswith("steward__") for n in row["tool_names"]),
          "no subagent / task_* / steward__* tools")
    prompt = row["system_prompt"]
    for needle in ("ops-log.md", "[from-session:", "session_send", "ops-scripts.md"):
        check(needle in prompt, f"prompt mentions {needle!r}")
    check("绝不修改任何业务源码" in prompt and "绝不自行排查或修复" in prompt,
          "prompt forbids editing source and debugging code")
    check("不要用 bash 重定向写文件" in prompt, "prompt: ops-log via write/edit, not bash redirection")


# ---------------------------------------------------------------- sqlite

def test_fresh_database_seeded() -> None:
    section("a fresh SQLite database gets every template")
    from app.db.sqlite import SqliteDatabase
    path = fresh_db("fresh")
    db = SqliteDatabase(str(path))
    try:
        rows = {a.id: a for a in await_(db.list_agents())}
    finally:
        await_(db.close())
    check(set(rows) == set(seed_ids()), f"all seed ids present (got {sorted(rows)})", sorted(rows))
    ops = rows.get("ops-agent")
    check(ops is not None and ops.config.get("compression_token_threshold") == 600000,
          "ops-agent row carries compression_token_threshold 600000")
    check(ops is not None and ops.config.get("tool_approvals") ==
          {"bash": False, "read": False, "edit": False, "write": False, "session_send": False},
          "ops-agent row carries the five false approvals")
    for agent_id, a in rows.items():
        file_t = load_agent_dir(agent_id, SEED_AGENTS_DIR / agent_id)
        check(a.system_prompt == file_t.system_prompt and a.tool_names == list(file_t.tool_names),
              f"{agent_id}: row prompt and tools equal the file")


def test_old_database_gets_new_template() -> None:
    section("an old database gets ops-agent added; main-agent is not overwritten")
    from app.db.sqlite import SqliteDatabase
    path = fresh_db("old")
    # The "old" database: built before ops-agent existed, then customised.
    db = SqliteDatabase(str(path))
    try:
        await_(db.delete_agent("ops-agent"))
        await_(db.update_agent("main-agent", system_prompt="main agent, customised"))
        before = {a.id: a for a in await_(db.list_agents())}
    finally:
        await_(db.close())
    check("ops-agent" not in before and before["main-agent"].system_prompt == "main agent, customised",
          "arranged: no ops-agent, customised main-agent")
    old_prompt_id = before["main-agent"].system_prompt_id
    # The next start of the app against this database.
    db = SqliteDatabase(str(path))
    try:
        after = {a.id: a for a in await_(db.list_agents())}
        history = await_(db.system_prompt_history(old_prompt_id))
    finally:
        await_(db.close())
    check(set(after) == set(seed_ids()), f"ops-agent was added (got {sorted(after)})", sorted(after))
    check(after["main-agent"].system_prompt == "main agent, customised",
          "main-agent's customised prompt is untouched")
    check(after["main-agent"].system_prompt_id == old_prompt_id,
          "main-agent still points at its prompt version")
    check(len(history) >= 2, f"main-agent's prompt history kept both versions (got {len(history)})")
    check(after["work-assistant"].name == before["work-assistant"].name,
          "work-assistant untouched")


def test_file_backed_seed_id_skipped() -> None:
    section("a seed id taken over as a file is not seeded")
    from app.db.sqlite import SqliteDatabase
    # The user keeps ops-agent as {AUGENTIA_HOME}/agents/ops-agent/.
    d = agent_dir("ops-agent")
    d.mkdir(parents=True, exist_ok=True)
    (d / AGENT_FILE).write_text("name: My Ops\nmodel: gpt-4o\ntool_names: [read]\n", encoding="utf-8")
    (d / "prompt.md").write_text("my own ops prompt", encoding="utf-8")
    path = fresh_db("file-backed")
    try:
        db = SqliteDatabase(str(path))
        try:
            rows = {a.id for a in await_(db.list_agents())}
        finally:
            await_(db.close())
    finally:
        shutil.rmtree(d)
    check("ops-agent" not in rows, f"ops-agent got no row (got {sorted(rows)})", sorted(rows))
    check("main-agent" in rows and "work-assistant" in rows, "the other ids were still seeded")
    # And with the directory gone, the template comes back from the seed.
    path = fresh_db("file-backed-2")
    db = SqliteDatabase(str(path))
    try:
        rows = {a.id for a in await_(db.list_agents())}
    finally:
        await_(db.close())
    check("ops-agent" in rows, "after removing the directory a fresh database seeds it again")


# ---------------------------------------------------------------- location / caching

def test_located_regardless_of_cwd() -> None:
    section("backend/agents/ is found from any cwd")
    check(SEED_AGENTS_DIR.is_absolute() and SEED_AGENTS_DIR.is_dir(),
          f"SEED_AGENTS_DIR is an absolute existing directory ({SEED_AGENTS_DIR})")
    check(SEED_AGENTS_DIR == (Path(__file__).resolve().parents[1] / "agents").resolve(),
          "SEED_AGENTS_DIR is backend/agents, resolved from the module file")
    here = seed_ids()
    for cwd in (Path(ROOT), Path(ROOT).parent, Path(os.environ["AUGENTIA_HOME"])):
        cwd.mkdir(parents=True, exist_ok=True)
        code = (
            "import sys; sys.path.insert(0, %r); "
            "from app.db.seed_agents import SEED_AGENT_ROWS; "
            "print(sorted(r['id'] for r in SEED_AGENT_ROWS))"
            % str(Path(__file__).resolve().parents[1])
        )
        out = subprocess.run([sys.executable, "-c", code], cwd=str(cwd), capture_output=True, text=True)
        check(out.returncode == 0 and out.stdout.strip() == repr(here),
              f"import from cwd={cwd.name} finds the same ids", out.stderr.strip()[-300:])


def test_rows_cached() -> None:
    section("SEED_AGENT_ROWS is read once")
    check(seed_agent_rows() is seed_agent_rows(), "seed_agent_rows() returns the cached list")


def test_broken_template_is_raised() -> None:
    section("a broken template file is raised, not skipped")
    # A scratch copy of backend/agents/ with one bad file, loaded through the
    # same loader the seed uses, so the repository's own files stay intact.
    scratch = ROOT / "scratch-agents"
    if scratch.exists():
        shutil.rmtree(scratch)
    shutil.copytree(SEED_AGENTS_DIR, scratch)
    (scratch / "main-agent" / AGENT_FILE).write_text("name: Broken\nid: main-agent\n", encoding="utf-8")
    try:
        load_agent_dir("main-agent", scratch / "main-agent")
        check(False, "an id key in agent.yaml raises AgentFileError")
    except AgentFileError as e:
        check("id" in e.reason, "an id key in agent.yaml raises AgentFileError", e.reason)
    (scratch / "main-agent" / AGENT_FILE).write_text("name: Broken\ntool_names: [no_such_tool]\n", encoding="utf-8")
    try:
        load_agent_dir("main-agent", scratch / "main-agent")
        check(False, "an unknown tool name raises AgentFileError")
    except AgentFileError as e:
        check("Unknown tools" in e.reason, "an unknown tool name raises AgentFileError", e.reason)
    finally:
        shutil.rmtree(scratch)


def main() -> int:
    test_every_directory_validates()
    test_rows_match_files()
    test_ops_agent_config()
    test_fresh_database_seeded()
    test_old_database_gets_new_template()
    test_file_backed_seed_id_skipped()
    test_located_regardless_of_cwd()
    test_rows_cached()
    test_broken_template_is_raised()
    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s)")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
