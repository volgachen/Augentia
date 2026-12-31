"""Empty the runtime tables of an Augentia database, keeping the agent templates.

Reads the same settings as the backend (backend/.env via get_settings()) and
works for DB_TYPE=sqlite and DB_TYPE=mysql.

Default mode keeps the `agents` table and clears everything the running
app produced: sessions, messages, tasks, plugin service runs/logs, prompt
versions, task counters. It also empties these directories under
AUGENTIA_HOME: sessions/ and attachments/. Plugins are not touched: plugins/,
plugin_settings.json and plugin_data/ stay as they are.

--reseed also empties `agents` and writes the seed templates back
(seed_agent_templates() + browser_agent_template()), so a reset also brings
the templates to the current defaults (the file-backed seeds under
backend/agents/, plus the browser template).

Nothing is deleted before the plan has been printed and confirmed with
"yes" (or the database's name); --yes / -y skips the prompt.

  python scripts/reset_db.py            # show the plan, ask, then reset
  python scripts/reset_db.py --yes      # no prompt
  python scripts/reset_db.py --reseed   # also reset the agent templates

Tables are emptied children first: messages reference sessions, so messages
go before sessions (the schema cascades deletes too, but the order keeps
that from being load-bearing).
"""
from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv  # noqa: E402

_BACKEND = Path(__file__).resolve().parents[1]
load_dotenv(_BACKEND / ".env")

from app.config import get_settings  # noqa: E402

# Children before parents. Every table the schema defines is listed here:
# a new table that is not in this list is reported by table_coverage()
# rather than silently left behind.
RUNTIME_TABLES: tuple[tuple[str, ...], ...] = (
    ("messages",),                       # references sessions
    ("tasks", "task_counters"),          # key by task_list_id, no FK
    ("plugin_service_logs",),            # references plugin_service_runs
    ("plugin_service_runs",),
    ("sessions",),
    ("system_prompts",),                 # referenced by agents/ sessions by id only
)
AGENT_TABLE = "agents"
ALL_SCHEMA_TABLES: frozenset[str] = frozenset(
    {"messages", "tasks", "task_counters", "plugin_service_logs", "plugin_service_runs",
     "sessions", "system_prompts", AGENT_TABLE}
)
HOME_DIRS_TO_CLEAR: tuple[str, ...] = ("sessions", "attachments")


class Backend:
    """The few operations reset needs, behind one face for sqlite and mysql."""

    kind: str
    description: str

    async def count(self, table: str) -> int: ...
    async def delete_from(self, table: str) -> None: ...
    async def list_agents(self) -> list: ...
    async def delete_agent(self, agent_id: str) -> None: ...
    async def reseed(self) -> list[str]: ...
    async def delete_orphan_prompt_versions(self) -> int: ...
    async def orphan_prompt_version_count(self) -> int: ...
    async def vacuum(self) -> None: ...
    async def close(self) -> None: ...


def _orphan_sql(quote: str, action: str) -> str:
    """Count or delete the prompt versions no agent's version chain reaches.

    An agent points at its current version, and each version points back
    through previous_id, so the versions to keep are the chains the agents
    root. Everything else belonged to a session, which is being emptied.
    action is "SELECT COUNT(*)" or "DELETE".
    """
    kept = (
        f"WITH RECURSIVE kept(id) AS ("
        f" SELECT {quote}system_prompt_id{quote} FROM {quote}agents{quote}"
        f"  WHERE {quote}system_prompt_id{quote} IS NOT NULL"
        f" UNION SELECT sp.{quote}previous_id{quote} FROM {quote}system_prompts{quote} sp"
        f"  JOIN kept k ON sp.{quote}id{quote} = k.id"
        f"  WHERE sp.{quote}previous_id{quote} IS NOT NULL) "
    )
    if action == "DELETE":
        return kept + f"DELETE FROM {quote}system_prompts{quote} WHERE {quote}id{quote} NOT IN (SELECT id FROM kept)"
    return kept + f"SELECT COUNT(*) FROM {quote}system_prompts{quote} WHERE {quote}id{quote} NOT IN (SELECT id FROM kept)"


class SqliteBackend(Backend):
    kind = "sqlite"

    def __init__(self, path: str):
        import sqlite3
        self.path = Path(path)
        self.description = f"sqlite {self.path.resolve()}"
        if not self.path.is_file():
            raise FileNotFoundError(f"SQLite database not found: {self.path}")
        # isolation_level=None: autocommit, so each DELETE commits at once.
        self._conn = sqlite3.connect(str(self.path), isolation_level=None)

    async def count(self, table: str) -> int:
        cur = self._conn.execute(f"SELECT COUNT(*) FROM {table}")
        return int(cur.fetchone()[0])

    async def delete_from(self, table: str) -> None:
        self._conn.execute(f"DELETE FROM {table}")

    async def list_agents(self) -> list:
        from app.models.domain import AgentTemplate
        cur = self._conn.execute("SELECT id, name FROM agents")
        return [AgentTemplate(id=r[0], name=r[1], description="", agent_type="tool_use",
                              system_prompt="", tool_names=[], config={}) for r in cur.fetchall()]

    async def create_agent(self, template) -> None:
        from app.db.sqlite import SqliteDatabase
        # Reuse the real insert: the row must look exactly like what the app
        # writes (prompt version row included), not like a hand-rolled one.
        # Note SqliteDatabase() seeds the templates under backend/agents/ on
        # construction when the table is empty; reseed() relies on that and
        # calls this only for the browser template.
        db = SqliteDatabase(self.path)
        try:
            await db.create_agent(template)
        finally:
            await db.close()

    async def reseed(self) -> list[str]:
        """Write the seed templates into an empty agents table.

        Constructing the database object seeds every template under
        backend/agents/ (that is what the app does on first start); the
        browser template is not in that list, so it is added here.
        """
        from app.db.sqlite import SqliteDatabase
        from app.db.seed_browser import browser_agent_template
        db = SqliteDatabase(self.path)
        try:
            await db.create_agent(browser_agent_template())
            return [a.id for a in await db.list_agents()]
        finally:
            await db.close()

    async def delete_agent(self, agent_id: str) -> None:
        self._conn.execute("DELETE FROM agents WHERE id = ?", (agent_id,))

    async def orphan_prompt_version_count(self) -> int:
        return int(self._conn.execute(_orphan_sql('"', "COUNT")).fetchone()[0])

    async def delete_orphan_prompt_versions(self) -> int:
        n = await self.orphan_prompt_version_count()
        self._conn.execute(_orphan_sql('"', "DELETE"))
        return n

    async def vacuum(self) -> None:
        self._conn.execute("VACUUM")

    async def close(self) -> None:
        self._conn.close()


class MySqlBackend(Backend):
    kind = "mysql"

    def __init__(self, settings):
        self.settings = settings
        self.description = (f"mysql {settings.mysql_host}:{settings.mysql_port}"
                            f"/{settings.mysql_database}")

    def _connect(self):
        import aiomysql
        return aiomysql.connect(
            host=self.settings.mysql_host, port=self.settings.mysql_port,
            user=self.settings.mysql_user, password=self.settings.mysql_password,
            db=self.settings.mysql_database, autocommit=True,
        )

    async def _run(self, sql: str, args: tuple = ()) -> None:
        conn = await self._connect()
        try:
            async with conn.cursor() as cur:
                await cur.execute(sql, args)
        finally:
            conn.close()

    async def _fetch(self, sql: str, args: tuple = ()) -> list:
        conn = await self._connect()
        try:
            async with conn.cursor() as cur:
                await cur.execute(sql, args)
                return list(await cur.fetchall())
        finally:
            conn.close()

    async def count(self, table: str) -> int:
        rows = await self._fetch(f"SELECT COUNT(*) FROM `{table}`")
        return int(rows[0][0])

    async def delete_from(self, table: str) -> None:
        await self._run(f"DELETE FROM `{table}`")

    async def list_agents(self) -> list:
        return await self._fetch("SELECT id, name FROM agents")

    async def reseed(self) -> list[str]:
        from app.db.mysql import MySqlDatabase
        from app.db.seed_browser import browser_agent_template
        db = MySqlDatabase(self.settings)
        await db.connect()  # seeds the backend/agents/ templates when empty
        try:
            await db.create_agent(browser_agent_template())
            return [a.id for a in await db.list_agents()]
        finally:
            await db.close()

    async def delete_agent(self, agent_id: str) -> None:
        await self._run("DELETE FROM agents WHERE id = %s", (agent_id,))

    async def orphan_prompt_version_count(self) -> int:
        return int((await self._fetch(_orphan_sql("`", "COUNT")))[0][0])

    async def delete_orphan_prompt_versions(self) -> int:
        n = await self.orphan_prompt_version_count()
        await self._run(_orphan_sql("`", "DELETE"))
        return n

    async def vacuum(self) -> None:
        # InnoDB reuses the space; no VACUUM in MySQL.
        return

    async def close(self) -> None:
        return


def make_backend() -> Backend:
    settings = get_settings()
    db_type = os.getenv("DB_TYPE", settings.db_type).lower()
    if db_type == "sqlite":
        return SqliteBackend(settings.sqlite_path)
    if db_type == "mysql":
        return MySqlBackend(settings)
    raise SystemExit(f"Unsupported DB_TYPE for reset: {db_type!r} (only sqlite and mysql)")


def schema_tables_from_ddl() -> set[str]:
    """Table names the sqlite and mysql schemas define, read from their DDL.

    Both backends keep their CREATE TABLE statements in one string each; the
    names are scraped from there so a table added later shows up in
    table_coverage() instead of being missed.
    """
    import re
    from app.db import sqlite as sqlite_mod, mysql as mysql_mod
    names: set[str] = set()
    for path in (Path(sqlite_mod.__file__), Path(mysql_mod.__file__)):
        for m in re.finditer(r"CREATE TABLE IF NOT EXISTS\s+`?([a-z_]+)`?", path.read_text(encoding="utf-8")):
            names.add(m.group(1))
    return names


def table_coverage(schema_tables: set[str] | None = None) -> list[str]:
    """Tables the schema defines but reset would leave behind.

    With no argument the schema is read from the sqlite/mysql DDL files; a
    test can pass its own set (for example MySQL's) to check the list.
    """
    if schema_tables is None:
        schema_tables = schema_tables_from_ddl()
    covered = set(ALL_SCHEMA_TABLES)
    return sorted(schema_tables - covered)


def runtime_tables_in_order() -> list[str]:
    return [t for group in RUNTIME_TABLES for t in group]


async def plan(backend: Backend, reseed: bool) -> dict:
    """What would be deleted: per-table counts and a summary of the directories."""
    counts: dict[str, object] = {}
    for table in runtime_tables_in_order() + ([AGENT_TABLE] if reseed else []):
        if table == "system_prompts" and not reseed:
            # Default mode keeps the agents' own version chains; only the
            # sessions' versions go. Count those, not the whole table.
            counts[table] = f"{await backend.orphan_prompt_version_count()} (sessions'; agents' kept)"
            continue
        try:
            counts[table] = await backend.count(table)
        except Exception as e:  # a missing table is reported, not fatal
            counts[table] = f"error: {e}"
    home = Path(get_settings().augentia_home).expanduser()
    dirs: dict[str, str] = {}
    for name in HOME_DIRS_TO_CLEAR:
        p = home / name
        if p.is_dir():
            n = sum(1 for _ in p.rglob("*"))
            dirs[name] = f"{n} entries"
        else:
            dirs[name] = "(absent)"
    return {"backend": backend.description, "counts": counts, "dirs": dirs,
            "home": str(home), "reseed": reseed}


def render_plan(p: dict) -> str:
    lines = [f"Target: {p['backend']}", "", "Tables to empty:"]
    for table, n in p["counts"].items():
        lines.append(f"  {table:22s} {n}")
    lines += ["", f"Directories to empty under {p['home']}:"]
    for name, summary in p["dirs"].items():
        lines.append(f"  {name + '/':22s} {summary}")
    lines += ["", "Kept: agents" + ("" if p["reseed"] else " (use --reseed to reset the templates too)")
              + "; plugins/, plugin_settings.json, plugin_data/"]
    return "\n".join(lines)


async def run_reset(backend: Backend, reseed: bool = False) -> dict:
    """Do the reset. No prompt here: callers confirm first (see main())."""
    done: dict[str, int] = {}
    # Everything that hangs off sessions goes first; system_prompts is left
    # for after the agents (with --reseed) because agents point at a prompt
    # version by id, and the versions a kept agent needs must survive.
    for table in runtime_tables_in_order():
        if table == "system_prompts":
            continue
        done[table] = await backend.count(table)
        await backend.delete_from(table)
    if reseed:
        old = await backend.list_agents()
        done[AGENT_TABLE] = len(old)
        for agent in old:
            await backend.delete_agent(agent.id)
    # Prompt versions nothing points at any more. Without --reseed the kept
    # agents keep theirs (the whole version chain); only versions that
    # belonged to sessions are removed. With --reseed everything goes, since
    # the agents are rewritten with fresh versions.
    if reseed:
        done["system_prompts"] = await backend.count("system_prompts")
        await backend.delete_from("system_prompts")
        seeded = await backend.reseed()
    else:
        done["system_prompts"] = await backend.delete_orphan_prompt_versions()
        seeded = None
    home = Path(get_settings().augentia_home).expanduser()
    dirs: dict[str, int] = {}
    for name in HOME_DIRS_TO_CLEAR:
        p = home / name
        if p.is_dir():
            n = sum(1 for _ in p.rglob("*"))
            shutil.rmtree(p)
            dirs[name] = n
    await backend.vacuum()
    return {"tables": done, "dirs": dirs, "seeded": seeded}


def _confirm(expected: str) -> bool:
    try:
        answer = input("Type 'yes' or the target name to proceed: ").strip()
    except EOFError:
        return False
    return answer.lower() == "yes" or answer == expected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--reseed", action="store_true",
                        help="also empty the agents table and write the seed templates back")
    parser.add_argument("--yes", "-y", action="store_true", help="skip the confirmation prompt")
    args = parser.parse_args(argv)

    try:
        backend = make_backend()
    except FileNotFoundError as e:
        print(f"{e}\nNothing to reset.")
        return 0

    p = asyncio.run(plan(backend, args.reseed))
    print(render_plan(p))
    if not args.yes:
        target = p["backend"].split(" ", 1)[1] if " " in p["backend"] else p["backend"]
        if not _confirm(target):
            print("Aborted: nothing was deleted.")
            return 1
    try:
        result = asyncio.run(run_reset(backend, args.reseed))
    finally:
        asyncio.run(backend.close())
    print("\nDone.")
    for table, n in result["tables"].items():
        print(f"  emptied {table}: {n} rows")
    for name, n in result["dirs"].items():
        print(f"  emptied {name}/: {n} entries")
    if result.get("seeded"):
        print(f"  reseeded agents: {', '.join(result['seeded'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
