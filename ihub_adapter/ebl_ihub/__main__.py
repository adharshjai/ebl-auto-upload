"""Run the adapter: python -m ebl_ihub --config config.local.json"""
from __future__ import annotations

import argparse
import json
import logging
import sys

from . import __version__
from .kit import Kit, KitProblem
from .settings import ConfigProblem, broker_password, load


def build_service(config, password, capability=None):
    from intersect_sdk import ControlPlaneConfig, HierarchyConfig, IntersectService, IntersectServiceConfig

    from .capability import EblUploadCapability

    broker = config.broker
    service_config = IntersectServiceConfig(
        hierarchy=HierarchyConfig(**config.hierarchy),
        brokers=[ControlPlaneConfig(
            protocol=broker["protocol"],
            username=broker["username"],
            password=password,
            host=broker["host"],
            port=broker.get("port"),
            is_root=bool(broker.get("is_root", False)),  # a remote iHub broker is not ours
        )],
        status_interval=config.status_interval,
    )
    if capability is None:
        kit = Kit(config.kit_folder, config.kit_config)
        capability = EblUploadCapability(kit, config.state_folder, config.poll_seconds)
    service = IntersectService([capability], service_config)
    capability.can_emit = service.is_connected
    fix_reconnect(service)
    return service, capability


def fix_reconnect(service):
    """Work around intersect-sdk 0.9.3: its MQTT on_disconnect calls reconnect() inside
    paho's network thread, which raises while the broker is down and kills that thread.
    Suppressing callback exceptions keeps paho's own retry loop alive."""
    patched = 0
    for provider in service._control_plane_manager._control_providers:  # noqa: SLF001
        connection = getattr(provider, "_connection", None)
        if connection is not None and hasattr(connection, "reconnect_delay_set"):
            connection.suppress_exceptions = True
            connection.reconnect_delay_set(min_delay=1, max_delay=5)
            patched += 1
    return patched


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ebl_ihub", description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--check", action="store_true",
                        help="Print what the adapter sees in the kit, then exit. Does not connect to iHub.")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        config = load(args.config)
        kit = Kit(config.kit_folder, config.kit_config)
        if args.check:
            settings = kit.settings()
            print(json.dumps({
                "adapter_version": __version__,
                "kit_folder": str(config.kit_folder),
                "inbox": str(settings.inbox) if settings.inbox else None,
                "detection": settings.detection,
                "watcher": Kit.watcher_state(settings.state),
                "jobs": len(kit.jobs(settings.state)) if settings.state else 0,
                "problem": settings.problem,
                "service": ".".join(config.hierarchy[k] for k in
                                    ("organization", "facility", "system", "subsystem", "service")
                                    if config.hierarchy.get(k)),
                "broker": f"{config.broker['protocol']}://{config.broker['host']}:{config.broker.get('port') or 'default'}",
            }, indent=2))
            return 0
        password = broker_password(config)
        from intersect_sdk import default_intersect_lifecycle_loop

        service, capability = build_service(config, password)
        logging.getLogger("ebl_ihub").info("Starting iHub adapter %s for %s", __version__, kit.settings().inbox)
        default_intersect_lifecycle_loop(service, post_startup_callback=capability.start_polling,
                                         cleanup_callback=capability.stop_polling)
        return 0
    except (ConfigProblem, KitProblem) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
