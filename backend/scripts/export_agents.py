"""Export agent templates from the database as files under AUGENTIA_HOME.

Writes {AUGENTIA_HOME}/agents/<id>/agent.yaml and prompt.md for each
template in the agents table (or the ones --id names). A template that is
already file-backed is left alone: its file is the source of truth.

After this, the exported template is read from its file on every request
(app.core.agent_files); edit the file, or remove the directory to hand
the template back to the table row (which is kept as it was).

  python backend/scripts/export_agents.py                 # every table-backed template
  python backend/scripts/export_agents.py --id main-agent  # just one
  python backend/scripts/export_agents.py --force          # overwrite existing agent.yaml
  python backend/scripts/export_agents.py --check          # re-read every exported file
                                                          # and compare with the table

--check exits 1 if any exported file does not load or differs from the
row it came from (name, model, tools, config, prompt); it writes nothing
new (a missing file is reported, not created).
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_BACKEND))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(_BACKEND / ".env")

from app.config import get_settings  # noqa: E402
from app.core.agent_files import (  # noqa: E402
    AgentFileError, agent_dir, export_template, is_file_backed, load_agent_file,
)


def open_db():
    """The database the backend uses, per DB_TYPE. Returns (db, close)."""
    db_type = os.getenv("DB_TYPE", get_settings().db_type).lower()
    if db_type == "sqlite":
        from app.db.sqlite import SqliteDatabase
        db = SqliteDatabase(get_settings().sqlite_path)
        return db, db.close
    if db_type == "mysql":
        from app.db.mysql import MySqlDatabase
        db = MySqlDatabase(get_settings())
        return db, db.close
    raise SystemExit(f"Unsupported DB_TYPE: {db_type!r} (only sqlite and mysql)")


async def export(ids: list[str] | None, force: bool) -> int:
    db, close = open_db()
    if hasattr(db, "connect"):
        await db.connect()
    try:
        rows = await db.list_agents()
    finally:
        await close()
    wanted = [a for a in rows if not ids or a.id in ids]
    missing = [i for i in (ids or []) if i not in {a.id for a in rows}]
    for i in missing:
        print(f"not in the database: {i}")
    written = 0
    for agent in wanted:
        if is_file_backed(agent.id):
            print(f"skip {agent.id}: already file-backed ({agent_dir(agent.id)})")
            continue
        yaml_path, prompt_path, wrote = export_template(agent, force=force)
        if wrote:
            written += 1
            print(f"exported {agent.id} -> {yaml_path}")
        else:
            print(f"skip {agent.id}: {yaml_path} exists (use --force to overwrite)")
    print(f"{written} template(s) exported")
    return 0 if not missing else 1


async def check(ids: list[str] | None) -> int:
    db, close = open_db()
    if hasattr(db, "connect"):
        await db.connect()
    try:
        rows = {a.id: a for a in await db.list_agents()}
    finally:
        await close()
    problems = 0
    targets = ids or sorted(agent_dir(a).name for a in rows if is_file_backed(a.id))
    for agent_id in targets:
        row = rows.get(agent_id)
        if not is_file_backed(agent_id):
            print(f"[missing] {agent_id}: no {agent_dir(agent_id)} directory")
            problems += 1
            continue
        try:
            loaded = load_agent_file(agent_id)
        except AgentFileError as e:
            print(f"[broken]  {agent_id}: {e}")
            problems += 1
            continue
        if row is None:
            print(f"[file]    {agent_id}: file only (not in the table), loads fine")
            continue
        diffs = []
        for field in ("name", "description", "openai_model", "tool_names", "system_prompt"):
            if getattr(loaded, field) != getattr(row, field):
                diffs.append(field)
        if loaded.config != row.config:
            diffs.append("config")
        if diffs:
            print(f"[differs] {agent_id}: {diffs} differ from the table row")
            problems += 1
        else:
            print(f"[ok]      {agent_id}: file matches the table row")
    print(f"{problems} problem(s)")
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--id", action="append", default=None,
                        help="export only this template id (repeatable)")
    parser.add_argument("--force", action="store_true", help="overwrite an existing agent.yaml")
    parser.add_argument("--check", action="store_true",
                        help="re-read exported files and compare with the table; write nothing")
    args = parser.parse_args(argv)
    if args.check:
        return asyncio.run(check(args.id))
    return asyncio.run(export(args.id, args.force))


if __name__ == "__main__":
    sys.exit(main())
