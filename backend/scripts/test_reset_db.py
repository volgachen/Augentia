"""Offline checks for scripts/reset_db.py.

Hermetic: _common.use_isolated_state() points DB_TYPE/SQLITE_PATH and
AUGENTIA_HOME at a throwaway temp dir before anything is imported, so the
real database and ~/.augentia are never touched. The script is loaded as a
module and driven through run_reset() and main().

Covers:
  - declining the prompt (no --yes) deletes nothing
  - default mode with --yes: sessions/messages/tasks and the sessions/ and
    attachments/ directories are emptied; the agents table (including a
    user-modified row and its prompt version chain), plugins/,
    plugin_settings.json and plugin_data/ are kept
  - --yes --reseed: agents are rewritten from the current seed templates
    (main-agent, work-assistant, ops-agent, agent-browser-chrome-001, each
    with compression_token_threshold 600000); plugins/ is still kept
  - every table the sqlite and mysql schemas define is in the reset list,
    and the MySQL statements are built in a child-before-parent order

Run from backend/:  python scripts/test_reset_db.py
"""
from __future__ import annotations

import asyncio
import importlib.util
import io
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path

import _common  # noqa: F401 — sys.path + .env
from _common import fail, ok, section

ROOT = _common.use_isolated_state("augentia-reset-test-")

from app.db.sqlite import SqliteDatabase  # noqa: E402

FAILURES: list[str] = []
BACKEND = Path(__file__).resolve().parents[1]
# What a fresh database holds: the templates under backend/agents/ plus the
# browser template (seeded by reset_db itself, not by the database object).
SEED_IDS = {"main-agent", "work-assistant", "ops-agent", "agent-browser-chrome-001"}


def check(condition: bool, label: str) -> None:
    if condition:
        ok(label)
    else:
        fail(label)
        FAILURES.append(label)


def load_reset_db():
    spec = importlib.util.spec_from_file_location("reset_db", BACKEND / "scripts" / "reset_db.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


R = load_reset_db()


def home() -> Path:
    return Path(os.environ["AUGENTIA_HOME"])


def populate() -> dict:
    """A database and home dir with something in every place reset touches."""
    db = SqliteDatabase(os.environ["SQLITE_PATH"])  # seeds the backend/agents/ templates
    from app.db.seed_browser import browser_agent_template
    await_(db.create_agent(browser_agent_template()))
    # A user-modified template with a second prompt version: the whole chain
    # must survive the default reset.
    await_(db.update_agent("main-agent", system_prompt="main agent, customised"))
    session = await_(db.create_session(agent_id="main-agent"))
    await_(db.add_message(session.id, "user", "hello"))
    await_(db.update_session_system_prompt_snapshot(session.id, "session prompt"))
    await_(db.create_task("default", subject="a task", description=""))
    await_(db.close())

    h = home()
    (h / "sessions" / session.id).mkdir(parents=True)
    (h / "sessions" / session.id / "config.json").write_text("{}", encoding="utf-8")
    (h / "attachments").mkdir()
    (h / "attachments" / "a.bin").write_bytes(b"att")
    (h / "plugins" / "steward").mkdir(parents=True)
    (h / "plugins" / "steward" / "plugin.json").write_text("{}", encoding="utf-8")
    (h / "plugin_settings.json").write_text('{"steward": {"enabled": true}}', encoding="utf-8")
    (h / "plugin_data" / "steward").mkdir(parents=True)
    (h / "plugin_data" / "steward" / "state.json").write_text("{}", encoding="utf-8")
    return {"session_id": session.id}


def await_(coro):
    return asyncio.run(coro)


def counts() -> dict:
    db = SqliteDatabase(os.environ["SQLITE_PATH"])
    try:
        out = {
            "sessions": len(await_(db.list_sessions())),
            "messages": db._row("SELECT COUNT(*) c FROM messages")["c"],
            "tasks": db._row("SELECT COUNT(*) c FROM tasks")["c"],
            "agents": [a.id for a in await_(db.list_agents())],
            "prompts": db._row("SELECT COUNT(*) c FROM system_prompts")["c"],
        }
        return out
    finally:
        await_(db.close())


def fresh_state(tag: str) -> dict:
    """A new isolated state for one test so they don't share a database."""
    root = _common.use_isolated_state(f"augentia-reset-{tag}-")
    from app.config import get_settings
    get_settings.cache_clear()
    return populate()


def test_decline() -> None:
    section("declining the prompt deletes nothing")
    info = fresh_state("decline")
    before = counts()
    out = io.StringIO()
    # main() reads the answer from stdin: anything but yes / the target aborts.
    import builtins
    real_input = builtins.input
    builtins.input = lambda _prompt="": "no"
    try:
        with redirect_stdout(out):
            code = R.main([])
    finally:
        builtins.input = real_input
    after = counts()
    check(code == 1, f"main() exits 1 when declined (got {code})")
    check("Aborted: nothing was deleted." in out.getvalue(), "says nothing was deleted")
    check(before == after, "database is exactly as before")
    check((home() / "sessions" / info["session_id"] / "config.json").exists(),
          "sessions/ still has the config")
    check((home() / "attachments" / "a.bin").exists(), "attachments/ still has the file")


def test_default_yes() -> None:
    section("--yes default mode: runtime data gone, agents and plugins kept")
    info = fresh_state("default")
    out = io.StringIO()
    with redirect_stdout(out):
        code = R.main(["--yes"])
    after = counts()
    check(code == 0, f"exit 0 (got {code})")
    check(after["sessions"] == 0 and after["messages"] == 0 and after["tasks"] == 0,
          f"sessions/messages/tasks emptied (got {after})")
    check(set(after["agents"]) == SEED_IDS,
          f"all {len(SEED_IDS)} agents kept (got {after['agents']})")
    db = SqliteDatabase(os.environ["SQLITE_PATH"])
    try:
        agent = await_(db.get_agent("main-agent"))
        check(agent.system_prompt == "main agent, customised", "the user-modified prompt is kept")
        version = await_(db.get_system_prompt(agent.system_prompt_id))
        check(version.previous_id is not None, "and its earlier version is still reachable")
    finally:
        await_(db.close())
    # Each agent keeps its chain (one version, two for the customised
    # main-agent); only the session's own version is removed.
    expected_prompts = len(SEED_IDS) + 1
    check(after["prompts"] == expected_prompts,
          f"only the session's prompt version removed ({expected_prompts} left, got {after['prompts']})")
    h = home()
    check(not (h / "sessions" / info["session_id"]).exists() and not any((h / "sessions").iterdir()) if (h / "sessions").exists() else True,
          "sessions/ emptied")
    check(not (h / "attachments" / "a.bin").exists(), "attachments/ emptied")
    check((h / "plugins" / "steward" / "plugin.json").exists(), "plugins/ kept")
    check((h / "plugin_settings.json").exists(), "plugin_settings.json kept")
    check((h / "plugin_data" / "steward" / "state.json").exists(), "plugin_data/ kept")
    check("reseeded agents" not in out.getvalue(), "no reseed in default mode")


def test_reseed() -> None:
    section("--yes --reseed: agents rewritten from the seed templates")
    fresh_state("reseed")
    out = io.StringIO()
    with redirect_stdout(out):
        code = R.main(["--yes", "--reseed"])
    after = counts()
    check(code == 0, f"exit 0 (got {code})")
    check(set(after["agents"]) == SEED_IDS,
          f"exactly the {len(SEED_IDS)} seed templates (got {after['agents']})")
    db = SqliteDatabase(os.environ["SQLITE_PATH"])
    try:
        agents = {a.id: a for a in await_(db.list_agents())}
        for aid in sorted(SEED_IDS):
            check(agents[aid].config.get("compression_token_threshold") == 600000,
                  f"{aid} has compression_token_threshold 600000")
        check(agents["main-agent"].system_prompt != "main agent, customised",
              "the user-modified prompt was replaced by the seed")
        check(all((await_(db.get_system_prompt(a.system_prompt_id))).previous_id is None for a in agents.values()),
              "each agent starts a fresh version chain")
    finally:
        await_(db.close())
    check(after["prompts"] == len(SEED_IDS),
          f"prompt versions rebuilt, one per agent ({len(SEED_IDS)}, got {after['prompts']})")
    check((home() / "plugins" / "steward" / "plugin.json").exists(), "plugins/ kept through reseed")
    reported = [ln for ln in out.getvalue().splitlines() if "reseeded agents:" in ln]
    check(len(reported) == 1 and all(a in reported[0] for a in SEED_IDS),
          f"the reseeded ids are reported (got {reported})")


def test_mysql_coverage_and_order() -> None:
    section("every schema table is covered; MySQL statements are child-first")
    schema = R.schema_tables_from_ddl()
    check(schema == set(R.ALL_SCHEMA_TABLES),
          f"reset list == tables in the sqlite/mysql DDL (missing: {sorted(schema - set(R.ALL_SCHEMA_TABLES))}, extra: {sorted(set(R.ALL_SCHEMA_TABLES) - schema)})")
    check(R.table_coverage(schema) == [], "table_coverage() reports nothing left behind")
    check(R.table_coverage(schema | {"a_new_table"}) == ["a_new_table"],
          "a table added to the schema would be reported")
    order = R.runtime_tables_in_order()
    check(order.index("messages") < order.index("sessions"), "messages before sessions (FK)")
    check(order.index("plugin_service_logs") < order.index("plugin_service_runs"),
          "plugin_service_logs before plugin_service_runs")
    # The MySQL backend quotes with backticks and builds the same statements.
    backend = R.MySqlBackend(type("S", (), {"mysql_host": "h", "mysql_port": 1, "mysql_user": "u",
                                            "mysql_password": "", "mysql_database": "d"})())
    check(backend.description == "mysql h:1/d", f"MySQL target is described (got {backend.description!r})")
    sql = R._orphan_sql("`", "DELETE")
    check("`agents`" in sql and "`system_prompts`" in sql and "WITH RECURSIVE" in sql,
          "the MySQL orphan-version statement is well-formed")


def main() -> int:
    test_decline()
    test_default_yes()
    test_reseed()
    test_mysql_coverage_and_order()
    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s):")
        for item in FAILURES:
            print(f"  - {item}")
        return 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
