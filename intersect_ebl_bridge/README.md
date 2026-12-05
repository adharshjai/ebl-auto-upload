# INTERSECT EBL bridge

Puts the JEOL JBX-8100FS on INTERSECT, so iHub can see EBL jobs and send new ones to the EBL's job folder. It runs on the Windows laptop next to the upload kit.

```
iHub ──RabbitMQ── EBL bridge (this folder) ── reads ──▶ inbox: jobs the EBL has written
                      │                       ── copies ─▶ EBL job folder (optional)
                      └─ job_written event ──▶ transfer service (Globus to ARC)
```

## What it does

| Operation | What you get |
|---|---|
| `list_written_jobs` | Jobs in the inbox, newest first: name, wafer size, layers, beam current |
| `get_written_job` | One job in full: every file, every layer's pattern, shot pitch, resist, EOS, aperture |
| `list_designs` | BEAMER job folders waiting in `designs_folder` |
| `stage_design` | Copies one design folder into `ebl_queue_folder` |
| status | Inbox reachable, watcher running, last job seen, last error |

| Event | When |
|---|---|
| `job_written` | A job folder in the inbox stopped changing for `quiet_seconds`. Fires once per folder. |
| `design_staged` | `stage_design` finished copying |

What it can't do: start, stop or change a write. A person still loads the wafer and runs the job on the EBL. JEOL publishes no remote-control interface for the 8100FS, so "control" here means getting the right files to the right place.

Notes:
- Folders already in the inbox the first time the bridge starts count as old. They show in `list_written_jobs` but don't fire `job_written`.
- `stage_design` refuses a folder that's already in the EBL job folder, and one without a `.jdf` and `.sdf`. It copies to `<name>.partial` first and renames when done, so the EBL never sees half a job.
- Job IDs are plain folder names. Anything with `/`, `\`, `..` or similar is refused.

## For the transfer service

Listen for `job_written` from `virginia-tech.pcl.ebl.jbx-8100fs.ebl-bridge`, capability `EBLBridge`. The payload is a JSON object:

| Field | Example |
|---|---|
| `job_id` | `"70nA_32SQ_design_20250205"` |
| `folder` | `"C:\\EBL_Inbox\\70nA_32SQ_design_20250205"`: transfer this |
| `files` | `[{"name": "SQ32_400nm_pitch.v30", "size_bytes": 253952}, ...]` |
| `total_bytes` | `293698` |
| `job_name`, `magazine`, `substrate_inches`, `layer_count`, `beam_currents_na`, `layers` | Metadata for the database record |
| `warnings` | Files the bridge couldn't read. Empty when all is well. |

`examples/try_bridge.py listen` is a working listener to start from. Swap its `print` for the Globus upload.

## Run it on Windows

You need Python 3.10 or newer.

1. Double-click `Start_EBL_Bridge.cmd`. The first run sets up Python and opens `config.json`.
2. Set `inbox` to the folder EBL jobs arrive in (the upload kit's watch folder). Use `\\` in paths: `"C:\\EBL_Inbox"`.
3. Set the broker password once, in a Command Prompt, then open a new window:

```bash
setx EBL_BRIDGE_BROKER_PASSWORD "intersect_password"
```

4. Run `Start_EBL_Bridge.cmd` again. Leave the window open.

To check it reads your jobs without a broker:

```bash
Start_EBL_Bridge.cmd scan
```

## See it in iHub

1. Start iHub's full dev setup on a machine with Docker. It includes RabbitMQ on port 5672, and iHub connects to it by itself:

```bash
git clone https://github.com/INTERSECT-SDK/ihub.git
```

```bash
cd ihub && docker compose -f docker-compose.dev-full.yml up -d --build
```

2. In `config.json`, set `broker.host` to that machine's address (`127.0.0.1` if it's the same machine). The default username and the password above match iHub's dev broker.
3. Start the bridge. The `ebl-bridge` service shows up in iHub within about 30 seconds, with the `EBLBridge` capability.

The dev broker's password is public. Use your own for anything past testing.

## Test without iHub

With the bridge running, from this folder:

```bash
.venv\Scripts\python examples\try_bridge.py call list_written_jobs
```

```bash
.venv\Scripts\python examples\try_bridge.py listen
```

## Config

| Key | Default | Meaning |
|---|---|---|
| `inbox` | required | Folder EBL jobs arrive in after a write |
| `quiet_seconds` | 10 | How long a folder must stay unchanged to count as finished |
| `interval_seconds` | 5 | How often to check the inbox |
| `designs_folder`, `ebl_queue_folder` | empty | Set both to turn on staging. The EBL computer must be able to read `ebl_queue_folder`. |
| `state_dir` | `state` | Where the bridge remembers which jobs it announced |
| `broker` | local RabbitMQ | `host`, `port`, `protocol` (`amqp0.9.1` or `mqtt5.0`), `username`, `password_env` |
| `hierarchy` | `virginia-tech.pcl.ebl.jbx-8100fs.ebl-bridge` | The service's INTERSECT name. Each part: 3 to 63 lowercase letters, digits or `-`. |
| `status_interval` | 60 | Seconds between status reports (30 to 1500) |

## Development

```bash
pip install -r requirements.txt -r requirements-dev.txt
```

```bash
python -m pytest
```

```bash
python -m ebl_bridge --config config.json --print-schema
```

The tests run against `example_data/`. Tested end to end with the bridge, `try_bridge.py` and a local RabbitMQ; not yet against a running iHub.
