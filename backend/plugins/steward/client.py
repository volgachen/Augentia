"""Talk to one or more Augentia backends over their REST API.

The plugin never touches another instance's database: every read and write is
an HTTP call to ``<base_url>/api/v1/...``, the same endpoints the built-in
``session_send`` / ``session_get`` / ``session_last_messages`` tools use. That
is what makes it work across several ``base_url`` values, and why a target
instance only needs to be reachable.

Endpoints come from the plugin's global config::

    {"endpoints": [{"name": "local", "base_url": "http://localhost:12598",
                    "token": ""}],
     "default_endpoint": "local",
     "timeout_seconds": 20}

A token is sent as ``Authorization: Bearer <token>``; leave it empty when the
target runs with authentication off, or set ``AUGENTIA_STEWARD_TOKEN_<NAME>``
(uppercased name, non-alphanumerics replaced by ``_``) to keep it out of the
settings file.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

DEFAULT_BASE_URL = "http://localhost:12598"
DEFAULT_TIMEOUT = 20.0
MAX_TIMEOUT = 120.0
# The gateway's own address, used when no endpoint is configured at all.
_ENV_TOKEN_PREFIX = "AUGENTIA_STEWARD_TOKEN_"
_URL_RE = re.compile(r"^https?://", re.IGNORECASE)


class ApiError(Exception):
    """A call failed; the message is already suitable for the model."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Endpoint:
    name: str
    base_url: str
    token: str | None = None
    configured: bool = True

    @property
    def label(self) -> str:
        return f"{self.name} ({self.base_url})"


def _normalize(url: str) -> str:
    return url.strip().rstrip("/")


def _env_token(name: str) -> str | None:
    key = _ENV_TOKEN_PREFIX + re.sub(r"[^A-Za-z0-9]+", "_", name).upper()
    value = os.getenv(key, "").strip()
    return value or None


def _local_default() -> str:
    return _normalize(os.getenv("GATEWAY_URL") or DEFAULT_BASE_URL)


def _local_token() -> str | None:
    """The backend's own internal token, for calling this instance with auth on."""
    try:
        from app.auth import internal_auth_headers

        header = internal_auth_headers().get("Authorization", "")
    except Exception:
        return None
    scheme, _, token = header.partition(" ")
    return token if scheme.lower() == "bearer" and token else None


def endpoints_from_config(config: dict[str, Any] | None) -> list[Endpoint]:
    raw = (config or {}).get("endpoints")
    endpoints: list[Endpoint] = []
    seen: set[str] = set()
    if isinstance(raw, list):
        for index, item in enumerate(raw, start=1):
            if not isinstance(item, dict):
                continue
            base_url = _normalize(str(item.get("base_url") or ""))
            if not base_url:
                continue
            name = str(item.get("name") or f"endpoint-{index}").strip() or f"endpoint-{index}"
            if name.lower() in seen:
                continue
            seen.add(name.lower())
            token = str(item.get("token") or "").strip() or _env_token(name)
            endpoints.append(Endpoint(name, base_url, token))
    if not endpoints:
        # Zero-config default: this backend, reached over its own gateway.
        endpoints.append(Endpoint("local", _local_default(), _local_token()))
    return endpoints


class Client:
    """One read/write session with one Augentia instance per call."""

    def __init__(self, endpoints: list[Endpoint], default: str | None,
                 timeout: float = DEFAULT_TIMEOUT) -> None:
        self.endpoints = endpoints
        self.default_name = default
        self.timeout = timeout

    @classmethod
    def from_config(cls, config: dict[str, Any] | None) -> "Client":
        config = config or {}
        endpoints = endpoints_from_config(config)
        default = str(config.get("default_endpoint") or "").strip() or None
        try:
            timeout = float(config.get("timeout_seconds") or DEFAULT_TIMEOUT)
        except (TypeError, ValueError):
            timeout = DEFAULT_TIMEOUT
        timeout = min(max(timeout, 1.0), MAX_TIMEOUT)
        return cls(endpoints, default, timeout)

    # ---- endpoints ----

    def by_name(self, name: str) -> Endpoint | None:
        low = name.strip().lower()
        return next((e for e in self.endpoints if e.name.lower() == low), None)

    def by_url(self, url: str) -> Endpoint | None:
        target = _normalize(url).lower()
        return next((e for e in self.endpoints if e.base_url.lower() == target), None)

    def default(self) -> Endpoint:
        if self.default_name:
            found = self.by_name(self.default_name)
            if found is not None:
                return found
        return self.endpoints[0]

    def resolve(self, endpoint: str | None = None, base_url: str | None = None) -> Endpoint:
        """The endpoint a call targets: a configured name, a URL, or the default.

        A URL that matches a configured endpoint keeps that endpoint's token.
        """
        if base_url:
            base_url = _normalize(base_url)
            if not _URL_RE.match(base_url):
                raise ApiError(
                    f"base_url must start with http:// or https:// (got {base_url!r}); "
                    f"to pick a configured endpoint, pass endpoint=<name>."
                )
            return self.by_url(base_url) or Endpoint(base_url, base_url)
        if endpoint:
            found = self.by_name(endpoint)
            if found is not None:
                return found
            if _URL_RE.match(_normalize(endpoint)):
                return self.resolve(base_url=endpoint)
            names = ", ".join(e.name for e in self.endpoints)
            raise ApiError(f"unknown endpoint {endpoint!r}; configured: {names}")
        return self.default()

    def describe(self) -> str:
        default = self.default()
        return "\n".join(
            f"- {e.name}: {e.base_url}"
            + (" (default)" if e.name == default.name else "")
            + ("" if e.token else " [no token]")
            for e in self.endpoints
        )

    # ---- HTTP ----

    def _headers(self, ep: Endpoint) -> dict[str, str]:
        headers = {"accept": "application/json"}
        if ep.token:
            headers["authorization"] = f"Bearer {ep.token}"
        return headers

    async def request(self, ep: Endpoint, method: str, path: str,
                      body: dict | None = None) -> Any:
        url = f"{ep.base_url}{path}"
        try:
            async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
                resp = await client.request(
                    method, url, headers=self._headers(ep),
                    json=body if body is not None else None,
                )
        except httpx.TimeoutException:
            raise ApiError(f"{ep.name}: timeout after {self.timeout:g}s on {method} {path}") from None
        except httpx.ConnectError:
            raise ApiError(
                f"{ep.name}: cannot connect to {ep.base_url}. Is Augentia running there?"
            ) from None
        except httpx.HTTPError as e:
            raise ApiError(f"{ep.name}: {type(e).__name__}: {e}") from None

        if resp.status_code == 401:
            raise ApiError(
                f"{ep.name}: unauthorized (401). Set that endpoint's token in the plugin's "
                f"global config, or AUGENTIA_STEWARD_TOKEN_<NAME>.", status=401)
        if resp.status_code >= 400:
            raise ApiError(
                f"{ep.name}: HTTP {resp.status_code} on {method} {path}: {_detail(resp)}",
                status=resp.status_code)
        if resp.status_code == 204 or not resp.content:
            return None
        try:
            return resp.json()
        except ValueError:
            raise ApiError(f"{ep.name}: non-JSON response from {method} {path}: {resp.text[:200]}") from None

    async def get(self, ep: Endpoint, path: str) -> Any:
        return await self.request(ep, "GET", path)

    async def post(self, ep: Endpoint, path: str, body: dict) -> Any:
        return await self.request(ep, "POST", path, body)

    async def delete(self, ep: Endpoint, path: str) -> Any:
        return await self.request(ep, "DELETE", path)

    # ---- higher-level reads ----

    async def sessions(self, ep: Endpoint) -> list[dict]:
        data = await self.get(ep, "/api/v1/sessions")
        return [s for s in data if isinstance(s, dict)] if isinstance(data, list) else []

    async def messages(self, ep: Endpoint, session_id: str) -> list[dict]:
        data = await self.get(ep, f"/api/v1/sessions/{quote(session_id, safe='')}/messages")
        return [m for m in data if isinstance(m, dict)] if isinstance(data, list) else []

    async def session(self, ep: Endpoint, session_id: str) -> dict:
        data = await self.get(ep, f"/api/v1/sessions/{quote(session_id, safe='')}")
        return data if isinstance(data, dict) else {}

    async def resolve_session_id(self, ep: Endpoint, session_id: str) -> str:
        """Turn an id, an id prefix or an exact title into a session id.

        Raises ApiError when nothing matches (404) or several do (409).
        """
        wanted = session_id.strip()
        if not wanted:
            raise ApiError("session_id must not be empty")
        rows = await self.sessions(ep)
        ids = [str(s.get("id") or "") for s in rows]
        if wanted in ids:
            return wanted
        low = wanted.lower()
        matches = [i for i in ids if i.lower().startswith(low)]
        if not matches:
            matches = [str(s.get("id")) for s in rows
                       if str(s.get("title") or "").strip().lower() == low]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise ApiError(
                f"{ep.name}: no session matching {session_id!r} "
                f"(it may be closed or deleted)", status=404)
        sample = ", ".join(
            f"{i} ({next((s.get('title') or '-' for s in rows if s.get('id') == i))})"
            for i in matches[:8])
        raise ApiError(
            f"{ep.name}: session id prefix {session_id!r} is ambiguous, "
            f"{len(matches)} matches: {sample}", status=409)

    async def messages_for(self, ep: Endpoint, session_id: str) -> tuple[str, list[dict]]:
        """(resolved session id, transcript); a prefix or title is resolved on 404."""
        try:
            return session_id, await self.messages(ep, session_id)
        except ApiError as e:
            if e.status != 404:
                raise
            resolved = await self.resolve_session_id(ep, session_id)
            return resolved, await self.messages(ep, resolved)


def _detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:300]
    if isinstance(body, dict) and body.get("detail") is not None:
        return str(body["detail"])[:300]
    return str(body)[:300]
