# iHub adapter installation

This guide covers the full iHub adapter installation on the Windows laptop that runs the EBL upload kit. Follow the steps in order. Each step ends with a check, so you catch problems before the next step.

Plan on about 45 minutes, plus a test upload.

## Before you start

Tick every box first. Each one has caused trouble elsewhere.

- [ ] **The kit already works.** `Start_Web_Bridge.cmd` opens, Globus sign-in works, and at least one job has reached DONE. The adapter only reports on the kit. It can't fix a broken kit.
- [ ] **You have the final kit code.** If your partner's auto-upload code replaces or changes the kit, install that first and get it working. Then send it to Claude for a check before you install the adapter, because the adapter reads the kit's job log and config.
- [ ] **Python 3.14 64-bit is installed.** The kit's setup needed it too. If the kit runs, you have it.
- [ ] **You have these iHub details from ORNL:**

| Detail | Example | Notes |
|---|---|---|
| Broker host | `ihub.ornl.gov` | Name or address |
| Port | `1883` | MQTT usually uses 1883, AMQP 5672 |
| Protocol | `mqtt5.0` | Or `amqp0.9.1` |
| Username | `ebl-laptop` | |
| Password | | Keep it out of email and chat |
| Service names | organization, facility, system, subsystem, service | ORNL may assign these. Ask them |

- [ ] **The laptop can reach the broker.** In PowerShell:

```
Test-NetConnection ihub.ornl.gov -Port 1883
```

You want `TcpTestSucceeded : True`. If it says False, ask IT or ORNL to open that port outbound. Nothing below works until it says True.

## Step 1: Choose the kit's detection mode

This decides when uploads start. It's a decision, not a technical step, so settle it with your partner.

| Mode | Upload starts when | Risk | iHub `mark_ready` |
|---|---|---|---|
| `folders` | The folder stops changing for `quiet_seconds` | A slow FTP copy that pauses can upload half a job | Refused |
| `markers` | Someone or something runs mark-ready | Nothing uploads until marked | Works |

**Recommendation:** use `folders` with `"quiet_seconds": 120` until the JEOL write-success check exists. Then switch to `markers`. If your partner's code already does that check, it probably wants `markers`.

The kit's example config uses `quiet_seconds` of 10. That's too short for FTP. A 10-second stall uploads an incomplete job, and the kit never uploads the rest.

To change it:

1. Close the kit window.
2. Open `PCL_Web_Bridge_ARC\Auto_Transfer\config.json` in Notepad.
3. Set `"detection"` and `"quiet_seconds"`. Keep the commas and quotes exactly as they are.
4. Save and start `Start_Web_Bridge.cmd` again.

**Check:** run `Start_Web_Bridge.cmd status` from a Command Prompt in the kit folder. It should print `Watcher running.` and your watch path.

## Step 2: Get the adapter code

The code is in the private GitHub repo `adharshjai/ebl-auto-upload`, branch `main-ye5ze1`.

**Option A, download:**

1. Sign in to GitHub, open the repo, switch to branch `main-ye5ze1`.
2. Click **Code**, then **Download ZIP**.
3. **Before you unzip:** right-click the ZIP, choose **Properties**, tick **Unblock**, click **OK**. Without this, Windows warns about every `.cmd` file.
4. Unzip it.

**Option B, git:** `git clone -b main-ye5ze1 https://github.com/adharshjai/ebl-auto-upload.git`

Then copy the whole `ihub_adapter` folder into the kit folder, so it sits next to `Start_Web_Bridge.cmd`:

```
PCL_EBL_Windows_USB_Kit_Auto_Transfer_10s\
    Start_Web_Bridge.cmd
    PCL_Web_Bridge_ARC\
    ARC_SSH_Bridge\
    Setup\
    ihub_adapter\            <- here
        Setup_iHub_Adapter.cmd
        Start_iHub_Adapter.cmd
        config.example.json
        ebl_ihub\
        ...
```

Copy the folder itself, not its contents. A common mistake is ending up with `ihub_adapter\ihub_adapter\`.

**Check:** `ihub_adapter\Setup_iHub_Adapter.cmd` exists directly inside the kit folder.

## Step 3: Run setup

Double-click `ihub_adapter\Setup_iHub_Adapter.cmd`.

It makes a Python environment inside `ihub_adapter\.venv` and installs the iHub SDK (about 7 MB). It doesn't touch the kit's own Python environment.

**If the lab network blocks PyPI** (pip shows connection or SSL errors), build an offline bundle on any computer with internet and Python:

```
pip download -r requirements.txt -d wheels --platform win_amd64 --python-version 3.14 --implementation cp --only-binary=:all:
```

Copy the resulting `wheels` folder into `ihub_adapter\` and run setup again. Setup uses it automatically. Claude has confirmed every package has a Windows build for Python 3.14, so no compiler is needed.

**Check:** the window ends with `iHub SDK 0.9.3` and `Setup complete.` It also creates `config.local.json`.

## Step 4: Fill in config.local.json

Open `ihub_adapter\config.local.json` in Notepad:

```json
{
  "kit_folder": "..",
  "poll_seconds": 5,
  "status_interval": 60,
  "hierarchy": {
    "organization": "ornl",
    "facility": "pcl",
    "system": "ebl",
    "subsystem": "jbx-8100fs",
    "service": "ebl-upload"
  },
  "broker": {
    "protocol": "mqtt5.0",
    "host": "ihub.example.org",
    "port": 1883,
    "username": "ebl-laptop",
    "password_env": "IHUB_BROKER_PASSWORD",
    "is_root": false
  }
}
```

Change only these:

| Setting | Set to |
|---|---|
| `hierarchy` values | The names from ORNL |
| `broker.protocol` | `mqtt5.0` or `amqp0.9.1` |
| `broker.host`, `broker.port` | From ORNL. The port is a number, no quotes |
| `broker.username` | From ORNL |

Leave `kit_folder` as `".."`, `is_root` as `false`, and `password_env` as is.

Rules that trip people up:

- **Names:** lowercase letters, numbers and single hyphens. 3 to 63 characters, starting with a letter. No spaces, underscores or capitals.
- **Subsystem:** optional. To drop it, delete the whole `"subsystem"` line.
- **No password here.** The adapter refuses to start if the file has a `password` entry.
- **Valid JSON.** Every value except numbers and `false` sits in double quotes. Every line except the last in a block ends with a comma.

`config.local.json` never goes into git. The repo ignores `*.local.json`.

## Step 5: Set the password

1. Press Start, type `environment variables`, open **Edit environment variables for your account**.
2. Under **User variables**, click **New**.
3. Name: `IHUB_BROKER_PASSWORD`. Value: the password. Click **OK**, then **OK** again.
4. Close every open Command Prompt. Only new windows see the variable.

Use this window rather than the `setx` command. `setx` mangles passwords containing `%` or `"`.

If you skip this step, the adapter asks for the password each time it starts. That breaks auto-start (Step 9).

## Step 6: Dry run

Open a Command Prompt in `ihub_adapter`: click the Explorer address bar, type `cmd`, press Enter. Then run:

```
Start_iHub_Adapter.cmd check
```

This doesn't connect to iHub. It only shows what the adapter sees in the kit:

```json
{
  "adapter_version": "0.1.0",
  "kit_folder": "C:\\...\\PCL_EBL_Windows_USB_Kit_Auto_Transfer_10s",
  "inbox": "D:\\EBL_inbox",
  "detection": "folders",
  "watcher": "running",
  "jobs": 12,
  "problem": null,
  "service": "ornl.pcl.ebl.jbx-8100fs.ebl-upload",
  "broker": "mqtt5.0://ihub.ornl.gov:1883"
}
```

**Check each line:**

| Field | Should be |
|---|---|
| `inbox` | The kit's watch folder, the one FTP writes to |
| `detection` | The mode you chose in Step 1 |
| `problem` | `null` |
| `jobs` | Roughly the number of jobs the kit has handled |
| `service`, `broker` | What ORNL gave you |
| `watcher` | `running` while the kit window is open |

**Test the watcher check.** This part couldn't be tested before because it needs Windows:

1. With the kit window open, run the check. You want `"watcher": "running"`.
2. Close the kit window and run it again. You want `"watcher": "stopped"`.
3. Start the kit again.

If you get `unknown` on Windows, write down what you saw and send it to Claude. The adapter still works, but its status reports are less useful.

## Step 7: Start the adapter

Make sure the kit is running, then double-click `Start_iHub_Adapter.cmd`.

You should see:

```
... INFO ebl_ihub: Starting iHub adapter 0.1.0 for D:\EBL_inbox
```

and no errors after it. Leave the window open, like the kit's window. Closing it stops the reports. Uploads continue without it.

On the very first start, the adapter records all existing jobs silently. It only reports changes from now on.

Run one copy only. Two adapter windows send every event twice.

## Step 8: Test with a real job

This step does a real upload. The test job lands on ARC and gets a catalog record. Use an obvious name, and tell whoever owns the catalog.

1. Confirm both windows are open: the kit and the adapter.
2. Copy `example_data\70nA_32SQ_design_20250205` from the repo into the watch folder, renamed to something like `TEST_ihub_2026-12-05`.
3. **In folders mode:** wait `quiet_seconds` plus a few seconds.
   **In markers mode:** run `Start_Web_Bridge.cmd mark-ready "D:\EBL_inbox\TEST_ihub_2026-12-05"` with the full path.
4. Watch both windows:

| Kit window | Adapter window |
|---|---|
| `Ready: TEST_ihub_...` (folders mode only) | `Event job_ready \| TEST_ihub_...` |
| `Submitted TEST_ihub_...` | `Event transfer_started \| ...` |
| `Archived TEST_ihub_...` | `Event job_archived \| ...` |

5. Ask ORNL to confirm they received the three events, and that a status request to your service name gets an answer.

The adapter checks the log every 5 seconds. A fast job can skip `transfer_started`. That's normal.

**If you use markers mode,** also test `mark_ready` over iHub: ask ORNL to send `mark_ready` with just the folder name, e.g. `"TEST_ihub_2026-12-05b"`. A full path is refused on purpose.

## Step 9: Start automatically at sign-in (optional)

1. Press Win+R, type `shell:startup`, press Enter.
2. Right-click in that folder, choose **New**, then **Shortcut**.
3. Browse to `ihub_adapter\Start_iHub_Adapter.cmd`. Finish.

This needs the password set in Step 5. Do the same for `Start_Web_Bridge.cmd` if the kit doesn't start on its own already.

## Troubleshooting

| Message or symptom | Cause | Fix |
|---|---|---|
| `Run Setup_iHub_Adapter.cmd first` | Setup not run, or `config.local.json` missing | Run setup (Step 3) |
| `Python 3.14 64-bit was not found` | Wrong or missing Python | Install the Python 3.14 that came with the kit |
| `Upload kit not found in ...` | Adapter folder in the wrong place | Move `ihub_adapter` next to `Start_Web_Bridge.cmd` (Step 2) |
| `Kit config missing` | Kit never set up on this laptop | Run the kit's own setup first |
| `No watch folder set in the kit` | Kit has no inbox | `Start_Web_Bridge.cmd choose-folder` |
| `Watch folder problem: ...` | Inbox moved, renamed or on a missing drive | Fix the folder, or choose it again in the kit |
| `... is not valid JSON` | Typo in `config.local.json` | Check quotes and commas. The message gives the line |
| `Set hierarchy ...` or `Set broker ...` | A required setting is empty | Fill it in (Step 4) |
| `Do not put the broker password in the config` | `password` line in the file | Delete that line, use Step 5 |
| `Set the iHub broker password in ...` | Variable not set, or old window | Step 5, then open a new window. Sign out and back in if it persists |
| `Connection refused` or a long hang at start | Wrong host or port, or firewall | Recheck `Test-NetConnection`. Confirm host and port with ORNL |
| `Bad connection (reason: Not authorized)` | Wrong username or password | Recheck both. Then restart the adapter |
| `Application in unrecoverable state` | The SDK gave up after repeated login failures | Fix the login details, restart the adapter |
| `Journal poll failed: Kit journal busy` | The kit was mid-write | Harmless if it stops by itself. If it repeats for minutes, restart the kit |
| `mark_ready` refused: folders mode | Kit is in folders mode | Expected. Switch to markers (Step 1) if you want it |
| No events, no errors | Adapter started after the job finished, or adapter not connected | Events only cover changes after the first start. Check the adapter window for connection errors |

For anything else, select all the text in the adapter window with the mouse, press Ctrl+C, and send it to Claude.

## Updating later

1. Close the adapter window.
2. Replace `ebl_ihub\`, the `.cmd` files and `requirements.txt` with the new ones. Keep `config.local.json` and `.venv`.
3. Run `Setup_iHub_Adapter.cmd` again. It's safe to repeat.
4. Start the adapter.

Saved progress stays in `%LOCALAPPDATA%\PCL_EBL_iHub_Adapter`, so an update doesn't resend old events.

## Removing it

1. Close the adapter window and delete its startup shortcut.
2. Delete the `ihub_adapter` folder and `%LOCALAPPDATA%\PCL_EBL_iHub_Adapter`.
3. Delete the `IHUB_BROKER_PASSWORD` variable (Step 5, **Delete** instead of **New**).

The kit keeps working. It never depended on the adapter.
