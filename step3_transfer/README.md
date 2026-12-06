# Step 3: transfer the job to the JEOL Linux PC

Step 3 copies one BEAMER / visualJob export from the Windows PC to the JEOL JBX-8100FS Linux PC. It only writes files into two folders you name. It never runs a command on the JEOL PC. Compiling (`schd`) is step 4.

## What it does

| File type | Goes to | How |
|---|---|---|
| `.v30` | `remote_pattern_dir` | Binary, byte for byte |
| `.jdf` `.sdf` `.jdi` | `remote_job_dir` | Text, Windows line endings (CRLF) changed to Linux (LF) |
| `.Jobdeck` `.ftxt` `.csv`, anything else | Stays on Windows | Not sent |

Checks before and during the copy:

- The folder holds an `.sdf`, a `.jdf` and a `.v30`.
- Every file the `.sdf` and `.jdf` name is in the folder, with the same upper/lower case.
- File names use only letters, digits, `.`, `_`, `-`.
- Nothing on the JEOL PC gets replaced unless you add `--overwrite`. If one file clashes, it sends nothing.
- Each file uploads as `name.part`, gets checked, then gets its real name. The `.sdf` goes last.
- A receipt (file list, sizes, SHA-256) lands in `%LOCALAPPDATA%\EBL_Step3\receipts`.

## What you need first

Ask the tool owner for these. The script can't guess them.

1. The JEOL PC's IP address, and a network path from the Windows PC to it.
2. A user name and password on the JEOL PC.
3. The full Linux path of the pattern folder and of the job file folder.
4. Python 3.10 or newer on the Windows PC. The upload kit's Python 3.14 works.

## Install (Windows)

1. Put the `step3_transfer` folder on the Windows PC, for example `C:\EBL\step3_transfer`. Use `git clone`, or GitHub's **Code > Download ZIP**.
2. Double-click `Setup_Step3.cmd`. It builds a private `.venv`, installs `paramiko` (for SFTP) and creates `config.local.json`. Wait for `Setup complete`.
   - No internet on that PC? FTP mode needs no packages. For SFTP, download the `paramiko` wheels on another PC and follow the hint the script prints.
3. Open a Command Prompt in the folder and find the protocol:

   ```bat
   Run_Step3.cmd probe 192.168.0.10
   ```

   Use your JEOL PC's address. It reports SSH (use `sftp`) or FTP (use `ftp`). Pick `sftp` if both answer.
4. Open `config.local.json` in Notepad and fill in:

   | Setting | Example | Notes |
   |---|---|---|
   | `protocol` | `"sftp"` | From the probe |
   | `host` | `"192.168.0.10"` | |
   | `username` | `"eb0"` | |
   | `remote_pattern_dir` | `"/home/eb0/jeoleb/pattern/myuser"` | Example only. Use your tool's path. |
   | `remote_job_dir` | `"/home/eb0/jeoleb/job/myuser"` | Example only. Use your tool's path. |

   Leave the rest alone. The password never goes in this file. The script asks for it each time, or reads the `JEOL_PASSWORD` environment variable.
5. SFTP only, first time: save the JEOL PC's SSH key.

   ```bat
   Run_Step3.cmd check --trust-host
   ```

   It prints a fingerprint. Compare it with the one the JEOL PC shows, then type `yes`.
6. Test the login and the two folders:

   ```bat
   Run_Step3.cmd check
   ```

## Use

```bat
Run_Step3.cmd plan "D:\EBL_Jobs\70nA_32SQ_design_20250205"
```

```bat
Run_Step3.cmd send "D:\EBL_Jobs\70nA_32SQ_design_20250205"
```

`plan` sends nothing. Run it first and read the list. `send --verify hash` reads every file back and compares it, which takes about twice as long.

## Fetch files back from the JEOL PC

Step 3 also works the other way. You can copy files from the two JEOL folders to a folder on this PC, for example a log after step 4, or a job file someone changed on the JEOL PC.

```bat
Run_Step3.cmd list job
```

```bat
Run_Step3.cmd fetch job "D:\EBL_Jobs\from_JEOL" SQ32_LSElectrode_4in_400nm_70nA.sdf
```

- `list job` or `list pattern` shows the files in that remote folder. Sub-folders are skipped.
- `fetch` takes the remote folder, an existing local folder, then the file names. Use `--all` for every file.
- Files arrive byte for byte. Line endings stay LF, as the JEOL PC has them.
- Nothing on this PC gets replaced unless you add `--overwrite`. If one file clashes, it fetches nothing.
- It reads only from the two folders in `config.local.json`. Names with anything but letters, digits, `.`, `_`, `-` are refused.
- Each file downloads as `name.part`, gets its size checked, then gets its real name. A receipt lands next to the send receipts, named `fetch_...json`.

## Use it in the browser

Prefer buttons to commands? Double-click `Start_Step3_UI.cmd`. A page opens on this PC and does the same job: probe, settings, SSH key, login test, plan, send. Switch to **Fetch from the JEOL PC** at the top to go the other way: list a folder, tick files, pick a local folder, press **Fetch**.

- Fill in the **JEOL PC** panel and press **Save settings**. The page writes `config.local.json` for you.
- Type the password in the page. It stays in that browser tab and never reaches the disk.
- Choose the job folder, press **Check job**, read the plan, then press **Send**.
- Keep the black window open while you work. Close it (or press Ctrl+C) to stop the page.
- The page listens on `127.0.0.1` only, and only the link the window prints can use it. Don't share that link.

## Things to know

- **Line endings.** visualJob writes `.jdf` / `.sdf` with CRLF. BEAMER writes `.jdi` with LF, so the script sends LF for all three. If your JEOL software wants the files untouched, set `"convert_line_endings": false`. Confirm this on the first real job.
- **FTP sends the password unencrypted.** That is acceptable only on the instrument's private network. Use SFTP when the JEOL PC offers it.
- **Old SSH servers.** If SFTP fails with a key exchange or algorithm error, the JEOL PC's SSH is older than `paramiko` accepts. Use FTP or ask the tool owner.
- **A failed send can leave some files behind.** The error lists them. Fix the cause and rerun with `--overwrite`.

## INTERSECT / iHub service (optional)

`intersect_service.py` offers the same copy as an INTERSECT capability, `EblJobTransfer.transfer_job`, so an orchestrator can trigger step 3. It accepts only folder names inside one outbox folder.

1. Install the SDK:

   ```bat
   .venv\Scripts\python.exe -m pip install -r requirements-intersect.txt
   ```

2. Copy `intersect.example.json` to `intersect.local.json`. Fill in `outbox`, the `hierarchy` names and the broker `host` / `username`. Your iHub admin has these.
3. Set `JEOL_PASSWORD` and `INTERSECT_BROKER_PASSWORD` in the environment, then start it:

   ```bat
   .venv\Scripts\python.exe intersect_service.py
   ```

## Tests

```bash
pip install -r step3_transfer/requirements-dev.txt
```

```bash
python -m pytest step3_transfer/tests
```

The tests run real FTP and SFTP round trips against local servers with the example job.
