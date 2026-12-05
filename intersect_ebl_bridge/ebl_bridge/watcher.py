"""Spot job folders that have finished arriving in the inbox.

Same rule as the upload kit's "folders" mode: a folder counts as finished once
its file list, sizes and timestamps stay the same for quiet_seconds.
Announced folders go in a small JSON file so a restart doesn't repeat them.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

Signature = tuple[tuple[str, int, int], ...]


def folder_signature(folder: Path) -> Signature:
    entries = []
    for root, _dirs, files in os.walk(folder):
        for name in files:
            path = Path(root, name)
            try:
                stat = path.stat()
            except OSError:
                continue  # file vanished mid-scan; next scan sees the new state
            entries.append((path.relative_to(folder).as_posix(), stat.st_size, stat.st_mtime_ns))
    return tuple(sorted(entries))


class FolderWatcher:
    def __init__(self, inbox: Path, state_file: Path, quiet_seconds: float, clock=time.time) -> None:
        self.inbox = inbox
        self.state_file = state_file
        self.quiet_seconds = quiet_seconds
        self.clock = clock
        self._lock = threading.Lock()
        self._pending: dict[str, tuple[Signature, float]] = {}
        self._announced: set[str] = set()
        self._first_run = not state_file.exists()
        if not self._first_run:
            self._announced = set(json.loads(state_file.read_text()).get('announced', []))

    def child_folders(self) -> list[Path]:
        if not self.inbox.is_dir():
            return []
        return sorted(p for p in self.inbox.iterdir() if p.is_dir() and not p.name.startswith('.'))

    def is_announced(self, name: str) -> bool:
        with self._lock:
            return name in self._announced

    def scan(self) -> list[Path]:
        """Return folders that just became ready. Call this on a timer."""
        now = self.clock()
        ready: list[Path] = []
        with self._lock:
            folders = self.child_folders()
            if self._first_run:
                # Folders already in the inbox when the bridge first starts are old jobs, not new writes.
                self._announced.update(p.name for p in folders)
                self._first_run = False
                self._save()
                return []
            seen = set()
            for folder in folders:
                name = folder.name
                seen.add(name)
                if name in self._announced:
                    continue
                signature = folder_signature(folder)
                previous = self._pending.get(name)
                if not signature or previous is None or previous[0] != signature:
                    self._pending[name] = (signature, now)
                    continue
                if now - previous[1] >= self.quiet_seconds:
                    ready.append(folder)
            for name in list(self._pending):
                if name not in seen:
                    del self._pending[name]
        return ready

    def mark_announced(self, folder: Path) -> None:
        with self._lock:
            self._announced.add(folder.name)
            self._pending.pop(folder.name, None)
            self._save()

    def _save(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix('.tmp')
        tmp.write_text(json.dumps({'announced': sorted(self._announced)}, indent=1))
        tmp.replace(self.state_file)
