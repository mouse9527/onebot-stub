"""Target configuration: which runtimes to replay against and how to connect."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .scenario import load_file
from .util import parse_duration

_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")


class ConfigError(ValueError):
    pass


@dataclass
class TargetConfig:
    """One runtime under test.

    ``role: reverse`` -- the stub is the WebSocket *client* and dials ``url``
    (the runtime's bridge is the server; OneBot "reverse WS", NapCat's "WebSocket client").
    ``role: forward`` -- the stub is the WebSocket *server* on ``listen``
    (the runtime's bridge dials in; OneBot "forward WS").
    """

    name: str
    role: str  # "forward" | "reverse"
    url: str | None = None
    listen_host: str = "0.0.0.0"
    listen_port: int | None = None
    http_listen_host: str = "0.0.0.0"
    http_listen_port: int | None = None
    token: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    client_role: str = "Universal"
    origin: str | None = None  # fault: send an Origin header (dsh's IM suite answers 403)
    token_override: str | None = None  # fault: send this token instead of the configured one
    reconnect_initial: float = 1.0
    reconnect_max: float = 30.0
    notes: str = ""


def _hostport(value: Any, where: str) -> tuple[str, int]:
    if isinstance(value, int) and not isinstance(value, bool):
        return "0.0.0.0", value
    if not isinstance(value, str):
        raise ConfigError(f"{where}: expected 'host:port' or a port number")
    host, sep, port = value.rpartition(":")
    if not sep:
        host, port = "0.0.0.0", value
    try:
        return host or "0.0.0.0", int(port)
    except ValueError as exc:
        raise ConfigError(f"{where}: bad port in {value!r}") from exc


def parse_target(raw: dict, index: int = 0) -> TargetConfig:
    where = f"targets[{index}]"
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: must be a mapping")
    name = raw.get("name")
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ConfigError(f"{where}.name: required, letters / digits / _ . - only")
    role = raw.get("role")
    if role not in ("forward", "reverse"):
        raise ConfigError(f"{where}.role: must be 'forward' or 'reverse'")
    cfg = TargetConfig(name=name, role=role, notes=str(raw.get("notes", "")))
    if role == "reverse":
        url = raw.get("url")
        if not isinstance(url, str) or not url.startswith(("ws://", "wss://")):
            raise ConfigError(f"{where}.url: reverse targets need a ws:// or wss:// url")
        cfg.url = url
        if raw.get("http_listen") is not None:
            cfg.http_listen_host, cfg.http_listen_port = _hostport(raw["http_listen"], f"{where}.http_listen")
    else:
        if raw.get("listen") is None:
            raise ConfigError(f"{where}.listen: forward targets need 'host:port'")
        cfg.listen_host, cfg.listen_port = _hostport(raw["listen"], f"{where}.listen")

    token = raw.get("token")
    token_env = raw.get("token_env")
    if token is not None and token_env is not None:
        raise ConfigError(f"{where}: use token or token_env, not both")
    if token_env is not None:
        token = os.environ.get(str(token_env))
        if token is None:
            raise ConfigError(f"{where}.token_env: environment variable {token_env!r} is not set")
    cfg.token = str(token) if token not in (None, "") else None

    headers = raw.get("headers") or {}
    if not isinstance(headers, dict):
        raise ConfigError(f"{where}.headers: must be a mapping")
    cfg.headers = {str(k): str(v) for k, v in headers.items()}
    cfg.client_role = str(raw.get("client_role", "Universal"))
    cfg.origin = str(raw["origin"]) if raw.get("origin") else None
    cfg.token_override = str(raw["token_override"]) if raw.get("token_override") is not None else None

    reconnect = raw.get("reconnect") or {}
    if not isinstance(reconnect, dict):
        raise ConfigError(f"{where}.reconnect: must be a mapping")
    try:
        cfg.reconnect_initial = parse_duration(reconnect.get("initial", 1.0), field=f"{where}.reconnect.initial")
        cfg.reconnect_max = parse_duration(reconnect.get("max", 30.0), field=f"{where}.reconnect.max")
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    if cfg.reconnect_initial <= 0:
        cfg.reconnect_initial = 0.05
    cfg.reconnect_max = max(cfg.reconnect_max, cfg.reconnect_initial)
    return cfg


def parse_targets(raw: Any) -> list[TargetConfig]:
    if isinstance(raw, dict):
        raw = raw.get("targets")
    if not isinstance(raw, list) or not raw:
        raise ConfigError("targets: must be a non-empty list")
    targets = [parse_target(item, i) for i, item in enumerate(raw)]
    names = [t.name for t in targets]
    dupes = {n for n in names if names.count(n) > 1}
    if dupes:
        raise ConfigError(f"targets: duplicate names {sorted(dupes)}")
    ports = [t.listen_port for t in targets if t.role == "forward" and t.listen_port]
    ports += [t.http_listen_port for t in targets if t.role == "reverse" and t.http_listen_port]
    clash = {p for p in ports if ports.count(p) > 1}
    if clash:
        raise ConfigError(f"targets: listen ports used twice {sorted(clash)}")
    return targets


def load_targets(path: str | Path) -> list[TargetConfig]:
    return parse_targets(load_file(path))
