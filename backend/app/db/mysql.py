import json
import logging
import uuid
import warnings
from datetime import datetime, timezone
from typing import Any

import aiomysql
from aiomysql import DictCursor, Pool

from app.config import Settings
from app.db.interface import IAgentDatabase, _UNSET
from app.db.seed_agents import seed_agent_rows
from app.models.domain import (
    AgentTemplate,
    AgentType,
    Message,
    MessageRole,
    PluginServiceLog,
    PluginServiceRun,
    Session,
    SessionStatus,
    SystemPrompt,
    Task,
    TaskStatus,
)
from app.plugins.events import PluginEvent, get_plugin_event_bus

logger = logging.getLogger("augentia.db.mysql")

_SCHEMA_SQL = [
    """\
CREATE TABLE IF NOT EXISTS system_prompts (
    id          VARCHAR(36)  PRIMARY KEY,
    content     LONGTEXT     NOT NULL,
    previous_id VARCHAR(36)  DEFAULT NULL,
    created_at  DATETIME(3)  NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """\
CREATE TABLE IF NOT EXISTS agents (
    id             VARCHAR(36)   PRIMARY KEY,
    name           VARCHAR(200)  NOT NULL,
    description    TEXT          NOT NULL,
    agent_type     VARCHAR(50)   NOT NULL,
    system_prompt_id VARCHAR(36) DEFAULT NULL,
    tool_names     JSON          NOT NULL,
    config         JSON          DEFAULT NULL,
    openai_model   VARCHAR(100)  NOT NULL DEFAULT 'gpt-4o',
    openai_base_url VARCHAR(500) DEFAULT NULL,
    openai_api_format VARCHAR(16) NOT NULL DEFAULT 'chat',
    created_at     DATETIME(3)   NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """\
CREATE TABLE IF NOT EXISTS sessions (
    id                VARCHAR(36)   PRIMARY KEY,
    agent_id          VARCHAR(36)   NOT NULL,
    title             VARCHAR(300)  DEFAULT NULL,
    working_dir       VARCHAR(1000) DEFAULT NULL,
    parent_session_id VARCHAR(36)   DEFAULT NULL,
    branched_from_session_id VARCHAR(36) DEFAULT NULL,
    branched_from_message_id VARCHAR(36) DEFAULT NULL,
    branched_cutoff_at DATETIME(3)  DEFAULT NULL,
    join_into_session_id VARCHAR(36) DEFAULT NULL,
    joined_message_id VARCHAR(36)   DEFAULT NULL,
    join_outcome      VARCHAR(16)   DEFAULT NULL,
    dispatch_mode     TINYINT(1)    NOT NULL DEFAULT 0,
    additional_prompt LONGTEXT      DEFAULT NULL,
    additional_prompt_path VARCHAR(1000) DEFAULT NULL,
    system_prompt_id  VARCHAR(36)   DEFAULT NULL,
    model             VARCHAR(200)  DEFAULT NULL,
    model_params      JSON          DEFAULT NULL,
    api_format        VARCHAR(16)   DEFAULT NULL,
    status            VARCHAR(30)   NOT NULL DEFAULT 'INITIALIZING',
    created_at        DATETIME(3)   NOT NULL,
    updated_at        DATETIME(3)   NOT NULL,
    last_message_at   DATETIME(3)   DEFAULT NULL,
    deleted_at        DATETIME(3)   DEFAULT NULL,
    INDEX idx_sessions_agent (agent_id),
    INDEX idx_sessions_parent (parent_session_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """\
CREATE TABLE IF NOT EXISTS messages (
    id               VARCHAR(36)  PRIMARY KEY,
    session_id       VARCHAR(36)  NOT NULL,
    role             VARCHAR(20)  NOT NULL,
    content          LONGTEXT     NOT NULL,
    from_session_id  VARCHAR(100) DEFAULT NULL,
    metadata         JSON         DEFAULT NULL,
    created_at       DATETIME(3)  NOT NULL,
    deleted_at       DATETIME(3)  DEFAULT NULL,
    INDEX idx_messages_session (session_id),
    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """\
CREATE TABLE IF NOT EXISTS plugin_service_runs (
    id             VARCHAR(36)   PRIMARY KEY,
    plugin_id      VARCHAR(40)   NOT NULL,
    service        VARCHAR(40)   NOT NULL,
    session_id     VARCHAR(36)   DEFAULT NULL,
    status         VARCHAR(20)   NOT NULL,
    restart_count  INT           NOT NULL DEFAULT 0,
    started_at     DATETIME(3)   NOT NULL,
    running_at     DATETIME(3)   DEFAULT NULL,
    exited_at      DATETIME(3)   DEFAULT NULL,
    exit_code      INT           DEFAULT NULL,
    error          TEXT          DEFAULT NULL,
    INDEX idx_service_runs_plugin_started (plugin_id, started_at),
    INDEX idx_service_runs_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """\
CREATE TABLE IF NOT EXISTS plugin_service_logs (
    id          BIGINT        AUTO_INCREMENT PRIMARY KEY,
    plugin_id   VARCHAR(40)   NOT NULL,
    run_id      VARCHAR(36)   DEFAULT NULL,
    session_id  VARCHAR(36)   DEFAULT NULL,
    ts          DATETIME(3)   NOT NULL,
    level       VARCHAR(10)   NOT NULL,
    line        TEXT          NOT NULL,
    INDEX idx_service_logs_plugin (plugin_id, id),
    INDEX idx_service_logs_run (run_id, id),
    INDEX idx_service_logs_session (session_id, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """\
CREATE TABLE IF NOT EXISTS tasks (
    task_list_id  VARCHAR(64)  NOT NULL,
    id            VARCHAR(20)  NOT NULL,
    subject       TEXT         NOT NULL,
    description   LONGTEXT     NOT NULL,
    active_form   VARCHAR(500) DEFAULT NULL,
    owner         VARCHAR(200) DEFAULT NULL,
    status        VARCHAR(20)  NOT NULL DEFAULT 'pending',
    blocks        JSON         NOT NULL,
    blocked_by    JSON         NOT NULL,
    metadata      JSON         DEFAULT NULL,
    created_at    DATETIME(3)  NOT NULL,
    updated_at    DATETIME(3)  NOT NULL,
    PRIMARY KEY (task_list_id, id),
    INDEX idx_tasks_list (task_list_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """\
CREATE TABLE IF NOT EXISTS task_counters (
    task_list_id  VARCHAR(64)  PRIMARY KEY,
    next_id       BIGINT       NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
]

# Idempotent column migrations for databases created before a column existed.
# MySQL 8 lacks `ADD COLUMN IF NOT EXISTS`, so we probe information_schema first.
# Each entry: (table, column, [SQL statements run once, when the column is added]).
# The list lets a migration backfill the new column right after adding it.
_COLUMN_MIGRATIONS: list[tuple[str, str, list[str]]] = [
    (
        "agents",
        "config",
        ["ALTER TABLE agents ADD COLUMN config JSON DEFAULT NULL"],
    ),
    (
        "sessions",
        "title",
        [
            "ALTER TABLE sessions ADD COLUMN title VARCHAR(300) DEFAULT NULL "
            "AFTER agent_id"
        ],
    ),
    (
        "sessions",
        "last_message_at",
        [
            "ALTER TABLE sessions ADD COLUMN last_message_at DATETIME(3) "
            "DEFAULT NULL AFTER updated_at",
            # One-off backfill from the existing messages so pre-migration
            # sessions sort correctly instead of collapsing to NULL.
            """UPDATE sessions s SET s.last_message_at = (
                   SELECT MAX(m.created_at) FROM messages m
                   WHERE m.session_id = s.id
               )""",
        ],
    ),
    (
        "sessions",
        "deleted_at",
        ["ALTER TABLE sessions ADD COLUMN deleted_at DATETIME(3) DEFAULT NULL AFTER last_message_at"],
    ),
    (
        "messages",
        "deleted_at",
        ["ALTER TABLE messages ADD COLUMN deleted_at DATETIME(3) DEFAULT NULL AFTER created_at"],
    ),
    (
        "messages",
        "metadata",
        ["ALTER TABLE messages ADD COLUMN metadata JSON DEFAULT NULL AFTER from_session_id"],
    ),
    (
        "sessions",
        "branched_from_session_id",
        ["ALTER TABLE sessions ADD COLUMN branched_from_session_id VARCHAR(36) DEFAULT NULL "
         "AFTER parent_session_id"],
    ),
    (
        "sessions",
        "branched_from_message_id",
        ["ALTER TABLE sessions ADD COLUMN branched_from_message_id VARCHAR(36) DEFAULT NULL "
         "AFTER branched_from_session_id"],
    ),
    (
        "sessions",
        "branched_cutoff_at",
        ["ALTER TABLE sessions ADD COLUMN branched_cutoff_at DATETIME(3) DEFAULT NULL "
         "AFTER branched_from_message_id"],
    ),
    (
        "sessions",
        "join_into_session_id",
        ["ALTER TABLE sessions ADD COLUMN join_into_session_id VARCHAR(36) DEFAULT NULL "
         "AFTER branched_cutoff_at"],
    ),
    (
        "sessions",
        "joined_message_id",
        ["ALTER TABLE sessions ADD COLUMN joined_message_id VARCHAR(36) DEFAULT NULL "
         "AFTER join_into_session_id"],
    ),
    (
        "sessions",
        "dispatch_mode",
        ["ALTER TABLE sessions ADD COLUMN dispatch_mode TINYINT(1) NOT NULL DEFAULT 0 "
         "AFTER joined_message_id"],
    ),
    (
        "sessions",
        "join_outcome",
        ["ALTER TABLE sessions ADD COLUMN join_outcome VARCHAR(16) DEFAULT NULL "
         "AFTER joined_message_id"],
    ),
    (
        "sessions",
        "model",
        ["ALTER TABLE sessions ADD COLUMN model VARCHAR(200) DEFAULT NULL AFTER system_prompt_id"],
    ),
    (
        "sessions",
        "model_params",
        ["ALTER TABLE sessions ADD COLUMN model_params JSON DEFAULT NULL AFTER model"],
    ),
    (
        "sessions",
        "api_format",
        ["ALTER TABLE sessions ADD COLUMN api_format VARCHAR(16) DEFAULT NULL AFTER model_params"],
    ),
    (
        "agents",
        "openai_api_format",
        ["ALTER TABLE agents ADD COLUMN openai_api_format VARCHAR(16) NOT NULL DEFAULT 'chat' "
         "AFTER openai_base_url"],
    ),
]

# v1 plugin tables, replaced by plugin_service_*; children first for the FKs.
_DROP_V1_PLUGIN_TABLES = ("plugin_logs", "plugin_runs", "plugin_instances")

def _row_to_agent(row: dict[str, Any]) -> AgentTemplate:
    tool_names = row["tool_names"]
    if isinstance(tool_names, str):
        tool_names = json.loads(tool_names)
    # `.get` so a database not yet ALTER'd with config still loads.
    config = row.get("config")
    if isinstance(config, str):
        config = json.loads(config)
    return AgentTemplate(
        id=row["id"],
        name=row["name"],
        description=row["description"],
        agent_type=AgentType(row["agent_type"]),
        system_prompt=row.get("prompt_text") or "",
        system_prompt_id=row.get("system_prompt_id"),
        tool_names=tool_names,
        config=config or {},
        openai_model=row["openai_model"],
        openai_base_url=row["openai_base_url"],
        openai_api_format=row.get("openai_api_format") or "chat",
        created_at=row["created_at"],
    )


# agents/sessions store system_prompt_id; reads join the version's text in.
_AGENT_SELECT = (
    "SELECT a.*, p.content AS prompt_text FROM agents a "
    "LEFT JOIN system_prompts p ON p.id = a.system_prompt_id"
)
_SESSION_SELECT = (
    "SELECT s.*, p.content AS prompt_text FROM sessions s "
    "LEFT JOIN system_prompts p ON p.id = s.system_prompt_id"
)
# The session list: same columns, but no prompt text (see list_session_summaries).
_SESSION_SUMMARY_SELECT = "SELECT s.*, NULL AS prompt_text FROM sessions s"


def _row_to_system_prompt(row: dict[str, Any]) -> SystemPrompt:
    return SystemPrompt(id=row["id"], content=row["content"],
                        previous_id=row.get("previous_id"), created_at=row["created_at"])


def _row_to_session(row: dict[str, Any]) -> Session:
    return Session(
        id=row["id"],
        agent_id=row["agent_id"],
        title=row.get("title"),
        working_dir=row["working_dir"],
        parent_session_id=row["parent_session_id"],
        branched_from_session_id=row.get("branched_from_session_id"),
        branched_from_message_id=row.get("branched_from_message_id"),
        branched_cutoff_at=row.get("branched_cutoff_at"),
        join_into_session_id=row.get("join_into_session_id"),
        joined_message_id=row.get("joined_message_id"),
        join_outcome=row.get("join_outcome"),
        dispatch_mode=bool(row.get("dispatch_mode") or 0),
        # `.get` instead of `[]` so a database that hasn't had the additional_*
        # columns ALTER'd in yet still loads. Operators run that ALTER manually
        # (see CLAUDE.md / migration notes).
        additional_prompt=row.get("additional_prompt"),
        additional_prompt_path=row.get("additional_prompt_path"),
        system_prompt_snapshot=row.get("prompt_text"),
        system_prompt_id=row.get("system_prompt_id"),
        model=row.get("model"),
        model_params=_json_col(row.get("model_params"), None),
        api_format=row.get("api_format"),
        status=SessionStatus(row["status"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        last_message_at=row.get("last_message_at"),
        deleted_at=row.get("deleted_at"),
    )


def _row_to_message(row: dict[str, Any]) -> Message:
    # aiomysql returns JSON columns as strings; `.get` keeps databases that
    # predate the metadata column loadable until the migration runs.
    metadata = row.get("metadata")
    if isinstance(metadata, str):
        metadata = json.loads(metadata)
    return Message(
        id=row["id"],
        session_id=row["session_id"],
        role=MessageRole(row["role"]),
        content=row["content"],
        from_session_id=row["from_session_id"],
        metadata=metadata or {},
        created_at=row["created_at"],
        deleted_at=row.get("deleted_at"),
    )


def _metadata_json(metadata: dict) -> str | None:
    return json.dumps(metadata, ensure_ascii=False) if metadata else None


def _json_col(value: Any, default: Any) -> Any:
    # JSON columns come back as already-decoded objects on some aiomysql/MySQL
    # versions and as raw strings on others; normalize both.
    if value is None:
        return default
    if isinstance(value, str):
        return json.loads(value)
    return value


def _json_dump(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


def _row_to_task(row: dict[str, Any]) -> Task:
    return Task(
        id=row["id"],
        task_list_id=row["task_list_id"],
        subject=row["subject"],
        description=row["description"],
        active_form=row["active_form"],
        owner=row["owner"],
        status=TaskStatus(row["status"]),
        blocks=_json_col(row["blocks"], []),
        blocked_by=_json_col(row["blocked_by"], []),
        metadata=_json_col(row["metadata"], None),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class MySqlDatabase(IAgentDatabase):
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._pool: Pool | None = None

    async def connect(self) -> None:
        self._pool = await aiomysql.create_pool(
            host=self._settings.mysql_host,
            port=self._settings.mysql_port,
            user=self._settings.mysql_user,
            password=self._settings.mysql_password,
            db=self._settings.mysql_database,
            minsize=2,
            maxsize=10,
            autocommit=True,
        )
        await self._init_schema()
        await self._migrate_columns()
        await self._migrate_column_types()
        await self._migrate_system_prompts()
        await self._seed_agents()

    async def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
            await self._pool.wait_closed()
            self._pool = None

    async def _init_schema(self) -> None:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    for table in _DROP_V1_PLUGIN_TABLES:
                        await cur.execute(f"DROP TABLE IF EXISTS {table}")
                    for sql in _SCHEMA_SQL:
                        await cur.execute(sql)

    async def _migrate_columns(self) -> None:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    for table, column, statements in _COLUMN_MIGRATIONS:
                        await cur.execute(
                            """SELECT COUNT(*) FROM information_schema.columns
                               WHERE table_schema = %s
                                 AND table_name = %s
                                 AND column_name = %s""",
                            (self._settings.mysql_database, table, column),
                        )
                        (exists,) = await cur.fetchone()
                        if not exists:
                            for stmt in statements:
                                await cur.execute(stmt)

    async def _migrate_column_types(self) -> None:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """SELECT CHARACTER_MAXIMUM_LENGTH
                       FROM information_schema.columns
                       WHERE table_schema = %s
                         AND table_name = 'messages'
                         AND column_name = 'from_session_id'""",
                    (self._settings.mysql_database,),
                )
                row = await cur.fetchone()
                if row is None:
                    return
                (max_len,) = row
                if max_len is not None and max_len < 100:
                    await cur.execute(
                        "ALTER TABLE messages MODIFY COLUMN from_session_id VARCHAR(100) DEFAULT NULL"
                    )

    async def _table_columns(self, cur, table: str) -> set[str]:
        await cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = %s",
            (self._settings.mysql_database, table),
        )
        return {row[0].lower() for row in await cur.fetchall()}

    async def _migrate_system_prompts(self) -> None:
        """Move inline prompt text into system_prompts (one first version per
        agent / session), then drop the old text columns.

        For databases created before system_prompts: agents.system_prompt and
        sessions.system_prompt_snapshot become system_prompt_id. Rows move in
        one transaction; the DROP COLUMNs (implicit commits in MySQL) run after
        it, so a crash in between leaves the old column and the next start
        finishes without duplicating versions (only rows still lacking
        system_prompt_id are moved).
        """
        moves = (("agents", "system_prompt"), ("sessions", "system_prompt_snapshot"))
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                pending = []
                for table, old_column in moves:
                    columns = await self._table_columns(cur, table)
                    if "system_prompt_id" not in columns:
                        await cur.execute(
                            f"ALTER TABLE {table} ADD COLUMN system_prompt_id VARCHAR(36) DEFAULT NULL")
                    if old_column in columns:
                        pending.append((table, old_column))
                if not pending:
                    return
                await conn.begin()
                try:
                    for table, old_column in pending:
                        await cur.execute(
                            f"SELECT id, {old_column}, created_at FROM {table} "
                            f"WHERE {old_column} IS NOT NULL AND system_prompt_id IS NULL"
                        )
                        for row_id, text, created_at in await cur.fetchall():
                            prompt_id = await self._insert_prompt(cur, text, None, created_at)
                            await cur.execute(
                                f"UPDATE {table} SET system_prompt_id = %s WHERE id = %s",
                                (prompt_id, row_id))
                    await conn.commit()
                except Exception:
                    await conn.rollback()
                    raise
                for table, old_column in pending:
                    await cur.execute(f"ALTER TABLE {table} DROP COLUMN {old_column}")

    @staticmethod
    async def _insert_prompt(cur, content: str, previous_id: str | None, created_at=None) -> str:
        """Store one version on the caller's cursor (and transaction)."""
        prompt_id = str(uuid.uuid4())
        await cur.execute(
            "INSERT INTO system_prompts (id, content, previous_id, created_at) "
            "VALUES (%s, %s, %s, %s)",
            (prompt_id, content, previous_id, created_at or datetime.now(timezone.utc)),
        )
        return prompt_id

    async def _new_version(self, table: str, row_id: str, content: str) -> None:
        """Point an agents/sessions row at a new version of its prompt chained
        to the current one; nothing changes when the text is the same."""
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"SELECT t.system_prompt_id, p.content FROM {table} t "
                    f"LEFT JOIN system_prompts p ON p.id = t.system_prompt_id WHERE t.id = %s",
                    (row_id,),
                )
                current = await cur.fetchone()
                if current is None:
                    raise KeyError(row_id)
                current_id, current_text = current
                if current_id and current_text == content:
                    return
                await conn.begin()
                try:
                    prompt_id = await self._insert_prompt(cur, content, current_id)
                    await cur.execute(f"UPDATE {table} SET system_prompt_id = %s WHERE id = %s",
                                      (prompt_id, row_id))
                    await conn.commit()
                except Exception:
                    await conn.rollback()
                    raise

    async def get_system_prompt(self, prompt_id: str) -> SystemPrompt:
        async with self._pool.acquire() as conn:
            async with conn.cursor(DictCursor) as cur:
                await cur.execute("SELECT * FROM system_prompts WHERE id = %s", (prompt_id,))
                row = await cur.fetchone()
        if row is None:
            raise KeyError(f"System prompt '{prompt_id}' not found")
        return _row_to_system_prompt(row)

    async def _seed_agents(self) -> None:
        now = datetime.now(timezone.utc)
        from app.core.agent_files import is_file_backed
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    for agent in seed_agent_rows():
                        await cur.execute("SELECT 1 FROM agents WHERE id = %s", (agent["id"],))
                        if await cur.fetchone():
                            continue
                        # Same rule as the SQLite backend: a template the
                        # user keeps as a file is not seeded, since the file
                        # layer would shadow the row anyway.
                        if is_file_backed(agent["id"]):
                            logger.info("seed: agent %s is file-backed; not seeding a row", agent["id"])
                            continue
                        prompt_id = await self._insert_prompt(cur, agent["system_prompt"], None, now)
                        await cur.execute(
                        """INSERT IGNORE INTO agents
                           (id, name, description, agent_type, system_prompt_id,
                            tool_names, config, openai_model, openai_base_url,
                            openai_api_format, created_at)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                        (
                            agent["id"],
                            agent["name"],
                            agent["description"],
                            agent["agent_type"],
                            prompt_id,
                            json.dumps(agent["tool_names"]),
                            json.dumps(agent.get("config", {})),
                            agent["openai_model"],
                            agent["openai_base_url"],
                            agent.get("openai_api_format") or "chat",
                            now,
                        ),
                    )

    # ---- Agents ----

    async def list_agents(self) -> list[AgentTemplate]:
        async with self._pool.acquire() as conn:
            async with conn.cursor(DictCursor) as cur:
                await cur.execute(f"{_AGENT_SELECT} ORDER BY a.created_at")
                rows = await cur.fetchall()
        return [_row_to_agent(r) for r in rows]

    async def get_agent(self, agent_id: str) -> AgentTemplate:
        async with self._pool.acquire() as conn:
            async with conn.cursor(DictCursor) as cur:
                await cur.execute(f"{_AGENT_SELECT} WHERE a.id = %s", (agent_id,))
                row = await cur.fetchone()
        if row is None:
            raise KeyError(f"Agent '{agent_id}' not found")
        return _row_to_agent(row)

    async def create_agent(self, template: AgentTemplate) -> AgentTemplate:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await conn.begin()
                prompt_id = await self._insert_prompt(
                    cur, template.system_prompt, None, template.created_at)
                await cur.execute(
                    """INSERT INTO agents
                       (id, name, description, agent_type, system_prompt_id,
                        tool_names, config, openai_model, openai_base_url,
                        openai_api_format, created_at)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (
                        template.id,
                        template.name,
                        template.description,
                        template.agent_type.value,
                        prompt_id,
                        json.dumps(template.tool_names),
                        json.dumps(template.config),
                        template.openai_model,
                        template.openai_base_url,
                        template.openai_api_format,
                        template.created_at,
                    ),
                )
                await conn.commit()
        return template.model_copy(update={"system_prompt_id": prompt_id})

    async def update_agent(
        self,
        agent_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        system_prompt: str | None = None,
        tool_names: list[str] | None = None,
        config: dict | None = None,
        openai_model: str | None = None,
        openai_base_url: str | None = None,
        openai_api_format: str | None = None,
    ) -> AgentTemplate:
        updates: dict[str, Any] = {}
        await self.get_agent(agent_id)
        if system_prompt is not None:
            await self._new_version("agents", agent_id, system_prompt)
        if name is not None:
            updates["name"] = name
        if description is not None:
            updates["description"] = description
        if tool_names is not None:
            updates["tool_names"] = json.dumps(tool_names)
        if config is not None:
            updates["config"] = json.dumps(config)
        if openai_model is not None:
            updates["openai_model"] = openai_model
        if openai_base_url is not None:
            updates["openai_base_url"] = openai_base_url
        if openai_api_format is not None:
            updates["openai_api_format"] = openai_api_format

        if not updates:
            return await self.get_agent(agent_id)

        set_clause = ", ".join(f"{k} = %s" for k in updates)
        values = list(updates.values()) + [agent_id]

        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"UPDATE agents SET {set_clause} WHERE id = %s",
                    values,
                )
        return await self.get_agent(agent_id)

    async def delete_agent(self, agent_id: str) -> None:
        await self.get_agent(agent_id)
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute("DELETE FROM agents WHERE id = %s", (agent_id,))

    # ---- Sessions ----

    async def create_session(
        self,
        agent_id: str,
        working_dir: str | None = None,
        *,
        session_id: str | None = None,
        title: str | None = None,
        parent_session_id: str | None = None,
        additional_prompt: str | None = None,
        additional_prompt_path: str | None = None,
        system_prompt_snapshot: str | None = None,
        system_prompt_id: str | None = None,
        model: str | None = None,
        model_params: dict | None = None,
        api_format: str | None = None,
        branched_from_session_id: str | None = None,
        branched_from_message_id: str | None = None,
        branched_cutoff_at: datetime | None = None,
        join_into_session_id: str | None = None,
        agent: AgentTemplate | None = None,
    ) -> Session:
        # agent: the template, already read (the file layer hands in a
        # file-backed one that has no row to look up).
        agent = agent or await self.get_agent(agent_id)
        session = Session(
            id=session_id or str(uuid.uuid4()),
            agent_id=agent_id,
            title=title,
            working_dir=working_dir,
            parent_session_id=parent_session_id,
            additional_prompt=additional_prompt,
            additional_prompt_path=additional_prompt_path,
            model=model,
            model_params=model_params,
            api_format=api_format,
            branched_from_session_id=branched_from_session_id,
            branched_from_message_id=branched_from_message_id,
            branched_cutoff_at=branched_cutoff_at,
            join_into_session_id=join_into_session_id,
        )
        # Seed a friendly default so the UI never shows a blank title. Uses the
        # agent's name + creation time; a caller-supplied title (e.g. a spawning
        # agent's task description) takes precedence.
        if not session.title:
            session.title = f"{agent.name} · {session.created_at:%H:%M}"
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await conn.begin()
                prompt_id = system_prompt_id
                if system_prompt_snapshot is not None:
                    prompt_id = await self._insert_prompt(
                        cur, system_prompt_snapshot, None, session.created_at)
                await cur.execute(
                    """INSERT INTO sessions
                       (id, agent_id, title, working_dir, parent_session_id,
                        branched_from_session_id, branched_from_message_id, branched_cutoff_at,
                        join_into_session_id,
                        additional_prompt, additional_prompt_path,
                        system_prompt_id, model, model_params, api_format,
                        status, created_at, updated_at, last_message_at)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (
                        session.id,
                        session.agent_id,
                        session.title,
                        session.working_dir,
                        session.parent_session_id,
                        session.branched_from_session_id,
                        session.branched_from_message_id,
                        session.branched_cutoff_at,
                        session.join_into_session_id,
                        session.additional_prompt,
                        session.additional_prompt_path,
                        prompt_id,
                        session.model,
                        _json_dump(session.model_params),
                        session.api_format,
                        session.status.value,
                        session.created_at,
                        session.updated_at,
                        session.last_message_at,
                    ),
                )
                await conn.commit()
        return await self.get_session(session.id)

    async def update_session_title(self, session_id: str, title: str) -> Session:
        session = await self.get_session(session_id)
        session.title = title
        session.updated_at = datetime.now(timezone.utc)
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE sessions SET title = %s, updated_at = %s WHERE id = %s",
                    (session.title, session.updated_at, session_id),
                )
        return session

    async def update_session_working_dir(self, session_id: str, working_dir: str | None) -> Session:
        session = await self.get_session(session_id)
        session.working_dir = working_dir
        session.updated_at = datetime.now(timezone.utc)
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE sessions SET working_dir = %s, updated_at = %s WHERE id = %s",
                    (session.working_dir, session.updated_at, session_id),
                )
        return session

    async def update_session_model(
        self, session_id: str, model: str | None, model_params: dict | None,
        api_format: str | None = None,
    ) -> Session:
        session = await self.get_session(session_id)
        session.model = model
        session.model_params = model_params
        session.api_format = api_format
        session.updated_at = datetime.now(timezone.utc)
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE sessions SET model = %s, model_params = %s, api_format = %s, "
                    "updated_at = %s WHERE id = %s",
                    (model, _json_dump(model_params), api_format, session.updated_at, session_id),
                )
        return session

    async def update_session_dispatch_mode(self, session_id: str, enabled: bool) -> Session:
        session = await self.get_session(session_id)
        now = datetime.now(timezone.utc)
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE sessions SET dispatch_mode = %s, updated_at = %s WHERE id = %s",
                    (1 if enabled else 0, now, session_id),
                )
        session.dispatch_mode = enabled
        session.updated_at = now
        return session

    async def pending_joins(self) -> dict[str, int]:
        async with self._pool.acquire() as conn:
            async with conn.cursor(DictCursor) as cur:
                await cur.execute(
                    "SELECT join_into_session_id AS target, COUNT(*) AS n FROM sessions "
                    "WHERE join_into_session_id IS NOT NULL AND joined_message_id IS NULL "
                    "AND deleted_at IS NULL GROUP BY join_into_session_id")
                rows = await cur.fetchall()
        return {r["target"]: int(r["n"]) for r in rows}

    async def set_joined_message(self, session_id: str, message_id: str,
                                 outcome: str | None = None) -> Session:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                # Look the row up first: MySQL counts only changed rows, so a
                # repeat with the same values would otherwise read as "not found".
                await cur.execute("SELECT 1 FROM sessions WHERE id = %s", (session_id,))
                if await cur.fetchone() is None:
                    raise KeyError(f"Session '{session_id}' not found")
                await cur.execute(
                    "UPDATE sessions SET joined_message_id = %s, "
                    "join_outcome = COALESCE(%s, join_outcome) WHERE id = %s",
                    (message_id, outcome, session_id),
                )
        return await self.get_session(session_id, include_deleted=True)

    async def failed_joins(self) -> dict[str, int]:
        async with self._pool.acquire() as conn:
            async with conn.cursor(DictCursor) as cur:
                await cur.execute(
                    "SELECT join_into_session_id AS target, COUNT(*) AS n FROM sessions "
                    "WHERE join_into_session_id IS NOT NULL AND join_outcome = 'failed' "
                    "AND deleted_at IS NULL GROUP BY join_into_session_id")
                rows = await cur.fetchall()
        return {r["target"]: int(r["n"]) for r in rows}

    async def ack_failed_joins(self, session_id: str) -> int:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                return await cur.execute(
                    "UPDATE sessions SET join_outcome = 'failed_acked' "
                    "WHERE join_into_session_id = %s AND join_outcome = 'failed'",
                    (session_id,),
                )

    async def update_session_parent(self, session_id: str, parent_session_id: str | None) -> Session:
        session = await self.get_session(session_id)
        session.parent_session_id = parent_session_id
        session.updated_at = datetime.now(timezone.utc)
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE sessions SET parent_session_id = %s, updated_at = %s WHERE id = %s",
                    (session.parent_session_id, session.updated_at, session_id),
                )
        return session

    async def get_session(self, session_id: str, *, include_deleted: bool = False) -> Session:
        live = "" if include_deleted else " AND s.deleted_at IS NULL"
        async with self._pool.acquire() as conn:
            async with conn.cursor(DictCursor) as cur:
                await cur.execute(f"{_SESSION_SELECT} WHERE s.id = %s{live}", (session_id,))
                row = await cur.fetchone()
        if row is None:
            raise KeyError(f"Session '{session_id}' not found")
        return _row_to_session(row)

    async def update_session_system_prompt_snapshot(
        self,
        session_id: str,
        system_prompt_snapshot: str,
    ) -> Session:
        await self.get_session(session_id)
        await self._new_version("sessions", session_id, system_prompt_snapshot)
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute("UPDATE sessions SET updated_at = %s WHERE id = %s",
                                  (datetime.now(timezone.utc), session_id))
        return await self.get_session(session_id)

    async def list_sessions(self) -> list[Session]:
        async with self._pool.acquire() as conn:
            async with conn.cursor(DictCursor) as cur:
                await cur.execute(f"{_SESSION_SELECT} WHERE s.deleted_at IS NULL ORDER BY s.created_at")
                rows = await cur.fetchall()
        return [_row_to_session(r) for r in rows]

    async def list_session_summaries(self, *, include_deleted: bool = False) -> list[Session]:
        live = "" if include_deleted else " WHERE s.deleted_at IS NULL"
        async with self._pool.acquire() as conn:
            async with conn.cursor(DictCursor) as cur:
                await cur.execute(
                    f"{_SESSION_SUMMARY_SELECT}{live} ORDER BY s.created_at")
                rows = await cur.fetchall()
        return [_row_to_session(r) for r in rows]

    async def update_session_status(
        self, session_id: str, status: SessionStatus
    ) -> Session:
        now = datetime.now(timezone.utc)
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                result = await cur.execute(
                    """UPDATE sessions SET status = %s, updated_at = %s
                       WHERE id = %s""",
                    (status.value, now, session_id),
                )
        if result == 0:
            raise KeyError(f"Session '{session_id}' not found")
        return await self.get_session(session_id)

    async def soft_delete_session(self, session_id: str, *, at: datetime | None = None) -> None:
        now = at or datetime.now(timezone.utc)
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                result = await cur.execute(
                    """UPDATE sessions SET deleted_at = %s, updated_at = %s
                       WHERE id = %s AND deleted_at IS NULL""",
                    (now, now, session_id),
                )
                if result == 0:
                    raise KeyError(f"Session '{session_id}' not found")

    # ---- Messages ----

    async def add_message(
        self,
        session_id: str,
        role: MessageRole,
        content: str,
        *,
        from_session_id: str | None = None,
        metadata: dict | None = None,
        created_at: datetime | None = None,
    ) -> Message:
        await self.get_session(session_id)
        message = Message(
            session_id=session_id,
            role=role,
            content=content,
            from_session_id=from_session_id,
            metadata=dict(metadata or {}),
        )
        if created_at is not None:
            message.created_at = created_at
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """INSERT INTO messages
                       (id, session_id, role, content, from_session_id, metadata, created_at)
                       VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                    (
                        message.id,
                        message.session_id,
                        message.role.value,
                        message.content,
                        message.from_session_id,
                        _metadata_json(message.metadata),
                        message.created_at,
                    ),
                )
                # Denormalized "last activity" marker on the session. Kept in
                # sync here because add_message is the only write path for
                # messages, which keeps the dashboard's sort key a plain column
                # read instead of a MAX() join over the (large) messages table.
                await cur.execute(
                    "UPDATE sessions SET last_message_at = %s WHERE id = %s "
                    "AND (last_message_at IS NULL OR last_message_at < %s)",
                    (message.created_at, session_id, message.created_at),
                )
        await get_plugin_event_bus().publish(PluginEvent(
            type="message.created",
            source=from_session_id or "augentia",
            data=message.model_dump(mode="json"),
        ))
        return message

    async def get_message(self, message_id: str) -> Message:
        async with self._pool.acquire() as conn:
            async with conn.cursor(DictCursor) as cur:
                await cur.execute("SELECT * FROM messages WHERE id = %s", (message_id,))
                row = await cur.fetchone()
        if row is None:
            raise KeyError(f"Message '{message_id}' not found")
        return _row_to_message(row)

    async def get_own_messages(
        self, session_id: str, *, include_deleted: bool = False,
        before: datetime | None = None,
        after: datetime | None = None,
        tail: int | None = None,
    ) -> list[Message]:
        where = "" if include_deleted else " AND deleted_at IS NULL"
        params: list[Any] = [session_id]
        if before is not None:
            where += " AND created_at < %s"
            params.append(before)
        if after is not None:
            where += " AND created_at >= %s"
            params.append(after)
        if tail is not None:
            # The last `tail` rows of the filtered set, returned oldest first.
            sql = f"""SELECT * FROM (
                       SELECT * FROM messages
                       WHERE session_id = %s{where}
                       ORDER BY created_at DESC, id DESC LIMIT %s
                     ) t ORDER BY created_at, id"""
            params.append(max(tail, 0))
        else:
            sql = f"""SELECT * FROM messages
                       WHERE session_id = %s{where}
                       ORDER BY created_at, id"""
        async with self._pool.acquire() as conn:
            async with conn.cursor(DictCursor) as cur:
                await cur.execute(sql, params)
                rows = await cur.fetchall()
        return [_row_to_message(r) for r in rows]

    async def soft_delete_messages_from(self, session_id: str, message_id: str) -> Message:
        await self.get_session(session_id)
        async with self._pool.acquire() as conn:
            async with conn.cursor(DictCursor) as cur:
                await cur.execute(
                    """SELECT * FROM messages
                       WHERE session_id = %s AND id = %s AND deleted_at IS NULL""",
                    (session_id, message_id),
                )
                row = await cur.fetchone()
                if row is None:
                    raise KeyError(f"Message '{message_id}' not found")
                target = _row_to_message(row)

            now = datetime.now(timezone.utc)
            async with conn.cursor() as cur:
                await cur.execute(
                    """UPDATE messages SET deleted_at = %s
                       WHERE session_id = %s AND deleted_at IS NULL
                         AND created_at >= %s""",
                    (now, session_id, target.created_at),
                )
                await cur.execute(
                    """UPDATE sessions s SET last_message_at = (
                           SELECT MAX(m.created_at) FROM messages m
                           WHERE m.session_id = s.id AND m.deleted_at IS NULL
                       ) WHERE s.id = %s""",
                    (session_id,),
                )
        return target

    async def soft_delete_messages(
        self, session_id: str, message_ids: list[str], *, metadata: dict | None = None,
    ) -> int:
        await self.get_session(session_id)
        ids = list(dict.fromkeys(message_ids))
        if not ids:
            return 0
        placeholders = ",".join(["%s"] * len(ids))
        now = datetime.now(timezone.utc)
        async with self._pool.acquire() as conn:
            await conn.begin()
            try:
                async with conn.cursor() as cur:
                    if not metadata:
                        changed = await cur.execute(
                            f"""UPDATE messages SET deleted_at = %s
                               WHERE session_id = %s AND deleted_at IS NULL
                                 AND id IN ({placeholders})""",
                            (now, session_id, *ids),
                        )
                    else:
                        changed = await cur.execute(
                            f"""UPDATE messages SET deleted_at = %s,
                                   metadata = JSON_MERGE_PATCH(COALESCE(metadata, JSON_OBJECT()), %s)
                               WHERE session_id = %s AND deleted_at IS NULL
                                 AND id IN ({placeholders})""",
                            (now, json.dumps(metadata, ensure_ascii=False), session_id, *ids),
                        )
                    await cur.execute(
                        """UPDATE sessions s SET last_message_at = (
                               SELECT MAX(m.created_at) FROM messages m
                               WHERE m.session_id = s.id AND m.deleted_at IS NULL
                           ) WHERE s.id = %s""",
                        (session_id,),
                    )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        return changed

    async def replace_message(self, session_id: str, message_id: str, content: str,
                              metadata: dict) -> Message:
        await self.get_session(session_id)
        async with self._pool.acquire() as conn:
            await conn.begin()
            try:
                async with conn.cursor(DictCursor) as cur:
                    await cur.execute(
                        """SELECT * FROM messages
                           WHERE session_id = %s AND id = %s AND deleted_at IS NULL
                           FOR UPDATE""",
                        (session_id, message_id),
                    )
                    row = await cur.fetchone()
                    if row is None:
                        raise KeyError(f"Message '{message_id}' not found")
                    old = _row_to_message(row)
                    new = Message(session_id=session_id, role=old.role, content=content,
                                  from_session_id=old.from_session_id, metadata=dict(metadata),
                                  created_at=old.created_at)
                    await cur.execute(
                        "UPDATE messages SET deleted_at = %s, metadata = %s WHERE id = %s",
                        (datetime.now(timezone.utc),
                         _metadata_json({**(old.metadata or {}), "edited_to": new.id}),
                         message_id),
                    )
                    await cur.execute(
                        """INSERT INTO messages
                           (id, session_id, role, content, from_session_id, metadata, created_at)
                           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                        (new.id, session_id, new.role.value, new.content, new.from_session_id,
                         _metadata_json(new.metadata), new.created_at),
                    )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        return new

    # ------- v2 plugin service runs / logs -------

    async def create_service_run(self, plugin_id: str, service: str, *, session_id: str | None = None,
                                 restart_count: int = 0) -> PluginServiceRun:
        run = PluginServiceRun(plugin_id=plugin_id, service=service, session_id=session_id,
                               restart_count=restart_count)
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO plugin_service_runs "
                    "(id, plugin_id, service, session_id, status, restart_count, started_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (run.id, plugin_id, service, session_id, run.status, restart_count, run.started_at),
                )
        return run

    async def _get_service_run(self, run_id: str) -> PluginServiceRun:
        async with self._pool.acquire() as conn:
            async with conn.cursor(DictCursor) as cur:
                await cur.execute("SELECT * FROM plugin_service_runs WHERE id = %s", (run_id,))
                row = await cur.fetchone()
        if row is None:
            raise KeyError(f"Service run '{run_id}' not found")
        return PluginServiceRun(**row)

    async def update_service_run(self, run_id: str, *, status: str | None = None, running_at: Any = _UNSET,
                                 exited_at: Any = _UNSET, exit_code: Any = _UNSET,
                                 error: Any = _UNSET) -> PluginServiceRun:
        updates: dict[str, Any] = {}
        if status is not None:
            updates["status"] = status
        for key, value in (("running_at", running_at), ("exited_at", exited_at),
                           ("exit_code", exit_code), ("error", error)):
            if value is not _UNSET:
                updates[key] = value
        if updates:
            set_clause = ", ".join(f"{k} = %s" for k in updates)
            async with self._pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(f"UPDATE plugin_service_runs SET {set_clause} WHERE id = %s",
                                      [*updates.values(), run_id])
        return await self._get_service_run(run_id)

    async def list_service_runs(self, plugin_id: str, *, service: str | None = None,
                                session_id: str | None = None, limit: int = 100) -> list[PluginServiceRun]:
        clauses, values = ["plugin_id = %s"], [plugin_id]
        if service is not None:
            clauses.append("service = %s")
            values.append(service)
        if session_id is not None:
            clauses.append("session_id = %s")
            values.append(session_id)
        async with self._pool.acquire() as conn:
            async with conn.cursor(DictCursor) as cur:
                await cur.execute(
                    f"SELECT * FROM plugin_service_runs WHERE {' AND '.join(clauses)} "
                    "ORDER BY started_at DESC LIMIT %s", [*values, limit])
                rows = await cur.fetchall()
        return [PluginServiceRun(**r) for r in rows]

    async def interrupt_active_service_runs(self, error: str) -> int:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                return await cur.execute(
                    "UPDATE plugin_service_runs SET status = 'errored', error = %s, exited_at = %s "
                    "WHERE status IN ('starting', 'running', 'stopping')",
                    (error, datetime.now(timezone.utc)))

    async def add_service_log(self, plugin_id: str, line: str, *, level: str = "info",
                              run_id: str | None = None, session_id: str | None = None) -> PluginServiceLog:
        log = PluginServiceLog(plugin_id=plugin_id, run_id=run_id, session_id=session_id, level=level, line=line)
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO plugin_service_logs (plugin_id, run_id, session_id, ts, level, line) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (plugin_id, run_id, session_id, log.ts, level, line))
                log.id = cur.lastrowid
        return log

    async def list_service_logs(self, plugin_id: str, *, run_id: str | None = None,
                                session_id: str | None = None, limit: int = 500) -> list[PluginServiceLog]:
        clauses, values = ["plugin_id = %s"], [plugin_id]
        if run_id is not None:
            clauses.append("run_id = %s")
            values.append(run_id)
        if session_id is not None:
            clauses.append("session_id = %s")
            values.append(session_id)
        async with self._pool.acquire() as conn:
            async with conn.cursor(DictCursor) as cur:
                await cur.execute(
                    f"SELECT * FROM plugin_service_logs WHERE {' AND '.join(clauses)} "
                    "ORDER BY id DESC LIMIT %s", [*values, limit])
                rows = await cur.fetchall()
        return [PluginServiceLog(**r) for r in reversed(rows)]

    async def prune_service_logs(self, plugin_id: str, keep: int) -> int:
        async with self._pool.acquire() as conn:
            async with conn.cursor(DictCursor) as cur:
                await cur.execute(
                    "SELECT id FROM plugin_service_logs WHERE plugin_id = %s ORDER BY id DESC LIMIT 1 OFFSET %s",
                    (plugin_id, keep))
                row = await cur.fetchone()
                if row is None:
                    return 0
                return await cur.execute(
                    "DELETE FROM plugin_service_logs WHERE plugin_id = %s AND id <= %s", (plugin_id, row["id"]))

    async def _next_task_id(self, task_list_id: str) -> int:

        # Atomic per-list counter via the LAST_INSERT_ID upsert trick: the INSERT
        # seeds next_id=1, the ON DUPLICATE path bumps it; both stash the value in
        # the connection's LAST_INSERT_ID() so a single follow-up SELECT reads it.
        # Counter survives deletes, so ids are monotonic and never reused.
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """INSERT INTO task_counters (task_list_id, next_id)
                       VALUES (%s, LAST_INSERT_ID(1))
                       ON DUPLICATE KEY UPDATE next_id = LAST_INSERT_ID(next_id + 1)""",
                    (task_list_id,),
                )
                await cur.execute("SELECT LAST_INSERT_ID()")
                row = await cur.fetchone()
        return int(row[0])

    async def create_task(
        self,
        task_list_id: str,
        subject: str,
        description: str,
        *,
        active_form: str | None = None,
        metadata: dict | None = None,
    ) -> Task:
        next_id = await self._next_task_id(task_list_id)
        task = Task(
            id=str(next_id),
            task_list_id=task_list_id,
            subject=subject,
            description=description,
            active_form=active_form,
            metadata=metadata,
        )
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """INSERT INTO tasks
                       (task_list_id, id, subject, description, active_form,
                        owner, status, blocks, blocked_by, metadata,
                        created_at, updated_at)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (
                        task.task_list_id,
                        task.id,
                        task.subject,
                        task.description,
                        task.active_form,
                        task.owner,
                        task.status.value,
                        json.dumps(task.blocks),
                        json.dumps(task.blocked_by),
                        json.dumps(task.metadata) if task.metadata is not None else None,
                        task.created_at,
                        task.updated_at,
                    ),
                )
        return task

    async def get_task(self, task_list_id: str, task_id: str) -> Task | None:
        async with self._pool.acquire() as conn:
            async with conn.cursor(DictCursor) as cur:
                await cur.execute(
                    "SELECT * FROM tasks WHERE task_list_id = %s AND id = %s",
                    (task_list_id, task_id),
                )
                row = await cur.fetchone()
        return _row_to_task(row) if row else None

    async def list_tasks(self, task_list_id: str) -> list[Task]:
        async with self._pool.acquire() as conn:
            async with conn.cursor(DictCursor) as cur:
                await cur.execute(
                    "SELECT * FROM tasks WHERE task_list_id = %s "
                    "ORDER BY CAST(id AS UNSIGNED)",
                    (task_list_id,),
                )
                rows = await cur.fetchall()
        return [_row_to_task(r) for r in rows]

    async def _write_task(self, task: Task) -> None:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """UPDATE tasks SET
                       subject = %s, description = %s, active_form = %s,
                       owner = %s, status = %s, blocks = %s, blocked_by = %s,
                       metadata = %s, updated_at = %s
                       WHERE task_list_id = %s AND id = %s""",
                    (
                        task.subject,
                        task.description,
                        task.active_form,
                        task.owner,
                        task.status.value,
                        json.dumps(task.blocks),
                        json.dumps(task.blocked_by),
                        json.dumps(task.metadata) if task.metadata is not None else None,
                        task.updated_at,
                        task.task_list_id,
                        task.id,
                    ),
                )

    async def update_task(
        self,
        task_list_id: str,
        task_id: str,
        *,
        subject: str | None = None,
        description: str | None = None,
        active_form: str | None = None,
        status: TaskStatus | None = None,
        owner: str | None = _UNSET,
        metadata: dict | None = None,
        add_blocks: list[str] | None = None,
        add_blocked_by: list[str] | None = None,
    ) -> Task | None:
        task = await self.get_task(task_list_id, task_id)
        if task is None:
            return None

        if subject is not None:
            task.subject = subject
        if description is not None:
            task.description = description
        if active_form is not None:
            task.active_form = active_form
        if status is not None:
            task.status = status
        if owner is not _UNSET:
            task.owner = owner
        if metadata is not None:
            merged = dict(task.metadata or {})
            for k, v in metadata.items():
                if v is None:
                    merged.pop(k, None)
                else:
                    merged[k] = v
            task.metadata = merged or None

        # Reciprocal dependency wiring: A blocks B  <=>  B blockedBy A. The other
        # side of each edge is read-modify-written separately (autocommit, no txn).
        for other_id in add_blocks or []:
            other = await self.get_task(task_list_id, other_id)
            if other is None:
                continue
            if other_id not in task.blocks:
                task.blocks.append(other_id)
            if task_id not in other.blocked_by:
                other.blocked_by.append(task_id)
                other.updated_at = datetime.now(timezone.utc)
                await self._write_task(other)
        for other_id in add_blocked_by or []:
            other = await self.get_task(task_list_id, other_id)
            if other is None:
                continue
            if other_id not in task.blocked_by:
                task.blocked_by.append(other_id)
            if task_id not in other.blocks:
                other.blocks.append(task_id)
                other.updated_at = datetime.now(timezone.utc)
                await self._write_task(other)

        task.updated_at = datetime.now(timezone.utc)
        await self._write_task(task)
        return task

    async def delete_task(self, task_list_id: str, task_id: str) -> bool:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                result = await cur.execute(
                    "DELETE FROM tasks WHERE task_list_id = %s AND id = %s",
                    (task_list_id, task_id),
                )
        if result == 0:
            return False
        # Cascade: strip dangling references from every other task in the list.
        for other in await self.list_tasks(task_list_id):
            changed = False
            if task_id in other.blocks:
                other.blocks.remove(task_id)
                changed = True
            if task_id in other.blocked_by:
                other.blocked_by.remove(task_id)
                changed = True
            if changed:
                other.updated_at = datetime.now(timezone.utc)
                await self._write_task(other)
        return True
