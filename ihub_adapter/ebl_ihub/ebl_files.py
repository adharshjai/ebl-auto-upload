"""Pull EBL job details from the files BEAMER and JEOL tools write.

Read-only, size-limited and forgiving: a strange or broken file gives fewer
details, never an exception. Nothing here returns file contents.
"""
from __future__ import annotations

import html
import os
from pathlib import Path
import re

MAX_TEXT = 2 * 1024 * 1024   # bytes read from any text file
MAX_FILES = 2000             # entries walked in one job folder
MAX_PER_KIND = 20            # files of one kind parsed

_JOB = re.compile(r"^\s*JOB\s*/\s*W\s+'([^']*)'\s*,\s*([0-9.]+)", re.I | re.M)
_LAYER = re.compile(r"^\s*LAYER\s+(\d+)\s*$", re.I | re.M)
_PATTERN = re.compile(r"^\s*P\(\s*(\d+)\s*\)\s*'([^']*)'", re.I | re.M)
_SHOT = re.compile(r"^\s*SHOT\s+([A-Z]+)\s*,\s*(\d+)", re.I | re.M)
_RESIST = re.compile(r"^\s*RESIST\s+([^\n]+)$", re.I | re.M)
_EOS = re.compile(r"^\s*EOS\s+(\d+)\s*,\s*'([^']*)'", re.I | re.M)
_STDCUR = re.compile(r"^\s*STDCUR\s+([0-9.]+)", re.I | re.M)
_OBJAPT = re.compile(r"^\s*OBJAPT\s+(\d+)", re.I | re.M)
_MACHINE = re.compile(r"^\s*;\s*MACHINE_TYPE\s*=\s*(\S+)", re.I | re.M)
_EOS_DESC = re.compile(r"<m_EOS\b[^>]*>.*?<m_Description>(.*?)</m_Description>", re.S)
_PROGRAM = re.compile(r"^PROGRAM_VERSION\s+(\S.*?)\s*$", re.M)
_V30 = re.compile(rb"^ID(.{1,40}?)\s*(JEOL\d+)\s*(V\d+\.\d+)\x00*(\d\d)-(\d\d)-(\d\d)(\d\d:\d\d:\d\d)", re.S)


def _text(path):
    try:
        with open(path, "rb") as stream:
            data = stream.read(MAX_TEXT)
        return data.decode("utf-8", errors="replace")
    except OSError:
        return None


def _num(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if number.is_integer() else number


def _strip_comments(text):
    return "\n".join(line.split(";", 1)[0] for line in text.splitlines())


def parse_jdf(text):
    body = _strip_comments(text)
    info = {}
    job = _JOB.search(body)
    if job:
        info["job_name"] = job.group(1)
        info["wafer_inch"] = _num(job.group(2))
    marks = list(_LAYER.finditer(body))
    layers = []
    for index, mark in enumerate(marks):
        end = marks[index + 1].start() if index + 1 < len(marks) else len(body)
        block = body[mark.end():end]
        layer = {"layer": int(mark.group(1))}
        if m := _PATTERN.search(block):
            layer["pattern_file"] = m.group(2)
        if m := _SHOT.search(block):
            layer["shot_pitch"] = int(m.group(2))
        if m := _RESIST.search(block):
            # RESIST sets the base dose (area dose first, in uC/cm2), not the resist material.
            layer["dose_setting"] = m.group(1).strip()
            area = _num(m.group(1).split(",")[0].strip())
            if area is not None:
                layer["area_dose_uc_cm2"] = area
        if m := _EOS.search(block):
            layer["eos_mode"] = int(m.group(1))
            layer["eos_file"] = m.group(2)
        if m := _STDCUR.search(block):
            layer["beam_current_na"] = _num(m.group(1))
        if m := _OBJAPT.search(block):
            layer["objective_aperture"] = int(m.group(1))
        layers.append(layer)
    info["layers"] = layers
    return info


def parse_v30_header(data):
    m = _V30.match(data[:128])
    if not m:
        return None
    day, month, year = (int(x) for x in m.group(4, 5, 6))
    if not (1 <= day <= 31 and 1 <= month <= 12):
        return None
    return {
        "pattern_id": m.group(1).decode("latin-1").strip(),
        "format": f"{m.group(2).decode()} {m.group(3).decode()}",
        # The header stores DD-MM-YY and a local time without a zone.
        "created_local": f"20{year:02d}-{month:02d}-{day:02d}T{m.group(7).decode()}",
    }


def _walk(folder):
    seen = 0
    for root, dirs, files in os.walk(folder, followlinks=False):
        dirs.sort()
        for name in sorted(files):
            seen += 1
            if seen > MAX_FILES:
                return
            path = Path(root) / name
            if path.is_symlink():
                continue
            yield path


def job_details(folder):
    """Return a plain dict of EBL details found in a job folder (keys match capability.EblDetails). Never raises."""
    try:
        return _job_details(Path(folder))
    except Exception:  # noqa: BLE001 - details are optional by design
        return {}


def _job_details(folder):
    if not folder.is_dir() or folder.is_symlink():
        return {}
    kinds = {}
    for path in _walk(folder):
        kinds.setdefault(path.suffix.lower(), []).append(path)
    found = {}

    jobs = []
    for path in kinds.get(".jdf", [])[:MAX_PER_KIND]:
        text = _text(path)
        if text:
            jobs.append({"file": path.relative_to(folder).as_posix(), **parse_jdf(text)})
    if jobs:
        found["jdf"] = jobs

    machines = []
    for path in kinds.get(".jdi", [])[:MAX_PER_KIND]:
        text = _text(path)
        if text and (m := _MACHINE.search(text)) and m.group(1) not in machines:
            machines.append(m.group(1))
    if machines:
        found["machine_types"] = machines

    patterns = []
    for path in kinds.get(".v30", [])[:MAX_PER_KIND]:
        try:
            with open(path, "rb") as stream:
                header = parse_v30_header(stream.read(128))
        except OSError:
            header = None
        if header:
            patterns.append({"file": path.relative_to(folder).as_posix(), **header})
    if patterns:
        found["patterns"] = patterns

    descriptions = []
    for path in kinds.get(".jobdeck", [])[:MAX_PER_KIND]:
        text = _text(path)
        for m in _EOS_DESC.finditer(text or ""):
            value = html.unescape(m.group(1)).strip()
            if value and value not in descriptions:
                descriptions.append(value)
    if descriptions:
        found["eos_descriptions"] = descriptions

    versions = []
    for path in kinds.get(".ftxt", [])[:MAX_PER_KIND]:
        text = _text(path)
        if text and (m := _PROGRAM.search(text)):
            value = m.group(1).replace("_", " ")
            if value not in versions:
                versions.append(value)
    if versions:
        found["beamer_versions"] = versions
    return found
