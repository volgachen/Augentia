"""Validation for the runtime keys in a session's config.json (the Config tab).

A session's config is a free-form dict: the files it holds mix keys this app
writes (tool_permissions, tool_approvals, plugins, plugin bindings) with keys
a person edits by hand. Until this module only tool_permissions was checked;
the runtime keys — the ones build_adapter resolves against the agent
template — were never validated, so a typo or a wrong type surfaced as a
failure at session start, or silently did nothing.

check_session_config() is called on PUT /sessions/{id}/config. It checks the
runtime keys it knows and leaves every other key alone (plugins, plugin
bindings, tool_source, ... are validated where they are read). Unknown keys
are reported, not rejected: a plugin may keep its own data in config.json.

Precedence: a runtime key set in the session's config wins over the same key
on the agent (app.core.session_runtime._with_agent_keys). Null means "not
set" for thresholds and switches (the agent's value, if any, applies again);
for a string that must be non-empty, null clears the session's own value.
The exception is max_steps: a session config that sets it to null means "no
step limit", overriding the agent's value; to follow the agent, leave the key
out.
"""

from __future__ import annotations

from typing import Any

from app.adapters.model_params import validate_api_format, validate_model_params
from app.adapters.tools.permissions import validate_tool_permissions_config


class SessionConfigError(ValueError):
    """One or more problems in a session config; .errors lists them."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


# Keys build_adapter resolves from the session config (the agent template
# fills in the ones the session leaves out).
RUNTIME_KEYS = (
    "max_steps",
    "compression_token_threshold",
    "compression_turn_threshold",
    "turn_compression_tool_call_threshold",
    "summary_token_threshold",
    "summary_tiers",
    "turn_compression_instruction",
    "turn_compression_marker",
    "compression_instruction",
    "compression_model",
    "compression_api_format",
    "compression_send_tools",
    "model_params",
    "compression_model_params",
    "vision",
    "image_detail",
    "tool_image_limit",
    "tool_image_mode",
    "step_reminder_at",
    "step_reminder",
    "tool_limit_at",
    "tool_limit_message",
    "tool_limit_exempt_tools",
)

_NON_EMPTY_STRINGS = (
    "turn_compression_instruction",
    "compression_instruction",
    "compression_model",
    "step_reminder",
    "tool_limit_message",
)
_POSITIVE_INTS = ("step_reminder_at", "tool_limit_at")
# max_steps null means "no step limit" (it does not fall back to the agent's
# value: the session sets the key, and its value is null).
_NULLABLE_POSITIVE_INTS = (
    "max_steps",
    "compression_token_threshold",
    "compression_turn_threshold",
    "turn_compression_tool_call_threshold",
    "summary_token_threshold",
)
_BOOLS = ("vision", "compression_send_tools")
_IMAGE_DETAILS = ("low", "high", "auto")
_IMAGE_MODES = ("inline", "user_message")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_tool_limit_exempt_tools(value: Any, key: str = "config.tool_limit_exempt_tools") -> None:
    """Raise ValueError unless value is None, or a list of non-empty strings.

    None and an empty list both mean "no tool is exempt". A bare string is
    rejected on purpose: CAgent would read `"pass" in "pass_moderation"` as
    a substring test and exempt more than intended. Tool names are not
    checked against the registry: a name may belong to a plugin that is not
    loaded here (or registered later), and CAgent ignores names that match
    no tool.
    """
    if value is None:
        return
    if not isinstance(value, list):
        raise ValueError(f"{key} must be a list of tool names or null")
    for index, name in enumerate(value):
        if isinstance(name, bool) or not isinstance(name, str) or not name.strip():
            raise ValueError(f"{key}[{index}] must be a non-empty tool name")


def _check_summary_tiers(tiers: Any) -> list[str]:
    """Errors in config.summary_tiers: None, or a list of
    {kind, into?, token_threshold, instruction?} where kind is a non-empty
    string or a non-empty list of them (a joint threshold over those kinds),
    into a non-empty string (default: kind, or the last of a list), token_threshold
    a positive integer and instruction a string or null."""
    if tiers is None:
        return []
    if not isinstance(tiers, list):
        return ["config.summary_tiers must be a list or null"]
    errors: list[str] = []
    for index, tier in enumerate(tiers):
        where = f"config.summary_tiers[{index}]"
        if not isinstance(tier, dict):
            errors.append(f"{where} must be an object")
            continue
        kind = tier.get("kind")
        if isinstance(kind, list):
            if not kind:
                errors.append(f"{where}.kind must not be an empty list")
            elif any(not isinstance(k, str) or not k.strip() for k in kind):
                errors.append(f"{where}.kind must be a list of non-empty strings")
        elif not isinstance(kind, str) or not kind.strip():
            errors.append(f"{where}.kind must be a non-empty string or a list of them")
        into = tier.get("into")
        if into is not None and (not isinstance(into, str) or not into.strip()):
            errors.append(f"{where}.into must be a non-empty string or null")
        threshold = tier.get("token_threshold")
        if not _is_int(threshold) or threshold < 1:
            errors.append(f"{where}.token_threshold must be a positive integer")
        instruction = tier.get("instruction")
        if instruction is not None and not isinstance(instruction, str):
            errors.append(f"{where}.instruction must be a string or null")
        unknown = sorted(set(tier) - {"kind", "into", "token_threshold", "instruction"})
        if unknown:
            errors.append(f"{where} has unknown key(s) {unknown}")
    return errors


def check_session_config(config: Any) -> None:
    """Raise SessionConfigError when any known key is malformed.

    An absent or null key is fine everywhere: it means the session does not
    set it (the agent's value applies). For max_steps, null is a value of its
    own: no step limit.
    """
    if not isinstance(config, dict):
        raise SessionConfigError(["config must be an object"])
    errors: list[str] = []

    try:
        validate_tool_permissions_config(config.get("tool_permissions"))
    except ValueError as e:
        errors.append(str(e))

    approvals = config.get("tool_approvals")
    if approvals is not None:
        if not isinstance(approvals, dict):
            errors.append("config.tool_approvals must be an object")
        else:
            bad = [k for k, v in approvals.items() if not isinstance(k, str) or not isinstance(v, bool)]
            if bad:
                errors.append(
                    "config.tool_approvals values must be true or false "
                    f"(bad keys: {sorted(bad)})")

    for key in _NON_EMPTY_STRINGS:
        value = config.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            errors.append(f"config.{key} must be a non-empty string or null")

    marker = config.get("turn_compression_marker")
    if marker is not None and not isinstance(marker, str):
        errors.append("config.turn_compression_marker must be a string or null")

    for key in _POSITIVE_INTS:
        value = config.get(key)
        if value is not None and (not _is_int(value) or value < 1):
            errors.append(f"config.{key} must be a positive integer or null")

    try:
        validate_tool_limit_exempt_tools(config.get("tool_limit_exempt_tools"))
    except ValueError as e:
        errors.append(str(e))

    for key in _NULLABLE_POSITIVE_INTS:
        value = config.get(key)
        if value is not None and (not _is_int(value) or value < 1):
            errors.append(f"config.{key} must be a positive integer or null")

    for key in _BOOLS:
        value = config.get(key)
        if value is not None and not isinstance(value, bool):
            errors.append(f"config.{key} must be true or false or null")

    detail = config.get("image_detail")
    if detail is not None and detail not in _IMAGE_DETAILS:
        errors.append(f"config.image_detail must be one of {list(_IMAGE_DETAILS)} or null")

    mode = config.get("tool_image_mode")
    if mode is not None and mode not in _IMAGE_MODES:
        errors.append(f"config.tool_image_mode must be one of {list(_IMAGE_MODES)} or null")

    limit = config.get("tool_image_limit")
    if limit is not None and (not _is_int(limit) or limit < 0):
        errors.append("config.tool_image_limit must be a non-negative integer or null")

    try:
        validate_api_format(config.get("compression_api_format"), "config.compression_api_format")
    except ValueError as e:
        errors.append(str(e))

    errors.extend(_check_summary_tiers(config.get("summary_tiers")))

    for key in ("model_params", "compression_model_params"):
        if config.get(key) is None:
            continue
        try:
            validate_model_params(config.get(key), key)
        except ValueError as e:
            errors.append(str(e))

    if errors:
        raise SessionConfigError(errors)


def runtime_values(config: dict[str, Any]) -> dict[str, Any]:
    """The runtime keys this session sets itself (for the Config tab)."""
    return {k: config[k] for k in RUNTIME_KEYS if k in config}
