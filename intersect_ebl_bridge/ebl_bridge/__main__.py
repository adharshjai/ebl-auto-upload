"""Run the EBL bridge.

    python -m ebl_bridge --config config.json                 # connect to the broker and run
    python -m ebl_bridge --config config.json --scan-once     # no broker: list what's in the inbox
    python -m ebl_bridge --config config.json --print-schema  # the API iHub and other services see
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

from intersect_sdk import (
    HierarchyConfig,
    IntersectService,
    IntersectServiceConfig,
    default_intersect_lifecycle_loop,
    get_schema_from_capability_implementations,
)

from .capability import EBLBridgeCapability
from .settings import load_settings


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog='ebl_bridge', description='INTERSECT bridge for the JEOL JBX-8100FS')
    parser.add_argument('--config', type=Path, default=Path('config.json'))
    parser.add_argument('--scan-once', action='store_true', help='List inbox jobs without connecting to a broker')
    parser.add_argument('--print-schema', action='store_true', help='Print the INTERSECT schema and exit')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')

    settings = load_settings(args.config)
    capability = EBLBridgeCapability(settings)
    hierarchy = HierarchyConfig(**settings.hierarchy)

    if args.print_schema:
        print(json.dumps(get_schema_from_capability_implementations([EBLBridgeCapability], hierarchy), indent=2))
        return
    if args.scan_once:
        for job in capability.list_written_jobs():
            print(job.model_dump_json())
        return

    config = IntersectServiceConfig(
        hierarchy=hierarchy,
        brokers=[settings.broker_config()],
        status_interval=settings.status_interval,
    )
    service = IntersectService([capability], config)
    default_intersect_lifecycle_loop(
        service,
        post_startup_callback=capability.start_watching,
        cleanup_callback=lambda _signal: capability.stop_watching(),
    )


if __name__ == '__main__':
    main()
