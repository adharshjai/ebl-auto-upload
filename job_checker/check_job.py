"""Check a JEOL JBX-8100FS job folder before it goes to the EBL computer.

Reads the SDF and JDF files in one job folder and applies the rules from the
Virginia Tech user manual (v1.4.5). It only reads files. It never talks to the
tool.

Usage:
    python check_job.py <job_folder> [--json]

Exit code: 0 = no errors, 1 = errors found, 2 = bad arguments.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

# PATH names defined in calib.men on the VT tool.
VALID_PATHS = {f"MASK{i:02d}" for i in range(7)} | {f"DIRE{i:02d}" for i in range(4)}
MULTI_CURRENT_PATHS = {"MASK05", "MASK06"}

# (EOS mode, condition file) -> acceleration voltage in kV.
CONDITIONS: dict[tuple[int, str], int] = {}
for _kv, _eos, _names in (
    (200, 10, "100pA_Ap2 1nA_Ap2 5nA_Ap2"),
    (200, 8, "1nA_Ap4 4nA_Ap4 10nA_Ap6 30nA_Ap6 50nA_Ap6 70nA_Ap6 100nA_Ap8 200nA_Ap8"),
    (100, 6, "300pA_Ap2 1.5nA_Ap2 4nA_Ap2"),
    (100, 3, "1nA_Ap4 3nA_Ap6 10nA_Ap6 30nA_Ap8 50nA_Ap8 100nA_Ap8 200nA_Ap8"),
):
    for _name in _names.split():
        CONDITIONS[(_eos, _name)] = _kv
KNOWN_CONDITION_NAMES = {name for _, name in CONDITIONS}

COND_NAME_RE = re.compile(r"^([\d.]+)(pA|nA)_Ap(\d+)$")


@dataclass
class Finding:
    level: str  # "ERROR" or "WARN"
    file: str
    line: int  # 0 = whole file or folder
    message: str

    def text(self) -> str:
        where = self.file + (f":{self.line}" if self.line else "")
        return f"{self.level:5}  {where}  {self.message}"


@dataclass
class Layer:
    number: int
    line: int
    patterns: dict[int, tuple[str, int]] = field(default_factory=dict)  # P(n) -> (file, line)
    eos: tuple[int, str, int] | None = None  # (mode, condition, line)
    stdcur: tuple[float, int] | None = None
    objapt: tuple[int, int] | None = None


class Report:
    def __init__(self) -> None:
        self.findings: list[Finding] = []

    def error(self, file: str, line: int, message: str) -> None:
        self.findings.append(Finding("ERROR", file, line, message))

    def warn(self, file: str, line: int, message: str) -> None:
        self.findings.append(Finding("WARN", file, line, message))

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.level == "ERROR"]


def read_lines(path: Path) -> list[tuple[int, str]]:
    """Return (line number, text) pairs with comments and blank lines removed."""
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    out = []
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.split(";", 1)[0].strip()
        if line:
            out.append((number, line))
    return out


def condition_current_na(name: str) -> float | None:
    m = COND_NAME_RE.match(name)
    if not m:
        return None
    value = float(m.group(1))
    return value / 1000 if m.group(2) == "pA" else value


def condition_aperture(name: str) -> int | None:
    m = COND_NAME_RE.match(name)
    return int(m.group(3)) if m else None


def find_file(folder: Path, name: str) -> tuple[Path | None, str | None]:
    """Look up a file by exact name, then ignoring case.

    Returns (path, actual_name). actual_name differs from name when only the
    letter case differs. That works on Windows but fails on the Linux EWS.
    """
    names = {p.name: p for p in folder.iterdir() if p.is_file()}
    if name in names:
        return names[name], name
    for actual, path in names.items():
        if actual.lower() == name.lower():
            return path, actual
    return None, None


def check_eos(report: Report, file: str, line: int, mode: int, cond: str) -> int | None:
    """Validate one EOS statement. Returns the kV it implies, if valid."""
    if (mode, cond) in CONDITIONS:
        return CONDITIONS[(mode, cond)]
    if cond in KNOWN_CONDITION_NAMES:
        ok = sorted(m for m, n in CONDITIONS if n == cond)
        report.error(file, line, f"EOS {mode} does not go with '{cond}'. Valid EOS mode: {' or '.join(map(str, ok))}.")
    else:
        report.error(file, line, f"Condition file '{cond}' is not in the VT list.")
    return None


def parse_sdf(report: Report, path: Path) -> dict:
    name = path.name
    info = {"jdf_refs": [], "restor": None, "warmup": None, "ffocus": [], "chipal": [], "eos": []}
    lines = read_lines(path)
    if not any(re.match(r"MAGAZIN\b", t, re.I) for _, t in lines):
        report.error(name, 0, "No MAGAZIN line.")
    if not any(re.fullmatch(r"END", t, re.I) for _, t in lines):
        report.error(name, 0, "No END line.")
    for n, t in lines:
        if m := re.match(r"JDF\s+'([^']+)'\s*,\s*(\d+)", t, re.I):
            info["jdf_refs"].append((m.group(1), int(m.group(2)), n))
        elif m := re.match(r"RESTOR\s+(\d+)", t, re.I):
            info["restor"] = int(m.group(1))
        elif m := re.match(r"WARMUP\s+(\d+)", t, re.I):
            info["warmup"] = int(m.group(1))
        elif m := re.match(r"EOS\s+(\d+)\s*,\s*'([^']+)'", t, re.I):
            info["eos"].append((int(m.group(1)), m.group(2), n))
        elif re.match(r"FFOCUS\b", t, re.I):
            info["ffocus"].append(n)
        elif m := re.match(r"CHIPAL\s+(\S+)", t, re.I):
            info["chipal"].append((m.group(1).upper(), n))
    if not info["jdf_refs"]:
        report.error(name, 0, "No JDF line. The SDF must name at least one JDF file and layer.")
    return info


def parse_jdf(report: Report, path: Path) -> dict:
    name = path.name
    info = {"path": None, "layers": {}, "assigned": [], "ffocus": [], "chipal": []}
    lines = read_lines(path)
    if not lines or not re.match(r"JOB/[WM]\s+'[^']*'\s*,", lines[0][1], re.I):
        report.error(name, lines[0][0] if lines else 0, "First line must be JOB/W or JOB/M with a name and size.")
    if not any(re.fullmatch(r"END", t, re.I) for _, t in lines):
        report.error(name, 0, "No END line.")

    in_path = False
    path_closed = False
    layer: Layer | None = None
    for n, t in lines:
        if m := re.match(r"PATH\s+(\S+)", t, re.I):
            info["path"] = (m.group(1).upper(), n)
            in_path = True
            continue
        if re.fullmatch(r"PEND", t, re.I):
            in_path = False
            path_closed = True
            continue
        if in_path:
            if re.match(r"ASSIGN\b", t, re.I):
                left = t.split("->", 1)[0]
                for p in re.findall(r"P\((\d+)\)", left, re.I):
                    info["assigned"].append((int(p), n))
            continue
        if m := re.match(r"LAYER\s+(\d+)", t, re.I):
            number = int(m.group(1))
            if number in info["layers"]:
                report.error(name, n, f"LAYER {number} is defined twice.")
            layer = Layer(number, n)
            info["layers"][number] = layer
            continue
        if re.match(r"FFOCUS\b", t, re.I):
            info["ffocus"].append(n)
        if m := re.match(r"CHIPAL\s+(\S+)", t, re.I):
            info["chipal"].append((m.group(1).upper(), n))
        if not path_closed:
            continue
        if layer is None and re.match(r"(P\(\d+\)|EOS|STDCUR|OBJAPT)\b", t, re.I):
            # A JDF with no LAYER line is one layer, number 1.
            layer = Layer(1, n)
            info["layers"][1] = layer
        if layer is None:
            continue
        if m := re.match(r"P\((\d+)\)\s+'([^']+)'", t, re.I):
            layer.patterns[int(m.group(1))] = (m.group(2), n)
        elif m := re.match(r"EOS\s+(\d+)\s*,\s*'([^']+)'", t, re.I):
            layer.eos = (int(m.group(1)), m.group(2), n)
        elif m := re.match(r"STDCUR\s+([\d.]+)", t, re.I):
            layer.stdcur = (float(m.group(1)), n)
        elif m := re.match(r"OBJAPT\s+(\d+)", t, re.I):
            layer.objapt = (int(m.group(1)), n)

    if info["path"] is None:
        report.error(name, 0, "No PATH line.")
    else:
        path_name, n = info["path"]
        if path_name not in VALID_PATHS:
            report.error(name, n, f"PATH {path_name} is not in calib.men. Use MASK00 to MASK06 or DIRE00 to DIRE03.")
        if not path_closed:
            report.error(name, n, "PATH block has no PEND.")
    if not info["layers"]:
        report.error(name, 0, "No pattern or LAYER definitions found.")
    return info


def check_layer(report: Report, folder: Path, jdf_name: str, layer: Layer) -> None:
    if not layer.patterns:
        report.error(jdf_name, layer.line, f"LAYER {layer.number} has no pattern file, such as P(1) 'file.v30'.")
    for p, (v30, n) in layer.patterns.items():
        if " " in v30:
            report.error(jdf_name, n, f"Pattern file name '{v30}' has a space.")
        path, actual = find_file(folder, v30)
        if path is None:
            report.error(jdf_name, n, f"Pattern file '{v30}' is not in the job folder.")
            continue
        if actual != v30:
            report.error(jdf_name, n, f"Pattern file is named '{actual}' on disk but '{v30}' here. Case matters on the EBL computer.")
        if path.stat().st_size == 0:
            report.error(jdf_name, n, f"Pattern file '{actual}' is empty.")
        jdi = Path(v30).with_suffix(".jdi").name
        if find_file(folder, jdi)[0] is None:
            report.warn(jdf_name, n, f"No '{jdi}' next to '{v30}'. The manual lists JDI files as part of the transfer.")

    if layer.eos is None:
        report.warn(jdf_name, layer.line, f"LAYER {layer.number} has no EOS line. The tool keeps whatever condition is loaded.")
        return
    mode, cond, n = layer.eos
    if check_eos(report, jdf_name, n, mode, cond) is None:
        return
    current = condition_current_na(cond)
    if layer.stdcur is None:
        report.warn(jdf_name, layer.line, f"LAYER {layer.number} has no STDCUR line.")
    elif current is not None and abs(layer.stdcur[0] - current) > 1e-9:
        report.error(jdf_name, layer.stdcur[1], f"STDCUR {layer.stdcur[0]:g} does not match '{cond}' ({current:g} nA).")
    aperture = condition_aperture(cond)
    if layer.objapt is None:
        report.warn(jdf_name, layer.line, f"LAYER {layer.number} has no OBJAPT line.")
    elif aperture is not None and layer.objapt[0] != aperture:
        report.error(jdf_name, layer.objapt[1], f"OBJAPT {layer.objapt[0]} does not match '{cond}' (aperture {aperture}).")


def check_job(folder: Path) -> Report:
    report = Report()
    folder = Path(folder)
    if not folder.is_dir():
        report.error(str(folder), 0, "Not a folder.")
        return report
    if " " in folder.name:
        report.error(folder.name, 0, "Job folder name has a space. The EBL computer does not accept spaces.")

    files = [p for p in folder.iterdir() if p.is_file()]
    for p in files:
        if " " in p.name and p.suffix.lower() in {".sdf", ".jdf", ".v30", ".jdi"}:
            report.error(p.name, 0, "File name has a space.")
    sdfs = [p for p in files if p.suffix.lower() == ".sdf"]
    if not sdfs:
        report.error(folder.name, 0, "No SDF file in the job folder.")
        return report
    if not any(p.suffix.lower() == ".jdf" for p in files):
        report.error(folder.name, 0, "No JDF file in the job folder.")

    jdf_cache: dict[str, dict] = {}
    for sdf_path in sorted(sdfs):
        sdf = parse_sdf(report, sdf_path)
        used: list[tuple[str, Layer]] = []
        ffocus = [(sdf_path.name, n) for n in sdf["ffocus"]]
        chipal = [(sdf_path.name, v, n) for v, n in sdf["chipal"]]
        paths: list[tuple[str, str, int]] = []
        kvs: set[int] = set()
        conds: set[str] = set()
        seen: set[str] = set()

        for mode, cond, n in sdf["eos"]:
            kv = check_eos(report, sdf_path.name, n, mode, cond)
            if kv:
                kvs.add(kv)
                conds.add(cond)

        for jdf_base, layer_no, n in sdf["jdf_refs"]:
            if " " in jdf_base:
                report.error(sdf_path.name, n, f"JDF name '{jdf_base}' has a space.")
            wanted = jdf_base + ".jdf"
            path, actual = find_file(folder, wanted)
            if path is None:
                report.error(sdf_path.name, n, f"JDF file '{wanted}' is not in the job folder.")
                continue
            if actual != wanted:
                report.error(sdf_path.name, n, f"JDF file is named '{actual}' on disk but '{wanted}' here. Case matters on the EBL computer.")
            if actual not in jdf_cache:
                jdf_cache[actual] = parse_jdf(report, path)
                jdf = jdf_cache[actual]
                defined = {p for layer in jdf["layers"].values() for p in layer.patterns}
                for p, line in jdf["assigned"]:
                    if p not in defined:
                        report.error(actual, line, f"ASSIGN uses P({p}) but no layer defines it.")
            if actual not in seen:
                seen.add(actual)
                jdf = jdf_cache[actual]
                ffocus += [(actual, line) for line in jdf["ffocus"]]
                chipal += [(actual, v, line) for v, line in jdf["chipal"]]
                if jdf["path"]:
                    paths.append((actual, *jdf["path"]))
            jdf = jdf_cache[actual]
            layer = jdf["layers"].get(layer_no)
            if layer is None:
                have = ", ".join(map(str, sorted(jdf["layers"]))) or "none"
                report.error(sdf_path.name, n, f"Layer {layer_no} is not in '{actual}'. Layers there: {have}.")
                continue
            if not any(layer is l for _, l in used):
                used.append((actual, layer))

        for jdf_name, layer in used:
            check_layer(report, folder, jdf_name, layer)
            if layer.eos and (layer.eos[0], layer.eos[1]) in CONDITIONS:
                kvs.add(CONDITIONS[(layer.eos[0], layer.eos[1])])
                conds.add(layer.eos[1])

        if len(kvs) > 1:
            report.error(sdf_path.name, 0, "The job mixes 100 kV and 200 kV condition files.")
        if len(conds) > 1:
            listed = ", ".join(sorted(conds))
            for jdf_name, path_name, line in paths:
                if path_name not in MULTI_CURRENT_PATHS:
                    report.error(jdf_name, line, f"The job uses several currents ({listed}). PATH must be MASK05 or MASK06, not {path_name}.")
            if sdf["restor"] != 1:
                report.warn(sdf_path.name, 0, "The job switches condition files but the SDF has no RESTOR 1.")
            if sdf["warmup"] is None:
                report.warn(sdf_path.name, 0, "The job switches condition files but the SDF has no WARMUP line. The manual uses WARMUP 20.")

        bad_chipal = [(f, v, n) for f, v, n in chipal if v in {"1", "V1"}]
        if ffocus and bad_chipal:
            f, v, n = bad_chipal[0]
            report.error(f, n, f"CHIPAL {v} together with FFOCUS fails the schd compile.")

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check a JEOL JBX-8100FS job folder (read-only).")
    parser.add_argument("folder", type=Path, help="job folder with the SDF, JDF, V30 and JDI files")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args(argv)

    report = check_job(args.folder)
    ok = not report.errors
    if args.json:
        print(json.dumps({"ok": ok, "findings": [vars(f) for f in report.findings]}, indent=2))
    else:
        for f in report.findings:
            print(f.text())
        warns = len(report.findings) - len(report.errors)
        print(f"{'PASS' if ok else 'FAIL'}: {len(report.errors)} error(s), {warns} warning(s) in {args.folder.name}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
