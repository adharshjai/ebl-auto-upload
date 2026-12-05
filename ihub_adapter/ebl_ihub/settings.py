"""Adapter config: where the kit is, where iHub is, and what this service is called."""
from __future__ import annotations

from dataclasses import dataclass
import getpass
import json
import os
from pathlib import Path
import sys

DEFAULT_PASSWORD_ENV = "IHUB_BROKER_PASSWORD"


class ConfigProblem(ValueError):
    pass


@dataclass
class AdapterConfig:
    kit_folder: Path
    kit_config: Path | None
    state_folder: Path
    poll_seconds: float
    status_interval: float
    hierarchy: dict
    broker: dict
    password_env: str


def load(path) -> AdapterConfig:
    path = Path(path).absolute()
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise ConfigProblem(f"Config not found: {path}. Copy config.example.json to config.local.json.") from None
    except ValueError as exc:
        raise ConfigProblem(f"{path.name} is not valid JSON: {exc}") from None
    if "password" in raw.get("broker", {}):
        raise ConfigProblem("Do not put the broker password in the config. Set it in the environment variable "
                            f"named by broker.password_env (default {DEFAULT_PASSWORD_ENV}).")
    base = path.parent

    def local(value, default=None):
        if not value:
            return default
        value = Path(os.path.expandvars(str(value)))
        return value if value.is_absolute() else (base / value).resolve()

    kit_folder = local(raw.get("kit_folder"), base.parent)
    appdata = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    state = local(raw.get("state_folder"), Path(appdata) / "PCL_EBL_iHub_Adapter")
    broker = dict(raw.get("broker") or {})
    missing = [key for key in ("host", "username") if not broker.get(key)]
    if missing:
        raise ConfigProblem(f"Set broker {', '.join(missing)} in {path.name}.")
    broker.setdefault("protocol", "mqtt5.0")
    if broker["protocol"] not in ("mqtt5.0", "amqp0.9.1"):
        raise ConfigProblem("broker.protocol must be mqtt5.0 or amqp0.9.1.")
    hierarchy = dict(raw.get("hierarchy") or {})
    missing = [key for key in ("organization", "facility", "system", "service") if not hierarchy.get(key)]
    if missing:
        raise ConfigProblem(f"Set hierarchy {', '.join(missing)} in {path.name}.")
    poll = raw.get("poll_seconds", 5)
    if not isinstance(poll, (int, float)) or not 1 <= poll <= 600:
        raise ConfigProblem("poll_seconds must be from 1 to 600.")
    interval = raw.get("status_interval", 60)
    if not isinstance(interval, (int, float)) or not 30 <= interval < 1500:
        raise ConfigProblem("status_interval must be from 30 to 1499 seconds.")
    return AdapterConfig(
        kit_folder=kit_folder,
        kit_config=local(raw.get("kit_config")),
        state_folder=state,
        poll_seconds=float(poll),
        status_interval=float(interval),
        hierarchy=hierarchy,
        broker=broker,
        password_env=broker.pop("password_env", DEFAULT_PASSWORD_ENV),
    )


def broker_password(config: AdapterConfig) -> str:
    value = os.environ.get(config.password_env)
    if value:
        return value
    if sys.stdin is not None and sys.stdin.isatty():
        value = getpass.getpass(f"iHub broker password for {config.broker['username']}: ")
        if value:
            return value
    raise ConfigProblem(f"Set the iHub broker password in the {config.password_env} environment variable.")
