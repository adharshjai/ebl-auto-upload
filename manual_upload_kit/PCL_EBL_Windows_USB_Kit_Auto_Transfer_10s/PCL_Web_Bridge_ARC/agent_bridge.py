"""Optional PclAgent subprocess adapter; no agent imports or network on launch.

Only an operator-owned local config selects the executable/source/catalog paths.
The browser cannot submit commands, paths, keys, Teams jobs, or tool names.
"""
import json
import os
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent


def config_path():
    root = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".local/share")))
    return root / "PCL_Web_Bridge" / "agent.json"


class PclAgentBridge:
    def __init__(self, path=None, runner=subprocess.run):
        self.path = Path(path) if path else config_path()
        self.runner = runner

    def configuration(self):
        if not self.path.is_file():
            raise ValueError("PclAgent is not connected: run Configure_PclAgent.py on this computer. No AI answer was generated.")
        if self.path.stat().st_size > 16384:
            raise ValueError("Invalid local PclAgent configuration.")
        cfg = json.loads(self.path.read_text(encoding="utf-8"))
        if set(cfg) - {"python", "source", "catalog_database", "report_rag_enabled"}:
            raise ValueError("Unknown PclAgent setting. Do not store API keys in agent.json.")
        for field in ("python", "source"):
            if not isinstance(cfg.get(field), str) or not Path(cfg[field]).is_absolute():
                raise ValueError("Configure absolute PclAgent Python and source paths locally.")
        if not Path(cfg["python"]).is_file() or not (Path(cfg["source"]) / "src/pcl_agent/arc.py").is_file():
            raise ValueError("Configured PclAgent environment/source is missing. Run its isolated setup first.")
        if cfg.get("catalog_database") and not Path(cfg["catalog_database"]).is_absolute():
            raise ValueError("Configure an absolute local catalog path.")
        if type(cfg.get("report_rag_enabled", False)) is not bool:
            raise ValueError("report_rag_enabled must be a boolean.")
        return cfg

    def require_configured(self):
        self.configuration()

    def invoke(self, action, **data):
        cfg = self.configuration()
        request = dict(action=action, configuration=cfg, **data)
        body = json.dumps(request, ensure_ascii=True, allow_nan=False)
        if len(body) > 512 * 1024:
            raise ValueError("Too much evidence for one Agent request.")
        environment = dict(os.environ, PYTHONUTF8="1", PYTHONUNBUFFERED="1", OPENAI_AGENTS_DISABLE_TRACING="1")
        # This is the PclAgent specialist only, NOT `pcl-agent ask`, the Teams
        # worker, MCP simulation tools, or a shell supplied by a browser.
        try:
            reply = self.runner([cfg["python"], "-I", str(HERE / "agent_worker.py")], input=body,
                capture_output=True, text=True, encoding="utf-8", timeout=210,
                env=environment, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        except subprocess.TimeoutExpired:
            raise ValueError("PclAgent timed out. No simulation or transfer was started; no automatic retry.") from None
        except OSError:
            raise ValueError("Could not start the configured PclAgent Python environment.") from None
        if len(reply.stdout) > 1024 * 1024:
            raise ValueError("PclAgent returned an oversized response.")
        try:
            result = json.loads(reply.stdout)
        except (ValueError, TypeError):
            raise ValueError("PclAgent returned an invalid response. Check its isolated dependencies; private logs are not exposed.") from None
        if not isinstance(result, dict):
            raise ValueError("Invalid PclAgent result.")
        if reply.returncode or result.get("error"):
            # Worker errors are controlled messages, never stderr/exception text.
            code = result.get("code")
            messages = {"key": "Set an ARC API key in the backend process environment, not in the webpage.",
                "dependencies": "PclAgent dependencies are not installed in the configured environment.",
                "catalog": "The report catalog is unavailable or incompatible. Globus metadata search remains available.",
                "arc": "The ARC model request failed. Check access, quota, endpoint and credentials locally.",
                "citations": "PclAgent returned an unsupported citation; the answer was withheld."}
            raise ValueError(messages.get(code, "PclAgent could not complete this read-only request. No simulation or transfer was started."))
        if not isinstance(result, dict):
            raise ValueError("Invalid PclAgent result.")
        return result

    def probe(self):
        return self.invoke("probe")

    def candidates(self, question):
        return self.invoke("candidates", question=question).get("candidates", [])

    def answer(self, question, metadata, reports):
        return self.invoke("answer", question=question, metadata=metadata, authorized_reports=reports)
