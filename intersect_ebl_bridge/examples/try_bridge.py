"""Talk to the EBL bridge over the broker, without iHub.

    python examples/try_bridge.py listen                       # print every job_written event
    python examples/try_bridge.py call list_written_jobs
    python examples/try_bridge.py call get_written_job <job_id>
    python examples/try_bridge.py call stage_design <job_id>

`listen` is the starting point for the transfer service: swap the print
in on_event for a call to the Globus upload.

Broker password: set EBL_BRIDGE_BROKER_PASSWORD.
"""

from __future__ import annotations

import argparse
import json
import logging
import os

from intersect_sdk import (
    INTERSECT_RESPONSE_VALUE,
    IntersectClient,
    IntersectClientCallback,
    IntersectClientConfig,
    IntersectDirectMessageParams,
    IntersectEventMessageParams,
    default_intersect_lifecycle_loop,
)

CAPABILITY = 'EBLBridge'
NEEDS_JOB_ID = {'get_written_job', 'stage_design'}


class Done(Exception):
    """Raised from a callback to stop the client (the SDK's way to end a one-shot call)."""


def on_event(source: str, capability: str, event: str, payload: INTERSECT_RESPONSE_VALUE) -> None:
    # payload is the EBLJob as a dict: job_id, folder, files, layers, beam_currents_na, ...
    print(f'{event} from {source}:')
    print(json.dumps(payload, indent=2))
    # Transfer service: start the Globus transfer of payload['folder'] here.


def on_response(source: str, operation: str, has_error: bool, payload: INTERSECT_RESPONSE_VALUE) -> None:
    print(('ERROR from ' if has_error else '') + f'{operation}:')
    if isinstance(payload, bytes):
        payload = payload.decode(errors='replace')
    print(payload if isinstance(payload, str) else json.dumps(payload, indent=2))
    raise Done


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=5672)
    parser.add_argument('--protocol', default='amqp0.9.1', choices=['amqp0.9.1', 'mqtt5.0'])
    parser.add_argument('--username', default='intersect_username')
    parser.add_argument('--bridge', default='virginia-tech.pcl.ebl.jbx-8100fs.ebl-bridge', help='Bridge hierarchy, dot-separated')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('listen')
    call = sub.add_parser('call')
    call.add_argument('operation', choices=['list_written_jobs', 'get_written_job', 'list_designs', 'stage_design'])
    call.add_argument('job_id', nargs='?')
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger('intersect-sdk').setLevel(logging.ERROR)  # hides the notice that `raise Done` causes
    logging.getLogger('intersect-sdk-common').setLevel(logging.ERROR)

    password = os.environ.get('EBL_BRIDGE_BROKER_PASSWORD')
    if not password:
        parser.error('Set EBL_BRIDGE_BROKER_PASSWORD first.')
    broker = {'host': args.host, 'port': args.port, 'protocol': args.protocol, 'username': args.username, 'password': password}

    if args.command == 'listen':
        callback = IntersectClientCallback(
            services_to_start_listening_for_events=[
                IntersectEventMessageParams(hierarchy=args.bridge, capability_name=CAPABILITY, event_name=name)
                for name in ('job_written', 'design_staged')
            ]
        )
    else:
        if (args.operation in NEEDS_JOB_ID) != bool(args.job_id):
            parser.error(f'{args.operation} ' + ('needs a job_id.' if args.operation in NEEDS_JOB_ID else 'takes no job_id.'))
        callback = IntersectClientCallback(
            messages_to_send=[
                IntersectDirectMessageParams(
                    destination=args.bridge,
                    operation=f'{CAPABILITY}.{args.operation}',
                    payload={'job_id': args.job_id} if args.job_id else None,
                )
            ]
        )

    client = IntersectClient(
        config=IntersectClientConfig(brokers=[broker], initial_message_event_config=callback),
        user_callback=on_response,
        event_callback=on_event,
    )
    default_intersect_lifecycle_loop(client)


if __name__ == '__main__':
    main()
