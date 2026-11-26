"""Process-wide AsyncOpenAI clients, one per (base_url, api_key).

Each AsyncOpenAI owns its own httpx connection pool. Building one per session —
every fork-dispatch branch included — meant one pool per session, so a gateway
that had started ~4,900 sessions sat on ~4,900 idle sockets, a large share of
them stuck in CLOSE_WAIT because nothing ever closed the client.

Sharing a client per endpoint decouples the socket count from the session
count. Concurrent requests are safe: the client holds no per-request state, and
the pool hands each call its own connection (up to max_connections, default
1000; beyond that a request waits on `pool` timeout instead of failing). At
rest the pool keeps at most max_keepalive_connections (default 100) sockets,
independent of how many sessions exist.

Ownership rule: callers never close the client they are handed. A session's
stop() drops its reference only — closing there would break every other
session mid-flight. `close_shared_clients()` runs once, at app shutdown.

A client is bound to the event loop that created it, so one cached against a
loop that is gone (tests that call asyncio.run repeatedly, a restarted loop) is
discarded rather than handed out again.
"""

from __future__ import annotations

import asyncio
import logging

from openai import AsyncOpenAI

logger = logging.getLogger("augentia.openai_client")

# (base_url, api_key) -> (client, event loop that built it)
_clients: dict[tuple[str, str], tuple[AsyncOpenAI, asyncio.AbstractEventLoop]] = {}


def _cache_key(base_url: str | None, api_key: str | None) -> tuple[str, str]:
    return (base_url or "", api_key or "")


def get_shared_client(
    base_url: str | None = None,
    api_key: str | None = None,
) -> AsyncOpenAI:
    """The client for this endpoint, created on first use.

    Must be called from a running event loop: AsyncOpenAI defers no I/O, but
    the pool it builds is tied to that loop.

    No lock: the constructor never awaits, so under asyncio the lookup and the
    insert below cannot interleave with another coroutine.
    """
    key = _cache_key(base_url, api_key)
    loop = asyncio.get_running_loop()
    entry = _clients.get(key)
    if entry is not None:
        client, owner = entry
        if owner is loop:
            return client
        logger.debug("discarding shared client bound to a different event loop")

    kwargs: dict = {}
    if base_url:
        kwargs["base_url"] = base_url
    if api_key:
        kwargs["api_key"] = api_key
    client = AsyncOpenAI(**kwargs)
    _clients[key] = (client, loop)
    return client


async def close_shared_clients() -> None:
    """Close every cached client; call once, after all sessions have stopped."""
    entries = list(_clients.values())
    _clients.clear()
    loop = asyncio.get_running_loop()
    for client, owner in entries:
        if owner is not loop and owner.is_closed():
            # Built on a loop that is already gone: its transports cannot be
            # closed from here. Dropping the reference is all that is left.
            continue
        try:
            await client.close()
        except Exception:
            logger.exception("closing a shared AsyncOpenAI client failed")


def cached_client_count() -> int:
    """How many clients are cached; for tests and diagnostics."""
    return len(_clients)
