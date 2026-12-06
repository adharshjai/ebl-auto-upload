# EBL automation

The lab workflow has six steps. Steps 2 to 5 are scripts.

| Step | What | Where in this repo |
|---|---|---|
| 3 | Copy the BEAMER / visualJob export from the Windows PC to the JEOL Linux PC, and fetch files back | `step3_transfer/` |

## "Let's run step 3"

The user says this when they sit at the Windows PC and want help setting up or running step 3.

- Walk them through `step3_transfer/README.md`, one step at a time: Setup, `probe`, fill `config.local.json`, `check --trust-host` (SFTP), `check`, `plan`, then `send`.
- You can't reach that PC from a cloud session unless they attach it with Remote Control. Otherwise give them one command at a time and ask for the output.
- Ask for the JEOL PC's IP address, user name and the two remote folder paths. Never guess them. Never ask for the password in chat.
- Always run `plan` and let the user read it before `send`.
- `Start_Step3_UI.cmd` opens a local browser page (`step3_ui.py`, `ui/index.html`) that does the same steps with buttons. Offer it if they prefer that to commands.
- Fetching back (`list` / `fetch`, or the page's Fetch view) reads only the two configured remote folders and never replaces a local file without `--overwrite`.
- Step 3 only copies files. Do not run `schd` or anything else on the JEOL PC. That is step 4, which is not built yet.
- Not yet tried on the real instrument: the Windows `.cmd` launchers, the real JEOL FTP/SSH server, the CRLF to LF choice, and the INTERSECT service against a real broker.
