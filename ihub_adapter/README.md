# EBL iHub adapter

The iHub adapter reports the upload kit's EBL jobs to ORNL's INTERSECT message broker. iHub, INTERSECT's web portal, is where people see and use services on that broker. It runs as its own window on the Windows laptop, next to the kit.

It does three things:

- Sends an iHub event each time a job changes stage.
- Answers iHub questions about jobs.
- Lets iHub tell the kit a job folder is complete (`mark_ready`).

It does not upload files. The kit still does that. The adapter only reads the kit's job log, and it never takes the kit's lock.

## Install on the laptop

Full step-by-step guide with checks and troubleshooting: [INSTALL.md](INSTALL.md). Short version:

1. Copy this `ihub_adapter` folder into the kit folder, next to `Start_Web_Bridge.cmd`.
2. Run `Setup_iHub_Adapter.cmd`. It uses the kit's Python 3.14 and downloads the iHub SDK, so the laptop needs internet for this step.
3. Edit `config.local.json` (setup makes it from `config.example.json`). Fill in what ORNL gives you:

| Setting | What to put |
|---|---|
| `broker.host`, `broker.port` | iHub broker address |
| `broker.protocol` | `mqtt5.0` or `amqp0.9.1` |
| `broker.username` | iHub login |
| `hierarchy` | Names ORNL assigns: lowercase letters, numbers, hyphens |
| `kit_folder` | `..` when the adapter sits inside the kit folder |

4. Set the password as a Windows user environment variable named `IHUB_BROKER_PASSWORD`. If you skip this, the adapter asks for it each start. Never put it in the config file: the adapter refuses to start if you do.
5. Run `Start_iHub_Adapter.cmd check`. It shows what the adapter sees in the kit, without connecting to iHub.
6. Run `Start_iHub_Adapter.cmd`. Leave the window open, like the kit's window.

## Set the kit to markers mode

`mark_ready` only works when the kit's `Auto_Transfer\config.json` has `"detection": "markers"`. In folders mode the kit uploads any folder that stops changing, so a ready signal means nothing, and the adapter refuses it with a clear message.

## What iHub sees

Service capability: `EblUpload`.

**Events** (each carries job ID, folder, Globus task, catalog dataset ID, exact ARC path, a Globus File Manager link and EBL details):

| Event | When |
|---|---|
| `job_ready` | The kit queued a folder |
| `transfer_started` | Globus accepted the transfer |
| `job_archived` | Files are on ARC and in the catalog |
| `job_failed` | Globus reported failed or cancelled |
| `needs_review` | Files changed after marking ready. A person must check |

**Messages:**

| Message | Input | Returns |
|---|---|---|
| status | none | Watcher state, job counts per stage, problems |
| `list_jobs` | `{"limit": 20, "stage": "DONE"}` (both optional) | Newest jobs, unfinished first |
| `get_job` | Job ID or folder name | Job, ARC path, every file with size and SHA-256, EBL details |
| `mark_ready` | Folder name only, e.g. `"70nA_32SQ_design_20250205"` | Job ID and file count |

EBL details come from the job files: job name, wafer size and per-layer shot pitch, base dose (the JDF `RESIST` line), EOS, beam current and aperture (`.jdf`), machine type (`.jdi`), pattern IDs and dates (`.v30` header), EOS description (`.Jobdeck`) and BEAMER version (`.ftxt`). Events carry references and details only, never file contents.

## Behaviour worth knowing

- **First start is silent.** It records the jobs already in the log and only reports changes after that.
- **No repeats after a restart.** Last-seen stages live in `%LOCALAPPDATA%\PCL_EBL_iHub_Adapter`.
- **iHub outage.** Events wait and go out after the adapter reconnects. A job that moves through several stages during an outage reports only its latest stage.
- **Delivery is at least once.** A crash in the middle of sending can repeat an event, so consumers should key on job ID and stage.
- **Watcher state.** On Windows the adapter checks the kit's lock file without taking it. Elsewhere it reports `unknown`.
- **Reconnect fix.** intersect-sdk 0.9.3 stops reconnecting after a broker restart. The adapter patches this, which is why `requirements.txt` pins exact versions.

## Tests

From this folder, with the SDK installed:

```
python -m unittest discover -s tests
```

`test_e2e.py` runs a real iHub client against the adapter through a local mosquitto broker. It skips itself when mosquitto is not installed.
