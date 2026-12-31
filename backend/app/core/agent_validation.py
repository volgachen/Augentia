"""Validation shared by the agent routes and the agent-file loader.

One set of rules for an agent template's tool names, wire format and config
bag, whoever is asking: PUT /agents (which turns a failure into a 400) and
app.core.agent_files (which turns it into an AgentFileError for a template
that lives in a file). Every check raises ValueError with the text the
client should read; the callers decide the status code.
"""
from __future__ import annotations

import app.adapters.tools  # noqa: F401 — triggers tool registration
from app.adapters.model_params import resolve_model_params, validate_api_format
from app.adapters.tools.permissions import validate_tool_permissions_config
from app.adapters.tools.registry import is_plugin_tool_name, list_available
from app.core.session_config_validation import validate_tool_limit_exempt_tools
from app.plugins import session_settings
from app.plugins.host import get_plugin_host


def validate_api_format_or_raise(value, key: str = "openai_api_format") -> None:
    validate_api_format(value, key, nullable=False)


def validate_tools(names: list[str]) -> None:
    """Every name is a registered tool, or a plugin tool ("<id>__<name>"):
    those may be listed while their plugin is disabled or not installed,
    and the session then starts without them."""
    available = list_available()
    unknown = [n for n in names if n not in available and not is_plugin_tool_name(n)]
    if unknown:
        raise ValueError(f"Unknown tools: {unknown}. Available: {available}")


def validate_config(config: dict, old_plugins: dict | None = None) -> None:
    """The config bag of an agent template, checked as strictly as a save.
    Mutates `config["plugins"]` the same way the route did (prepared for
    write), so a template built from a file carries the same prepared
    value one saved through the API would."""
    # Only the CAgent engine is left; the key may still be written as "cagent".
    if config.get("engine", "cagent") != "cagent":
        raise ValueError('config.engine: the legacy engine has been removed; omit the key or use "cagent"')
    approvals = config.get("tool_approvals", {})
    if not isinstance(approvals, dict):
        raise ValueError("config.tool_approvals must be an object mapping tool name -> bool")
    validate_tools(list(approvals.keys()))
    bad = [k for k, v in approvals.items() if not isinstance(v, bool)]
    if bad:
        raise ValueError(f"config.tool_approvals values must be booleans; got non-bool for: {bad}")
    if "plugins" in config:
        # Defaults copied into each new session of this agent; checked like a
        # session's plugins section (unknown / not installed plugins pass).
        try:
            config["plugins"] = session_settings.prepare_for_write(
                get_plugin_host(), config["plugins"], old_plugins)
        except session_settings.SessionPluginsError as e:
            raise ValueError(f"invalid plugin config: {e.errors}") from e
    validate_tool_permissions_config(config.get("tool_permissions"))
    # model_params / compression_model_params: same check the engines run
    # at session start, surfaced when the agent is saved, not at first use.
    resolve_model_params(config)
    # Summarizer wire format; unset follows the session's format.
    validate_api_format(config.get("compression_api_format"), "config.compression_api_format")
    # Tools that keep running once tool_limit_at is reached (a list of
    # names; a bare string would be read as a substring test by CAgent).
    validate_tool_limit_exempt_tools(config.get("tool_limit_exempt_tools"))


def validate_template_fields(tool_names: list[str], config: dict,
                             openai_api_format, *, old_plugins: dict | None = None) -> None:
    """All three checks for a whole template, in the order the route ran them."""
    validate_tools(tool_names)
    validate_config(config, old_plugins)
    if openai_api_format is not None:
        validate_api_format_or_raise(openai_api_format)
