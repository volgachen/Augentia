"""Scheduler plugin for Augentia (plugin API v1).

Sends a configured message to a configured session when a time condition is
hit. Configuration is global only (Plugins page): a timezone and a list of
schedule rules, each with a ``cron`` expression or a one-off ``once_at``
moment. No tools are exposed to the model.

The global ``ticker`` service wakes once a minute (aligned to the wall clock
in the configured timezone), checks every enabled rule against the current
minute and delivers matching messages through ``ctx.sessions.send``.

Delivery guarantees:

- **No catch-up.** Only the current minute is checked. Moments missed while
  the backend was down are not replayed.
- **At most once per rule per minute, across restarts.** Every successful
  delivery is recorded as ``(rule key, minute key)`` in ``fired_state.json``
  under ``ctx.data_dir``. The file keeps a bounded number of recent entries.
- **One bad rule never stops the others.** An invalid rule is skipped with a
  warning; a failing ``sessions.send`` is logged and shown on the card, and
  the ticker keeps running.

Files in ``ctx.data_dir``: ``fired_state.json``.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.plugins.sdk import Plugin, PluginContext, service

from .schedule import Cron, ScheduleError, load_timezone, minute_key, parse_once, rule_key, timezone_name

# Persisted "already fired" entries: this many most recent are kept.
FIRED_KEEP = 2000
# Recent history shown on the card.
HISTORY = 5


def _text(rule: dict, field: str, where: str, *, required: bool = True) -> str | None:
    value = rule.get(field)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ScheduleError(f"{where}: {field} is required")
        return None
    if not isinstance(value, str):
        raise ScheduleError(f"{where}: {field} must be a string")
    return value.strip()


class CompiledRule:
    """A validated schedule rule with its parsed time condition."""

    def __init__(self, raw: dict, index: int, tz: ZoneInfo | timezone) -> None:
        if not isinstance(raw, dict):
            raise ScheduleError(f"schedule #{index + 1} must be an object")
        name = _text(raw, "name", f"schedule #{index + 1}", required=False)
        rid = _text(raw, "id", f"schedule #{index + 1}", required=False)
        self.name = name or rid or f"schedule #{index + 1}"
        # Error messages name the rule by id or name when it has either.
        self.where = f"schedule {rule_key(raw)!r}" if rule_key(raw) else f"schedule #{index + 1}"
        self.key = rule_key(raw) or f"#{index + 1}"
        enabled = raw.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ScheduleError(f"{self.where}: enabled must be true or false")
        self.enabled = enabled
        self.session_id = _text(raw, "session_id", self.where)
        self.message = _text(raw, "message", self.where)
        cron_text = _text(raw, "cron", self.where, required=False)
        once_text = _text(raw, "once_at", self.where, required=False)
        if cron_text and once_text:
            raise ScheduleError(f"{self.where}: set either cron or once_at, not both")
        if not cron_text and not once_text:
            raise ScheduleError(f"{self.where}: needs a cron expression or a once_at time")
        if cron_text:
            try:
                self.cron: Cron | None = Cron.parse(cron_text)
            except ScheduleError as exc:
                raise ScheduleError(f"{self.where}: {exc}") from exc
            self.once_at: datetime | None = None
        else:
            self.cron = None
            try:
                self.once_at = parse_once(once_text, tz)
            except ScheduleError as exc:
                raise ScheduleError(f"{self.where}: {exc}") from exc
        self.when = f"cron {cron_text}" if cron_text else f"once {once_text}"

    def matches(self, now: datetime) -> bool:
        if self.cron is not None:
            return self.cron.matches(now)
        return self.once_at is not None and minute_key(self.once_at) == minute_key(now)


def compile_rules(schedules: Any, tz: ZoneInfo | timezone) -> tuple[list[CompiledRule], list[str]]:
    """Valid rules plus a message for each invalid one."""
    if schedules is None:
        return [], []
    if not isinstance(schedules, list):
        return [], [f"schedules must be a list, got {type(schedules).__name__}"]
    rules: list[CompiledRule] = []
    errors: list[str] = []
    seen: set[str] = set()
    for index, raw in enumerate(schedules):
        try:
            rule = CompiledRule(raw, index, tz)
        except ScheduleError as exc:
            errors.append(str(exc))
            continue
        if rule.key in seen:
            errors.append(f"{rule.where}: duplicate id/name {rule.key!r}; each rule needs a unique one")
            continue
        seen.add(rule.key)
        rules.append(rule)
    return rules, errors


class FiredState:
    """(rule key, minute key) pairs already delivered, persisted to JSON."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._entries: dict[str, str] = {}  # "rule\u0000minute" -> ISO time fired
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            return  # an unreadable file only costs de-duplication, never the service
        entries = data.get("fired") if isinstance(data, dict) else None
        if isinstance(entries, dict):
            self._entries = {str(k): str(v) for k, v in entries.items()}

    def has(self, rule: str, minute: str) -> bool:
        return f"{rule}\u0000{minute}" in self._entries

    def add(self, rule: str, minute: str, when: datetime) -> None:
        self._entries[f"{rule}\u0000{minute}"] = when.isoformat()
        # Keep the newest FIRED_KEEP by the recorded time.
        if len(self._entries) > FIRED_KEEP:
            ordered = sorted(self._entries.items(), key=lambda kv: kv[1])
            self._entries = dict(ordered[-FIRED_KEEP:])
        self._save()

    def _save(self) -> None:
        tmp = self._path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"fired": self._entries}, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self._path)

    def __len__(self) -> int:
        return len(self._entries)


def _sleep_until_next_minute(now: datetime) -> float:
    """Seconds from ``now`` to the start of the next minute, plus a small margin."""
    target = (now + timedelta(minutes=1)).replace(second=0, microsecond=0)
    return max(0.05, (target - now).total_seconds() + 0.05)


class SchedulerPlugin(Plugin):
    def __init__(self) -> None:
        super().__init__()
        self.ctx: PluginContext | None = None
        self._fired: FiredState | None = None
        self._history: list[dict[str, str]] = []
        self._last_error: str | None = None
        self._last_check: str | None = None
        self._running = False
        self._config_errors: list[str] = []
        # Config errors already logged, so each is reported once, not every minute.
        self._logged_config_errors: set[str] = set()

    # ---- lifecycle ----

    async def on_load(self, ctx: PluginContext) -> None:
        self.ctx = ctx
        self._fired = FiredState(ctx.data_dir / "fired_state.json")
        rules, errors, tz_name = self._compile()
        self._render(rules, errors, tz_name)

    # ---- config ----

    def _tz_label(self) -> str:
        """What the settings say, for display when the zone itself is invalid."""
        assert self.ctx is not None
        value = self.ctx.global_config.get("timezone")
        return value if isinstance(value, str) and value.strip() else "local"

    def _schedules(self) -> tuple[Any, ZoneInfo | timezone, str]:
        assert self.ctx is not None
        config = self.ctx.global_config
        tz = load_timezone(config.get("timezone"))
        return config.get("schedules"), tz, timezone_name(tz)

    def _compile(self) -> tuple[list[CompiledRule], list[str], str]:
        """Current rules; a bad timezone yields no rules and one error."""
        try:
            schedules, tz, tz_name = self._schedules()
        except ScheduleError as exc:
            return [], [str(exc)], self._tz_label()
        rules, errors = compile_rules(schedules, tz)
        return rules, errors, tz_name

    # ---- UI ----

    def _render(self, rules: list[CompiledRule], errors: list[str], tz_name: str) -> None:
        if self.ctx is None:
            return
        active = sum(1 for r in rules if r.enabled)
        status = "error" if (errors or self._last_error) else "ok" if self._running else "idle"
        message = f"{active} active rule(s) · {tz_name}"
        if self._last_check:
            message += f" · checked {self._last_check}"
        if errors:
            message += f" · {len(errors)} invalid"
        if self._last_error:
            message += f" · last error: {self._last_error}"
        sections = []
        for rule in rules:
            line = f"{'on' if rule.enabled else 'off'} · {rule.when} · → {rule.session_id[:8]}"
            sections.append({"title": rule.name, "status": "ok" if rule.enabled else "idle", "message": line})
        for error in (errors or [])[:HISTORY]:
            sections.append({"title": "Invalid rule", "status": "error", "message": error})
        if self._history:
            sections.append({"title": "Recent", "status": "idle",
                             "message": " | ".join(h["text"] for h in self._history[-HISTORY:])})
        self.ctx.ui.update_nowait({
            "status": status, "message": message, "sections": sections,
        })

    # ---- service ----

    @service("ticker", scope="global", autostart=True, restart="on-failure")
    async def ticker(self, ctx: PluginContext) -> None:
        """Wake at every minute boundary and deliver due messages."""
        self._running = True
        try:
            while True:
                now = datetime.now(self._timezone())
                self._last_check = now.strftime("%Y-%m-%d %H:%M")
                await self._tick(ctx, now)
                await asyncio.sleep(_sleep_until_next_minute(now))
        finally:
            self._running = False

    def _timezone(self) -> ZoneInfo | timezone:
        """The zone for wall-clock reads; falls back to UTC if the config is invalid."""
        try:
            return load_timezone(self.ctx.global_config.get("timezone") if self.ctx else None)
        except ScheduleError:
            return timezone.utc

    async def _tick(self, ctx: PluginContext, now: datetime) -> None:
        rules, errors, tz_name = self._compile()
        self._config_errors = errors
        self._last_error = None  # only failures of this tick show as an error
        for error in errors:
            if error not in self._logged_config_errors:
                ctx.log.warning(f"skipping invalid schedule: {error}")
                self._logged_config_errors.add(error)
        self._logged_config_errors = set(errors)
        minute = minute_key(now)
        for rule in rules:
            if not rule.enabled or not rule.matches(now):
                continue
            if self._fired is not None and self._fired.has(rule.key, minute):
                continue
            try:
                await ctx.sessions.send(rule.session_id, rule.message, label=f"scheduler:{rule.key}")
            except KeyError:
                self._fail(ctx, rule, f"session {rule.session_id[:8]} does not exist (or was closed)")
            except Exception as exc:
                self._fail(ctx, rule, f"{type(exc).__name__}: {exc}")
            else:
                if self._fired is not None:
                    try:
                        self._fired.add(rule.key, minute, now)
                    except OSError as exc:
                        ctx.log.warning(f"could not persist fired state: {exc}")
                self._record(ctx, rule, "sent")
        self._render(rules, errors, tz_name)

    def _record(self, ctx: PluginContext, rule: CompiledRule, outcome: str) -> None:
        stamp = datetime.now(self._timezone()).strftime("%H:%M")
        self._history.append({"text": f"{stamp} {rule.name} {outcome}"})
        del self._history[:-HISTORY]
        ctx.log.info(f"schedule {rule.name} {outcome}", session_id=rule.session_id)

    def _fail(self, ctx: PluginContext, rule: CompiledRule, reason: str) -> None:
        self._last_error = f"{rule.name}: {reason}"
        ctx.log.error(f"schedule {rule.name} failed: {reason}", session_id=rule.session_id)
        self._record(ctx, rule, f"failed ({reason})")
