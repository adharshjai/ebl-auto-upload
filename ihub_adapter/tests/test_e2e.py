"""End to end over a local mosquitto broker: a real iHub client talks to the running adapter.

Skipped when mosquitto is not installed.
"""
from contextlib import closing
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from intersect_sdk import (
    ControlPlaneConfig, IntersectClient, IntersectClientCallback, IntersectClientConfig,
    IntersectDirectMessageParams, IntersectEventMessageParams,
)

from ebl_ihub.__main__ import build_service
from ebl_ihub.settings import AdapterConfig

from helpers import KIT, Laptop

HIERARCHY = {"organization": "ornl", "facility": "pcl", "system": "ebl",
             "subsystem": "jbx-8100fs", "service": "ebl-upload"}
DESTINATION = "ornl.pcl.ebl.jbx-8100fs.ebl-upload"
MOSQUITTO = shutil.which("mosquitto") or ("/usr/sbin/mosquitto" if Path("/usr/sbin/mosquitto").exists() else None)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_broker(port, folder):
    conf = Path(folder) / "mosquitto.conf"
    conf.write_text(f"listener {port} 127.0.0.1\nallow_anonymous true\npersistence false\n")
    proc = subprocess.Popen([MOSQUITTO, "-c", str(conf)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            return proc
        except OSError:
            time.sleep(0.1)
    proc.kill()
    raise RuntimeError("mosquitto did not start")


def wait_for(predicate, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.1)
    return False


@unittest.skipUnless(MOSQUITTO, "mosquitto not installed")
class OverBroker(unittest.TestCase):
    def setUp(self):
        self.laptop = Laptop()
        self.port = free_port()
        self.broker_dir = tempfile.mkdtemp()
        self.broker = start_broker(self.port, self.broker_dir)
        config = AdapterConfig(
            kit_folder=KIT, kit_config=self.laptop.kit_config, state_folder=self.laptop.adapter_state,
            poll_seconds=0.5, status_interval=30, hierarchy=HIERARCHY,
            broker={"protocol": "mqtt5.0", "host": "127.0.0.1", "port": self.port,
                    "username": "ebl", "is_root": False}, password_env="X")
        self.service, self.cap = build_service(config, "pw")
        self.service.startup()
        self.assertTrue(wait_for(self.service.is_connected))
        self.cap.start_polling()

    def tearDown(self):
        self.cap.stop_polling()
        self.service.shutdown()
        if getattr(self, "client", None):
            self.client.shutdown()
        self.broker.kill()
        self.broker.wait()
        shutil.rmtree(self.broker_dir, ignore_errors=True)
        self.laptop.close()

    def client_for(self, messages, on_response, on_event):
        broker = ControlPlaneConfig(protocol="mqtt5.0", username="client", password="pw",
                                    host="127.0.0.1", port=self.port, is_root=False)
        listen = [IntersectEventMessageParams(hierarchy=DESTINATION, capability_name="EblUpload", event_name=name)
                  for name in ("job_ready", "transfer_started", "job_archived")]
        config = IntersectClientConfig(
            brokers=[broker],
            initial_message_event_config=IntersectClientCallback(
                messages_to_send=messages, services_to_start_listening_for_events=listen))
        self.client = IntersectClient(config, user_callback=on_response, event_callback=on_event)
        self.client.startup()
        self.assertTrue(wait_for(self.client.is_connected))

    def test_messages_and_events(self):
        name = self.laptop.add_example_job()
        responses, events = [], []

        def ask(operation, payload):
            return IntersectClientCallback(messages_to_send=[IntersectDirectMessageParams(
                destination=DESTINATION, operation=f"EblUpload.{operation}", payload=payload)])

        def on_response(source, operation, has_error, payload):
            responses.append((operation, has_error, payload))
            if operation == "EblUpload.get_job":
                return ask("list_jobs", {"limit": 5})
            if operation == "EblUpload.list_jobs":
                return ask("mark_ready", "../escape")
            return None

        def on_event(source, capability, event_name, payload):
            events.append((event_name, payload))
            if event_name == "job_archived":
                return ask("get_job", payload["job_id"])
            return None

        self.cap.poll_once()  # baseline before anything happens
        self.client_for(ask("mark_ready", name).messages_to_send, on_response, on_event)

        self.assertTrue(wait_for(lambda: len(responses) == 1), responses)
        operation, has_error, result = responses[0]
        self.assertEqual(operation, "EblUpload.mark_ready")
        self.assertFalse(has_error, result)
        self.assertEqual((result["folder"], result["file_count"]), (name, 10))
        job = result["job_id"]

        # Play the kit: pick up the marker, then move the job along.
        with closing(self.laptop.journal()) as db:
            self.laptop.at.discover(db, self.laptop.inbox)
        self.assertTrue(wait_for(lambda: len(events) == 1), events)
        self.assertEqual(events[0][0], "job_ready")
        self.assertEqual(events[0][1]["job_id"], job)
        self.assertEqual(events[0][1]["ebl"]["machine_types"], ["JBX-8100FS"])

        self.laptop.write_receipt(job, name)
        self.laptop.set_stage(job, "ACTIVE", task="5b6f1d0e-2a41-11f0-9c7a-0affd1a7b0c3")
        self.assertTrue(wait_for(lambda: len(events) == 2), events)
        self.laptop.set_stage(job, "DONE", record="ds-42")
        self.assertTrue(wait_for(lambda: len(responses) == 4), responses)

        self.assertEqual([e for e, _ in events], ["job_ready", "transfer_started", "job_archived"])
        self.assertEqual(events[2][1]["dataset_id"], "ds-42")
        self.assertEqual(events[2][1]["arc_path"], f"/pcl_photonics/ebl/{name}")
        by_op = {op: (err, payload) for op, err, payload in responses[1:]}
        err, detail = by_op["EblUpload.get_job"]
        self.assertFalse(err, detail)
        self.assertEqual(detail["dataset_id"], "ds-42")
        self.assertEqual(len(detail["files"]), 10)
        err, listed = by_op["EblUpload.list_jobs"]
        self.assertFalse(err, listed)
        self.assertEqual(listed[0]["job_id"], job)
        err, refused = by_op["EblUpload.mark_ready"]
        self.assertTrue(err)
        self.assertIn("not a path", str(refused))

    def test_survives_broker_restart(self):
        """The 0.9.3 reconnect fix: drop the broker, bring it back, events still flow."""
        self.cap.poll_once()
        self.broker.kill()
        self.broker.wait()
        self.assertTrue(wait_for(lambda: not self.service.is_connected(), 10))
        job = self.laptop.publish(self.laptop.add_example_job())  # happens while iHub is away
        time.sleep(1.5)
        self.broker = start_broker(self.port, self.broker_dir)
        self.assertTrue(wait_for(self.service.is_connected, 30), "service did not reconnect")
        events = []
        self.client_for([], lambda *a: None, lambda s, c, name, payload: events.append((name, payload)))
        # The event was held while disconnected, so it goes out now.
        self.assertTrue(wait_for(lambda: events, 15), "no event after reconnect")
        self.assertEqual((events[0][0], events[0][1]["job_id"]), ("job_ready", job))

if __name__ == "__main__":
    unittest.main()
