"""Native interactive terminals on Windows and macOS."""
from dataclasses import dataclass
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time


def console_python():
    python = Path(sys.executable)
    return python.with_name("python.exe") if python.name.lower() == "pythonw.exe" else python


def mac_terminal_script(argv):
    # One shell-quoted command inside an AppleScript string literal. Paths are
    # arguments, never interpolated as executable shell fragments.
    command = shlex.join([str(arg) for arg in argv])
    literal = '"' + command.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r") + '"'
    return 'tell application "Terminal"\nactivate\ndo script ' + literal + '\nend tell'


@dataclass
class Terminal:
    process: object = None
    launched: float = 0

    def exited(self, record):
        if self.process is not None:
            return self.process.poll() is not None
        # macOS Terminal starts the worker independently of osascript. Observe
        # the worker/result, rather than confusing launcher exit with completion.
        if record and record.get("status") not in ("RUNNING", "TRANSFERRING"):
            return True
        if record and record.get("worker_pid"):
            try:
                os.kill(record["worker_pid"], 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                pass
        return not record and time.monotonic() - self.launched > 60


def launch(plan_path, batch=False):
    argv = [str(console_python()), str(Path(__file__).with_name("ssh_bridge.py")), str(plan_path)]
    if batch:
        argv.append("--batch")
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        return Terminal(process, time.monotonic())
    if sys.platform == "win32":
        return Terminal(subprocess.Popen(argv, creationflags=subprocess.CREATE_NEW_CONSOLE), time.monotonic())
    if sys.platform == "darwin":
        subprocess.run(["osascript", "-e", mac_terminal_script(argv)], check=True,
                       capture_output=True, text=True, timeout=20)
        return Terminal(None, time.monotonic())
    raise RuntimeError("Interactive terminal launch supports Windows and macOS. Use the worker from a terminal on other systems.")
