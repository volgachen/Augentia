"""Offline checks for the scheduler plugin (no server, no model, no network).

Covers:
  - manifest: no tools, exactly one global autostart service, default_enabled false,
    and the settings schema (cron / once_at exclusivity, required fields)
  - cron matching: */n, a-b, a-b/n, lists, names (mon-fri, jan-mar), dom+dow
    union, weekday 0/7, and rejection of malformed expressions
  - once_at: plain, ISO with offset / Z, malformed
  - timezone: named zone (ZoneInfo or the fixed-offset fallback), local, unknown
  - de-duplication: persisted fired_state.json survives a restart; a rule fires
    once per minute even if the ticker runs twice or the service restarts
  - no catch-up: a once_at in the past never fires; a missed minute is not replayed
  - isolation: an invalid rule or a failing sessions.send never stops the ticker
  - the ticker service end to end: ctx.sessions.send called with label,
    ctx.ui updated, logs written

Run from backend/:  python scripts/test_plugin_scheduler.py
"""
import asyncio
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import _common  # noqa: F401 — sys.path + logging

from _common import fail, ok, section

from jsonschema import Draft202012Validator  # noqa: E402

from app.plugins.manifest import read_manifest  # noqa: E402
from app.plugins.sdk import collect_capabilities  # noqa: E402
from plugins.scheduler import plugin as plugin_module  # noqa: E402
from plugins.scheduler.plugin import (  # noqa: E402
    FiredState, SchedulerPlugin, compile_rules, _sleep_until_next_minute,
)
from plugins.scheduler.schedule import (  # noqa: E402
    Cron, ScheduleError, load_timezone, minute_key, parse_once, timezone_name,
)

failures = 0
PLUGIN_DIR = Path(__file__).resolve().parent.parent / "plugins" / "scheduler"


def check(cond: bool, label: str) -> None:
    global failures
    if cond:
        ok(label)
    else:
        failures += 1
        fail(label)


def raises(fn, exc: type[Exception], label: str) -> None:
    try:
        fn()
    except exc:
        ok(label)
    except Exception as e:  # noqa: BLE001
        failures += 1
        fail(f"{label} (raised {type(e).__name__}: {e} instead)")
    else:
        failures += 1
        fail(f"{label} (nothing raised)")


# ---- fakes ----


class FakeLogger:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def _log(self, level: str, msg: str, **fields) -> None:
        text = f"{msg} " + " ".join(f"{k}={v!r}" for k, v in fields.items()) if fields else msg
        self.lines.append((level, text))

    def debug(self, msg: str, **fields) -> None:
        self._log("debug", msg, **fields)

    def info(self, msg: str, **fields) -> None:
        self._log("info", msg, **fields)

    def warning(self, msg: str, **fields) -> None:
        self._log("warning", msg, **fields)

    def error(self, msg: str, **fields) -> None:
        self._log("error", msg, **fields)


class FakeSessions:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str | None]] = []
        self.fail_for: dict[str, Exception] = {}

    async def send(self, session_id: str, content: str, *, images=None, label: str | None = None) -> None:
        if session_id in self.fail_for:
            raise self.fail_for[session_id]
        self.sent.append((session_id, content, label))


class FakeUI:
    def __init__(self) -> None:
        self.updates: list[dict] = []

    def update_nowait(self, state: dict) -> None:
        self.updates.append(state)

    async def update(self, state: dict) -> None:
        self.update_nowait(state)


class FakeContext:
    """Just enough of PluginContext for the scheduler."""

    def __init__(self, config: dict, data_dir: Path) -> None:
        self._config = config
        self.data_dir = data_dir
        self.log = FakeLogger()
        self.sessions = FakeSessions()
        self.ui = FakeUI()
        self.plugin_id = "scheduler"

    @property
    def global_config(self) -> dict:
        return dict(self._config)

    @property
    def last_ui(self) -> dict:
        return self.ui.updates[-1]


TZ = load_timezone("Asia/Shanghai")


def at(text: str) -> datetime:
    fmt = "%Y-%m-%d %H:%M:%S" if text.count(":") == 2 else "%Y-%m-%d %H:%M"
    return datetime.strptime(text, fmt).replace(tzinfo=TZ)


def rule(session_id="s1", message="hello", **extra) -> dict:
    base = {"id": "r1", "name": "Rule 1", "session_id": session_id, "message": message}
    base.update(extra)
    return base


async def run_ticks(plugin: SchedulerPlugin, ctx: FakeContext, moments: list[datetime]) -> None:
    for moment in moments:
        await plugin._tick(ctx, moment)


def new_plugin(ctx: FakeContext) -> SchedulerPlugin:
    plugin = SchedulerPlugin()
    plugin.ctx = ctx
    plugin._fired = FiredState(ctx.data_dir / "fired_state.json")
    return plugin


# ---- sections ----

section("manifest and capabilities")
manifest = read_manifest(PLUGIN_DIR)
check(manifest.id == "scheduler" and manifest.name == "Scheduler", "manifest loads with id/name")
check(manifest.session.default_enabled is False, "session.default_enabled is false")
check(manifest.python_dependencies == [], "no python dependencies declared")
caps = collect_capabilities(getattr(plugin_module, manifest.entry_class), manifest.id)
check(caps.tools == (), "no tools exposed to the model")
check(caps.hooks == () and caps.actions == (), "no hooks, no actions")
check(len(caps.services) == 1, "exactly one service")
svc = caps.services[0]
check(svc.name == "ticker" and svc.scope == "global" and svc.autostart is True,
      "service 'ticker' is global and autostart")
check(svc.restart == "on-failure", "ticker restarts on failure")

schema = manifest.config.global_
validator = Draft202012Validator(schema)


def schema_errors(config: dict) -> list[str]:
    return [e.message for e in validator.iter_errors(config)]


check(schema_errors({"timezone": "Asia/Shanghai"}) == [], "schema accepts a timezone alone")
check(schema_errors({"schedules": [{"id": "a", "session_id": "s", "message": "m", "cron": "0 9 * * *"}]}) == [],
      "schema accepts a cron schedule")
check(schema_errors({"schedules": [{"session_id": "s", "message": "m", "once_at": "2026-01-01 09:00"}]}) == [],
      "schema accepts a once_at schedule")
check(bool(schema_errors({"schedules": [{"session_id": "s", "message": "m"}]})),
      "schema rejects a schedule without cron or once_at")
check(bool(schema_errors({"schedules": [{"session_id": "s", "message": "m", "cron": "* * * * *",
                                         "once_at": "2026-01-01 09:00"}]})),
      "schema rejects a schedule with both cron and once_at")
check(bool(schema_errors({"schedules": [{"id": "a", "message": "m", "cron": "* * * * *"}]})),
      "schema rejects a schedule without session_id")
check(bool(schema_errors({"schedules": [{"id": "a", "session_id": "s", "cron": "* * * * *"}]})),
      "schema rejects a schedule without message")
check(bool(schema_errors({"schedules": [{"session_id": "s", "message": "m", "cron": "* * * * *", "bogus": 1}]})),
      "schema rejects unknown schedule fields")
check(bool(schema_errors({"bogus": 1})), "schema rejects unknown top-level fields")
check(bool(schema_errors({"schedules": "nope"})), "schema rejects a non-list schedules")
check(bool(schema_errors({"schedules": [{"session_id": "s", "message": "m", "cron": "* * * * *", "enabled": "yes"}]})),
      "schema rejects a non-boolean enabled")

section("cron parsing and matching")
cron_cases = [
    ("*/15 * * * *", "2026-12-16 09:15", True),
    ("*/15 * * * *", "2026-12-16 09:16", False),
    ("*/15 * * * *", "2026-12-16 09:00", True),
    ("0 9 * * *", "2026-12-16 09:00", True),
    ("0 9 * * *", "2026-12-16 09:01", False),
    ("0 9 * * *", "2026-12-16 21:00", False),
    ("30 8,18 * * *", "2026-12-16 18:30", True),
    ("30 8,18 * * *", "2026-12-16 17:30", False),
    ("0 9-17 * * *", "2026-12-16 12:00", True),
    ("0 9-17 * * *", "2026-12-16 18:00", False),
    ("0 9-17/4 * * *", "2026-12-16 13:00", True),
    ("0 9-17/4 * * *", "2026-12-16 10:00", False),
    ("0 0 1 * *", "2026-12-01 00:00", True),
    ("0 0 1 * *", "2026-12-02 00:00", False),
    ("0 0 29 feb *", "2028-02-29 00:00", True),
    ("0 0 29 feb *", "2027-02-28 00:00", False),
    ("0 0 * jan-mar *", "2027-02-01 00:00", True),
    ("0 0 * jan-mar *", "2027-04-01 00:00", False),
    ("0 0 * JAN *", "2027-01-16 00:00", True),
    ("0 0 * * mon-fri", "2026-12-16 00:00", True),   # Wednesday
    ("0 0 * * mon-fri", "2026-12-20 00:00", False),  # Sunday
    ("0 0 * * MON-FRI", "2026-12-16 00:00", True),
    ("0 0 * * mon-fri", "2026-12-16 09:00", False),  # right day, wrong hour
    ("0 12 * * 0", "2026-12-20 12:00", True),
    ("0 12 * * 7", "2026-12-20 12:00", True),
    ("0 12 * * 7", "2026-12-21 12:00", False),
    ("0 12 * * 0-6", "2026-12-21 12:00", True),
    ("0 12 * * sat,sun", "2026-12-19 12:00", True),
    ("0 12 * * sat,sun", "2026-12-18 12:00", False),
    # dom and dow both restricted -> union
    ("0 0 1 * mon", "2026-12-07 00:00", True),   # a Monday
    ("0 0 1 * mon", "2026-12-01 00:00", True),   # the 1st (a Tuesday)
    ("0 0 1 * mon", "2026-12-02 00:00", False),  # neither
    # only one restricted -> the other is free
    ("0 0 1 * *", "2026-12-01 13:00", False),
    ("0 0 * * mon", "2026-12-07 00:00", True),
]
for expr, when, want in cron_cases:
    got = Cron(expr).matches(at(when))
    check(got == want, f"cron {expr!r} @ {when} -> {want}")

for expr in ["* * * *", "* * * * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "* * 32 * *",
             "* * * 0 *", "* * * 13 *", "* * * * 8", "a * * * *", "*/0 * * * *", "*/x * * * *",
             "", "   ", "* * * foo *", "* * * * sun-mon-x", "-5 * * * *", "22-2 * * * *",
             "* * * * 7-0", "1-2-3 * * * *"]:
    raises(lambda e=expr: Cron(e), ScheduleError, f"cron rejects {expr!r}")

check(Cron("*/15 * * * *").matches(at("2026-12-16 09:15")) and not Cron("*/15 * * * *").matches(at("2026-12-16 09:14")),
      "cron granularity is the minute (seconds ignored)")

section("once_at parsing")
check(parse_once("2026-12-31 17:30", TZ).strftime("%Y-%m-%d %H:%M %z") == "2026-12-31 17:30 +0800",
      "once_at plain form uses the plugin timezone")
check(parse_once("2026-12-31 17:30:15", TZ).strftime("%H:%M:%S") == "17:30:15", "once_at accepts seconds")
check(parse_once("2026-12-31T17:30", TZ).strftime("%Y-%m-%d %H:%M") == "2026-12-31 17:30", "once_at accepts ISO T form")
check(parse_once("2026-12-31T17:30:00+08:00", TZ).strftime("%Y-%m-%d %H:%M %z") == "2026-12-31 17:30 +0800",
      "once_at honours an explicit offset")
check(parse_once("2026-12-31T16:30:00Z", TZ).strftime("%Y-%m-%d %H:%M %z") == "2027-01-01 00:30 +0800",
      "once_at honours Z and converts")
check(minute_key(parse_once("2026-12-31 17:30", TZ)) == minute_key(parse_once("2026-12-31T09:30:00Z", TZ)),
      "minute_key is the same instant across zones")
for value in ["", "tomorrow", "2026-13-40 17:30", "2026-12-31", "2026-12-31 25:00", "2026/12/31 17:30"]:
    raises(lambda v=value: parse_once(v, TZ), ScheduleError, f"once_at rejects {value!r}")

section("timezone")
named = load_timezone("Asia/Shanghai")
check(named.utcoffset(datetime(2026, 1, 1)) == timedelta(hours=8), "Asia/Shanghai is UTC+8")
check(timezone_name(named) == "Asia/Shanghai", "named zone has a display name")
check(load_timezone("UTC").utcoffset(datetime(2026, 6, 1)) == timedelta(0), "UTC loads")
check(load_timezone("").utcoffset(datetime(2026, 1, 1)) is not None, "empty timezone -> machine local")
check(load_timezone(None).utcoffset(datetime(2026, 1, 1)) is not None, "None timezone -> machine local")
check(load_timezone("Local").utcoffset(datetime(2026, 1, 1)) is not None, "'Local' -> machine local")
raises(lambda: load_timezone("Mars/Olympus"), ScheduleError, "unknown timezone rejected")
raises(lambda: load_timezone(42), ScheduleError, "non-string timezone rejected")
try:
    load_timezone("Europe/Berlin")
    check(True, "Europe/Berlin loads (tz database present)")
except ScheduleError:
    check(True, "Europe/Berlin unavailable without tz data (documented fallback)")

section("rule compilation")
good, errors = compile_rules([rule(cron="0 9 * * *"), rule(id="r2", name="Rule 2", once_at="2026-12-31 17:30")], TZ)
check(len(good) == 2 and errors == [], "two valid rules compile")
check(good[0].key == "r1" and good[1].key == "r2", "rule keys come from id")
_, errs = compile_rules([rule(cron="0 9 * * *"), rule(name="Rule 1", cron="0 9 * * *")], TZ)
check(len(errs) == 1 and "duplicate" in errs[0], "duplicate id/name rejected")
_, errs = compile_rules([rule(cron="0 9 * * *", once_at="2026-12-31 17:30")], TZ)
check(len(errs) == 1 and "not both" in errs[0], "cron and once_at together rejected")
_, errs = compile_rules([rule()], TZ)
check(len(errs) == 1 and "needs a cron" in errs[0], "neither cron nor once_at rejected")
_, errs = compile_rules([rule(cron="bad")], TZ)
check(len(errs) == 1 and "cron" in errs[0].lower(), "bad cron expression rejected")
_, errs = compile_rules([rule(session_id="", cron="0 9 * * *")], TZ)
check(len(errs) == 1 and "session_id" in errs[0], "empty session_id rejected")
_, errs = compile_rules([rule(message="", cron="0 9 * * *")], TZ)
check(len(errs) == 1 and "message" in errs[0], "empty message rejected")
_, errs = compile_rules([rule(enabled="yes", cron="0 9 * * *")], TZ)
check(len(errs) == 1 and "enabled" in errs[0], "non-boolean enabled rejected")
_, errs = compile_rules(["not an object"], TZ)
check(len(errs) == 1, "non-object schedule rejected")
_, errs = compile_rules("nope", TZ)
check(len(errs) == 1 and "list" in errs[0], "non-list schedules rejected")
check(compile_rules(None, TZ) == ([], []), "no schedules is fine")
mixed, errs = compile_rules([rule(cron="bad"), rule(id="r2", cron="0 9 * * *")], TZ)
check(len(mixed) == 1 and len(errs) == 1, "an invalid rule does not hide the valid one")
no_id, _ = compile_rules([{"name": "Only name", "session_id": "s", "message": "m", "cron": "* * * * *"}], TZ)
check(no_id[0].key == "Only name", "rule key falls back to name")
disabled, _ = compile_rules([rule(enabled=False, cron="* * * * *")], TZ)
check(disabled[0].enabled is False, "enabled=False is kept")
check(compile_rules([rule(cron="0 9 * * *")], TZ)[0][0].enabled is True, "enabled defaults to true")

section("fired state persistence")
with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp) / "fired_state.json"
    state = FiredState(path)
    check(not state.has("r1", "202612160900"), "nothing fired initially")
    state.add("r1", "202612160900", at("2026-12-16 09:00"))
    check(state.has("r1", "202612160900"), "entry present after add")
    check(not state.has("r1", "202612160901"), "another minute is not covered")
    check(not state.has("r2", "202612160900"), "another rule is not covered")
    reloaded = FiredState(path)
    check(reloaded.has("r1", "202612160900"), "entry survives a reload from disk")
    big = FiredState(Path(tmp) / "big.json")
    plugin_module.FIRED_KEEP = 50
    for i in range(120):
        big.add("r", f"m{i:04d}", at("2026-12-16 09:00") + timedelta(minutes=i))
    check(len(big) == 50, "fired state is bounded to FIRED_KEEP")
    check(not big.has("r", "m0000") and big.has("r", "m0119"), "oldest entries are dropped, newest kept")
    plugin_module.FIRED_KEEP = 2000
    (Path(tmp) / "broken.json").write_text("{not json", encoding="utf-8")
    check(len(FiredState(Path(tmp) / "broken.json")) == 0, "unreadable state file is ignored")

section("ticker: send, label, ui, dedup across restart, no catch-up, isolation")


async def ticker_tests() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        # Two rules, one matches now; sent with the right label and content.
        ctx = FakeContext({"timezone": "Asia/Shanghai", "schedules": [
            rule(cron="0 9 * * *"),
            {"id": "r2", "name": "Rule 2", "session_id": "s2", "message": "second", "cron": "30 9 * * *"},
        ]}, Path(tmp))
        plugin = new_plugin(ctx)
        await plugin._tick(ctx, at("2026-12-16 09:00"))
        check(ctx.sessions.sent == [("s1", "hello", "scheduler:r1")], "matching rule sends its message with a label")
        check(len(ctx.sessions.sent) == 1, "a rule due at another time does not fire")
        check(ctx.last_ui["status"] == "idle" and "2 active" in ctx.last_ui["message"],
              "ui (outside the service) shows the active count")
        check(any(s["title"] == "Rule 1" for s in ctx.last_ui["sections"]), "ui lists each rule")
        check(any(s["title"] == "Recent" for s in ctx.last_ui["sections"]), "ui shows recent deliveries")
        check(ctx.ui.updates[-1]["sections"][-1]["message"].endswith("Rule 1 sent"), "recent line names the rule")

        # Same minute again (restart, or the ticker woke twice): not resent.
        await plugin._tick(ctx, at("2026-12-16 09:00:30"))
        check(len(ctx.sessions.sent) == 1, "same rule, same minute: not resent in-process")

        # Simulate a service restart: a fresh plugin reading the same data dir.
        restarted = new_plugin(ctx)
        await restarted._tick(ctx, at("2026-12-16 09:00"))
        check(len(ctx.sessions.sent) == 1, "same rule, same minute: not resent after a restart")
        check((Path(tmp) / "fired_state.json").exists(), "fired state is persisted to data_dir")

        # Next minute that matches: fires again.
        await restarted._tick(ctx, at("2026-12-16 09:30"))
        check([s[0] for s in ctx.sessions.sent] == ["s1", "s2"], "a second rule fires at its own minute")
        check(ctx.sessions.sent[1][2] == "scheduler:r2", "second rule uses its own key in the label")

    with tempfile.TemporaryDirectory() as tmp:
        # once_at in the past: never fires; at its minute: fires once.
        ctx = FakeContext({"timezone": "Asia/Shanghai", "schedules": [
            {"id": "past", "session_id": "s", "message": "old", "once_at": "2026-12-15 17:30"},
            {"id": "due", "session_id": "s", "message": "now", "once_at": "2026-12-16 17:30"},
        ]}, Path(tmp))
        plugin = new_plugin(ctx)
        await plugin._tick(ctx, at("2026-12-16 17:30"))
        check([s[1] for s in ctx.sessions.sent] == ["now"], "a once_at in the past is not caught up")
        await plugin._tick(ctx, at("2026-12-16 17:31"))
        check([s[1] for s in ctx.sessions.sent] == ["now"], "a once_at fires only at its minute")

    with tempfile.TemporaryDirectory() as tmp:
        # No catch-up for a downtime gap: a cron rule that was due at 09:00 does
        # not fire when the ticker first runs at 09:07.
        ctx = FakeContext({"timezone": "Asia/Shanghai", "schedules": [rule(cron="0 9 * * *")]}, Path(tmp))
        plugin = new_plugin(ctx)
        await plugin._tick(ctx, at("2026-12-16 09:07"))
        check(ctx.sessions.sent == [], "a minute missed while stopped is not replayed")

    with tempfile.TemporaryDirectory() as tmp:
        # Isolation: one target closed (KeyError), one bad rule, one good rule.
        ctx = FakeContext({"timezone": "Asia/Shanghai", "schedules": [
            rule(cron="0 9 * * *"),                                  # -> s1, closed
            {"id": "bad", "session_id": "s", "message": "m", "cron": "nope"},
            {"id": "good", "session_id": "s3", "message": "fine", "cron": "0 9 * * *"},
        ]}, Path(tmp))
        ctx.sessions.fail_for["s1"] = KeyError("s1")
        plugin = new_plugin(ctx)
        await plugin._tick(ctx, at("2026-12-16 09:00"))
        check([s[1] for s in ctx.sessions.sent] == ["fine"], "a failing rule does not stop the others")
        check(any(l[0] == "error" and "Rule 1" in l[1] for l in ctx.log.lines), "the failure is logged as error")
        check(any(l[0] == "warning" and "bad" in l[1] for l in ctx.log.lines), "the bad rule is logged as warning")
        check(ctx.last_ui["status"] == "error", "ui reflects the failure")
        check(any(s["status"] == "error" for s in ctx.last_ui["sections"]), "ui lists the invalid rule")
        # The ticker keeps going and the good rule still fires next day.
        await plugin._tick(ctx, at("2026-12-17 09:00"))
        check([s[1] for s in ctx.sessions.sent] == ["fine", "fine"], "the ticker keeps running after a failure")
        # A failing rule is not recorded as fired, so it retries if the minute is re-evaluated.
        check(not plugin._fired.has("r1", minute_key(at("2026-12-16 09:00"))), "a failed send is not marked fired")

    with tempfile.TemporaryDirectory() as tmp:
        # A closed session (KeyError) is reported by name, and an unexpected
        # exception type is reported too.
        ctx = FakeContext({"timezone": "Asia/Shanghai", "schedules": [
            {"id": "gone", "session_id": "closed", "message": "m", "cron": "* * * * *"},
        ]}, Path(tmp))
        ctx.sessions.fail_for["closed"] = KeyError("closed")
        plugin = new_plugin(ctx)
        await plugin._tick(ctx, at("2026-12-16 09:00"))
        check(any("does not exist" in l[1] for l in ctx.log.lines), "KeyError is explained as a missing session")
        ctx2 = FakeContext({"timezone": "Asia/Shanghai", "schedules": [
            {"id": "boom", "session_id": "x", "message": "m", "cron": "* * * * *"},
        ]}, Path(tmp))
        ctx2.sessions.fail_for["x"] = RuntimeError("db down")
        await new_plugin(ctx2)._tick(ctx2, at("2026-12-16 09:00"))
        check(any("RuntimeError" in l[1] for l in ctx2.log.lines), "other exceptions are logged with their type")

    with tempfile.TemporaryDirectory() as tmp:
        # Invalid timezone: nothing fires, one clear error, nothing raised.
        ctx = FakeContext({"timezone": "Mars/Olympus", "schedules": [rule(cron="* * * * *")]}, Path(tmp))
        plugin = new_plugin(ctx)
        await plugin._tick(ctx, at("2026-12-16 09:00"))
        check(ctx.sessions.sent == [], "an invalid timezone fires nothing")
        check(ctx.last_ui["status"] == "error" and "Mars/Olympus" in ctx.last_ui["message"],
              "the invalid timezone is shown on the card")

    with tempfile.TemporaryDirectory() as tmp:
        # Disabled rule: kept, listed, never fires.
        ctx = FakeContext({"timezone": "Asia/Shanghai", "schedules": [rule(enabled=False, cron="* * * * *")]}, Path(tmp))
        plugin = new_plugin(ctx)
        await plugin._tick(ctx, at("2026-12-16 09:00"))
        check(ctx.sessions.sent == [], "a disabled rule never fires")
        check(any(s["status"] == "idle" and s["title"] == "Rule 1" for s in ctx.last_ui["sections"]),
              "a disabled rule is still listed")

    with tempfile.TemporaryDirectory() as tmp:
        # The real service: ticker() runs until cancelled. asyncio.sleep is
        # patched so the loop spins fast; the clock is the real one, and the
        # cron "* * * * *" matches whatever minute it is.
        ctx = FakeContext({"timezone": "Asia/Shanghai", "schedules": [rule(cron="* * * * *")]}, Path(tmp))
        plugin = new_plugin(ctx)
        real_sleep = asyncio.sleep
        sleeps = 0

        async def quick_sleep(seconds: float) -> None:
            nonlocal sleeps
            sleeps += 1
            await real_sleep(0.01)

        async def stop_soon() -> None:
            await real_sleep(0.3)

        plugin_module.asyncio.sleep = quick_sleep
        try:
            task = asyncio.create_task(plugin.ticker(ctx))
            stopper = asyncio.create_task(stop_soon())
            await stopper
            check(plugin._running is True, "ticker sets its running flag")
            check(ctx.last_ui["status"] == "ok", "the ticker service marks itself running on the card")
            check("checked " in ctx.last_ui["message"], "the card shows the last check time")
            check(len(ctx.sessions.sent) >= 1, "the ticker service sends at a matching minute")
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            check(plugin._running is False, "ticker clears its running flag on cancel")
            check(sleeps >= 1, "ticker sleeps between checks")
        finally:
            plugin_module.asyncio.sleep = real_sleep


section("ticker service end to end")
asyncio.run(ticker_tests())

section("sleep alignment")
check(0 < _sleep_until_next_minute(at("2026-12-16 09:00:30")) <= 31, "sleeps to the next minute boundary")
check(_sleep_until_next_minute(at("2026-12-16 09:00:59")) <= 2, "almost-boundary sleeps about a second")
check(_sleep_until_next_minute(at("2026-12-16 09:00:00")) <= 61, "whole minute sleeps about sixty seconds")

print()
if failures:
    print(f"{failures} scheduler check(s) failed.")
    sys.exit(1)
print("ALL SCHEDULER CHECKS PASSED")
