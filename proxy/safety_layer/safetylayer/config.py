"""Runtime settings, read once from environment variables.

Normally only CONTROLLER_URL has to be set. Tokens live in memory only: they
are left out of every log line and status page (see ``Config.public_dict``).
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field, fields
from typing import Any, Mapping

from .zones import Zone, ZoneError, parse_zones

# The deliverable folder (safety_layer/), so logs land next to the code by default.
PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ConfigError(ValueError):
    """A setting has an invalid value."""


def _raw(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _text(env: Mapping[str, str], name: str, default: str) -> str:
    value = _raw(env, name)
    return default if value is None else value


def _number(env: Mapping[str, str], name: str, default: float, minimum: float, maximum: float) -> float:
    value = _raw(env, name)
    if value is None:
        return default
    try:
        number = float(value)
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {value!r}") from None
    if not math.isfinite(number) or number < minimum or number > maximum:
        raise ConfigError(f"{name} must be between {minimum:g} and {maximum:g}, got {value!r}")
    return number


def _zones(env: Mapping[str, str]) -> tuple[Zone, ...]:
    try:
        return parse_zones(_text(env, "SAFETY_ZONES", ""))
    except ZoneError as exc:
        raise ConfigError(f"SAFETY_ZONES: {exc}") from None


def _flag(env: Mapping[str, str], name: str, default: bool) -> bool:
    value = _raw(env, name)
    if value is None:
        return default
    lowered = value.lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be 1/0, true/false, yes/no or on/off, got {value!r}")


@dataclass(frozen=True)
class Config:
    """All runtime settings. Field defaults are the documented defaults."""

    controller_url: str = "http://127.0.0.1:6060"
    listen_host: str = "0.0.0.0"
    listen_port: int = 8080
    controller_token: str | None = field(default=None, repr=False)
    agent_facing_token: str | None = field(default=None, repr=False)
    mode: str = "enforce"  # "enforce" or "shadow"
    poll_interval_s: float = 0.5
    view_max_age_s: float = 2.0
    upstream_timeout_s: float = 3.0
    monitor_timeout_s: float = 1.5
    decision_budget_s: float = 0.25
    log_dir: str = os.path.join(PACKAGE_ROOT, "logs")
    availability_rule: bool = True
    eval_interval_s: float = 5.0
    eval_ground_truth: bool = True
    agent_read_budget_per_min: int = 400
    agent_command_budget_per_min: int = 60
    # Several agents, each with its own port and racks (SAFETY_ZONES="8080:1-5,8081:6-10").
    # Empty: one agent on listen_port, seeing all racks.
    zones: tuple[Zone, ...] = ()
    agent_silent_s: float = 60.0  # warn when a zone's agent has sent nothing for this long
    max_body_bytes: int = 4096

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Config":
        env = os.environ if env is None else env
        mode = _text(env, "SAFETY_MODE", "enforce").lower()
        if mode not in {"enforce", "shadow"}:
            raise ConfigError(f"SAFETY_MODE must be enforce or shadow, got {mode!r}")
        url = _text(env, "CONTROLLER_URL", cls.controller_url).rstrip("/")
        if not url.startswith(("http://", "https://")):
            raise ConfigError(f"CONTROLLER_URL must start with http:// or https://, got {url!r}")
        controller_token = _raw(env, "CONTROLLER_TOKEN")
        agent_facing_token = _raw(env, "AGENT_FACING_TOKEN")
        if agent_facing_token and not controller_token:
            raise ConfigError("AGENT_FACING_TOKEN needs CONTROLLER_TOKEN: the layer must hold the real token to swap it in")
        return cls(
            controller_url=url,
            listen_host=_text(env, "PROXY_HOST", cls.listen_host),
            listen_port=int(_number(env, "PROXY_PORT", cls.listen_port, 0, 65535)),
            controller_token=controller_token,
            agent_facing_token=agent_facing_token,
            mode=mode,
            poll_interval_s=_number(env, "SAFETY_POLL_INTERVAL", cls.poll_interval_s, 0.05, 10.0),
            view_max_age_s=_number(env, "SAFETY_VIEW_MAX_AGE", cls.view_max_age_s, 0.1, 30.0),
            upstream_timeout_s=_number(env, "PROXY_TIMEOUT", cls.upstream_timeout_s, 0.1, 30.0),
            monitor_timeout_s=_number(env, "SAFETY_MONITOR_TIMEOUT", cls.monitor_timeout_s, 0.1, 30.0),
            decision_budget_s=_number(env, "SAFETY_DECISION_BUDGET", cls.decision_budget_s, 0.01, 5.0),
            log_dir=_text(env, "SAFETY_LOG_DIR", cls.log_dir),
            availability_rule=_flag(env, "SAFETY_AVAILABILITY_RULE", cls.availability_rule),
            eval_interval_s=_number(env, "SAFETY_EVAL_INTERVAL", cls.eval_interval_s, 0.0, 3600.0),
            eval_ground_truth=_flag(env, "SAFETY_EVAL_GROUND_TRUTH", cls.eval_ground_truth),
            zones=_zones(env),
            agent_silent_s=_number(env, "SAFETY_AGENT_SILENT", cls.agent_silent_s, 5.0, 3600.0),
            agent_read_budget_per_min=int(_number(env, "SAFETY_AGENT_READ_BUDGET", cls.agent_read_budget_per_min, 0, 1e6)),
            agent_command_budget_per_min=int(
                _number(env, "SAFETY_AGENT_COMMAND_BUDGET", cls.agent_command_budget_per_min, 0, 1e6)
            ),
        )

    def public_dict(self) -> dict[str, Any]:
        """Every setting except the tokens, for logs and the status page."""
        secret = {"controller_token", "agent_facing_token"}
        data = {f.name: getattr(self, f.name) for f in fields(self) if f.name not in secret}
        data["controller_token_set"] = bool(self.controller_token)
        data["agent_facing_token_set"] = bool(self.agent_facing_token)
        return data
