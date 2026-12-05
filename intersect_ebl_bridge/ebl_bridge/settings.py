"""Bridge settings, read from a JSON file. The broker password comes from an environment variable."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_HIERARCHY = {
    'organization': 'virginia-tech',
    'facility': 'pcl',
    'system': 'ebl',
    'subsystem': 'jbx-8100fs',
    'service': 'ebl-bridge',
}


@dataclass
class BridgeSettings:
    inbox: Path
    state_dir: Path
    quiet_seconds: float = 10
    interval_seconds: float = 5
    designs_folder: Path | None = None
    ebl_queue_folder: Path | None = None
    broker: dict = field(default_factory=dict)
    hierarchy: dict = field(default_factory=lambda: dict(DEFAULT_HIERARCHY))
    status_interval: float = 60

    @property
    def staging_enabled(self) -> bool:
        return bool(self.designs_folder and self.ebl_queue_folder)

    def broker_config(self) -> dict:
        """Broker settings in the shape IntersectServiceConfig wants."""
        broker = {k: v for k, v in self.broker.items() if k != 'password_env'}
        env_name = self.broker.get('password_env', 'EBL_BRIDGE_BROKER_PASSWORD')
        broker['password'] = os.environ.get(env_name) or broker.get('password', '')
        if not broker['password']:
            raise ValueError(f'Set the broker password in the {env_name} environment variable.')
        return broker


def _path(value: str | None, base: Path) -> Path | None:
    if not value:
        return None
    path = Path(os.path.expandvars(os.path.expanduser(value)))
    return path if path.is_absolute() else (base / path).resolve()


def load_settings(config_file: Path) -> BridgeSettings:
    raw = json.loads(config_file.read_text(encoding='utf-8'))
    base = config_file.resolve().parent
    inbox = _path(raw.get('inbox'), base)
    if inbox is None:
        raise ValueError('Set "inbox" in the config: the folder EBL jobs arrive in after a write.')
    quiet, interval = raw.get('quiet_seconds', 10), raw.get('interval_seconds', 5)
    if interval <= 0 or quiet < interval:
        raise ValueError('quiet_seconds must be at least interval_seconds, and both above 0.')
    designs, queue = _path(raw.get('designs_folder'), base), _path(raw.get('ebl_queue_folder'), base)
    if bool(designs) != bool(queue):
        raise ValueError('Set both designs_folder and ebl_queue_folder to turn on staging, or neither.')
    if designs and queue and designs.resolve() == queue.resolve():
        raise ValueError('designs_folder and ebl_queue_folder must be different folders.')
    return BridgeSettings(
        inbox=inbox,
        state_dir=_path(raw.get('state_dir'), base) or base / 'state',
        quiet_seconds=quiet,
        interval_seconds=interval,
        designs_folder=designs,
        ebl_queue_folder=queue,
        broker=raw.get('broker', {}),
        hierarchy={**DEFAULT_HIERARCHY, **raw.get('hierarchy', {})},
        status_interval=raw.get('status_interval', 60),
    )
