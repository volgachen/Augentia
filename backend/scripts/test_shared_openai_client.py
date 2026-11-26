"""Regression test: AsyncOpenAI clients are process-wide, not per session.

Before the fix every session built its own AsyncOpenAI — and with it an httpx
connection pool — and never closed it. A gateway that had started ~4,900 fork
sessions held ~4,900 idle sockets, 1,444 of them stuck in CLOSE_WAIT because
nothing ever closed the client. The client is now cached per (base_url,
api_key) and closed once, at application shutdown.

Covers: cache identity and key separation, one client per endpoint across
sessions, stop() releasing the reference without closing the shared client,
web_fetch using the same client instead of building its own, and a source scan
that no module outside openai_client.py constructs an AsyncOpenAI.

No network: every client points at 127.0.0.1:9, which is never contacted.

Run from backend/:  python scripts/test_shared_openai_client.py
"""
import asyncio
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import _common  # noqa: F401 — sets sys.path + logging

from app.adapters.cagent_adapter import CAgentAdapter
from app.adapters.openai_client import (
    cached_client_count, close_shared_clients, get_shared_client,
)
from app.adapters.tools import web_fetch

from _common import fail, info, ok, section

ENDPOINT = "http://127.0.0.1:9/v1"  # nothing listens here; never dialled
OTHER_ENDPOINT = "http://127.0.0.1:9/other"
KEY = "test-key"


async def test_cache_identity() -> bool:
    section("one client per (base_url, api_key)")
    first = get_shared_client(ENDPOINT, KEY)
    second = get_shared_client(ENDPOINT, KEY)
    if first is second:
        ok("same endpoint + key returns the same client")
        return True
    fail(f"same endpoint + key returned two clients ({id(first)} vs {id(second)})")
    return False


async def test_cache_keys() -> bool:
    section("the cache key separates endpoints")
    base = get_shared_client(ENDPOINT, KEY)
    checks = [
        ("different base_url -> different client",
         get_shared_client(OTHER_ENDPOINT, KEY) is not base),
        ("different api_key -> different client",
         get_shared_client(ENDPOINT, "another-key") is not base),
        ("unset base_url normalises to \"\" (env default client)",
         get_shared_client(None, KEY) is get_shared_client("", KEY)),
        ("unset and set base_url are separate clients",
         get_shared_client(None, KEY) is not base),
    ]
    passed = True
    for label, condition in checks:
        if condition:
            ok(label)
        else:
            fail(label)
            passed = False
    return passed


async def _started_adapter(base_url: str = ENDPOINT) -> CAgentAdapter:
    """A started adapter with no tools and a scripted model (no network)."""
    async def model(*, messages, tools, tool_choice=None):
        return {"content": "unused"}

    adapter = CAgentAdapter(
        db=None,
        tool_names=[],
        model="test-model",
        base_url=base_url,
        api_key=KEY,
        session_id="test-session",
        working_dir=str(Path.cwd()),
        model_callable=model,
    )
    await adapter.start("You are a test agent.")
    return adapter


async def test_sessions_share_one_client() -> bool:
    section("sessions share a client instead of building pools")
    get_shared_client(ENDPOINT, KEY)
    before = cached_client_count()
    first = await _started_adapter()
    second = await _started_adapter()
    try:
        shared = get_shared_client(ENDPOINT, KEY)
        if first._client is shared and second._client is shared:
            ok("two sessions on one endpoint use one client")
        else:
            fail("session adapters still hold their own client")
            return False
        after = cached_client_count()
        if after == before:
            ok(f"starting sessions added no client (still {after})")
            return True
        fail(f"starting sessions added clients: {before} -> {after}")
        return False
    finally:
        await first.stop()
        await second.stop()


async def test_stop_does_not_close_shared_client() -> bool:
    section("stop() releases the reference, never closes the client")
    first = await _started_adapter()
    second = await _started_adapter()
    shared = get_shared_client(ENDPOINT, KEY)
    await first.stop()
    try:
        if first._client is None:
            ok("stop() drops the session's reference")
        else:
            fail("stop() left self._client set")
            return False
        if shared.is_closed():
            fail("stop() closed the shared client — every other session would break")
            return False
        ok("the shared client survives a session stopping")
        if second._client is shared and not second._client.is_closed():
            ok("a concurrent session still has a live client")
            return True
        fail("the concurrent session's client is gone")
        return False
    finally:
        await second.stop()


async def test_web_fetch_uses_shared_client() -> bool:
    section("web_fetch summarises on the shared client")
    if hasattr(web_fetch, "AsyncOpenAI"):
        fail("web_fetch still imports AsyncOpenAI and can build its own client")
        return False
    ok("web_fetch no longer imports AsyncOpenAI")

    calls = []

    class _Completions:
        async def create(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="summary text"))],
            )

    fake = SimpleNamespace(chat=SimpleNamespace(completions=_Completions()))
    seen = []

    def fake_getter(base_url=None, api_key=None):
        seen.append((base_url, api_key))
        return fake

    original = web_fetch.get_shared_client
    web_fetch.get_shared_client = fake_getter
    try:
        summary = await web_fetch._summarize("fetched page text", "the user's request")
    finally:
        web_fetch.get_shared_client = original

    if summary != "summary text":
        fail(f"summary came back as {summary!r}")
        return False
    ok("summary text comes from the model response")
    if not seen:
        fail("_summarize never asked for a shared client")
        return False
    if calls and "fetched page text" in calls[0]["messages"][0]["content"]:
        ok("the summary prompt carries the fetched text")
        return True
    fail("the summary request did not include the fetched text")
    return False


async def test_no_stray_clients() -> bool:
    section("no module outside openai_client.py builds an AsyncOpenAI")
    app_dir = Path(web_fetch.__file__).resolve().parents[2]
    pattern = re.compile(r"\bAsyncOpenAI\s*\(")
    offenders = []
    for path in app_dir.rglob("*.py"):
        if path.name == "openai_client.py":
            continue
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for lineno, line in enumerate(source.splitlines(), start=1):
            if pattern.search(line) and not line.lstrip().startswith("#"):
                offenders.append(f"{path.relative_to(app_dir)}:{lineno}: {line.strip()}")
    if not offenders:
        ok("only app/adapters/openai_client.py constructs AsyncOpenAI")
        return True
    for offender in offenders:
        info(offender)
    fail(f"{len(offenders)} place(s) still construct their own client")
    return False


async def test_close_shared_clients() -> bool:
    section("shutdown closes every cached client")
    client = get_shared_client(ENDPOINT, KEY)
    before = cached_client_count()
    await close_shared_clients()
    try:
        if client.is_closed():
            ok("close_shared_clients() closed the cached client")
        else:
            fail("cached client is still open after close_shared_clients()")
            return False
        if cached_client_count() == 0:
            ok(f"cache emptied (was {before})")
            return True
        fail(f"cache still holds {cached_client_count()} client(s)")
        return False
    finally:
        # Leave no closed client behind for a later call to pick up.
        await close_shared_clients()


def test_new_loop_gets_a_new_client() -> bool:
    """A client is bound to the loop that built it; a new loop starts clean."""
    section("a client is not reused across event loops")

    async def grab():
        return get_shared_client(ENDPOINT, KEY)

    first = asyncio.run(grab())
    second = asyncio.run(grab())
    try:
        if first is not second:
            ok("a new event loop gets a new client")
        else:
            fail("a client bound to a dead loop was handed out again")
            return False
        if cached_client_count() == 1:
            ok("the stale client was replaced, not accumulated")
            return True
        fail(f"cache holds {cached_client_count()} clients after a loop switch")
        return False
    finally:
        asyncio.run(close_shared_clients())


async def _async_suite() -> list[bool]:
    return [
        await test_cache_identity(),
        await test_cache_keys(),
        await test_sessions_share_one_client(),
        await test_stop_does_not_close_shared_client(),
        await test_web_fetch_uses_shared_client(),
        await test_no_stray_clients(),
        await test_close_shared_clients(),
    ]


def main() -> int:
    results = asyncio.run(_async_suite())
    results.append(test_new_loop_gets_a_new_client())
    if all(results):
        ok("ALL SHARED CLIENT TESTS PASSED")
        return 0
    fail("SOME SHARED CLIENT TESTS FAILED")
    return 1


if __name__ == "__main__":
    sys.exit(main())
