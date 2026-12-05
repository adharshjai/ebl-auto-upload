"""Read the job files BEAMER exports for the JEOL JBX-8100FS.

Values come straight from the files. Numbers keep the units the files use:
beam current in nA (STDCUR), shot pitch and doses as written in SHOT and RESIST.
Nothing here touches the EBL.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field

JOB_FILE_SUFFIXES = {'.jdf', '.sdf', '.jobdeck', '.v30', '.jdi', '.csv', '.ftxt'}


class JobFile(BaseModel):
    name: str
    size_bytes: int


class LayerInfo(BaseModel):
    jdf: str = Field(description='JDF file the layer comes from')
    layer: int
    pattern_files: list[str] = Field(default_factory=list, description='.v30 pattern files')
    shot_pitch: int | None = Field(default=None, description='SHOT value as written in the JDF')
    resist: list[float] = Field(default_factory=list, description='RESIST values as written in the JDF')
    eos_mode: int | None = None
    eos_file: str | None = Field(default=None, description="EOS condition file, e.g. '70nA_Ap6'")
    eos_description: str | None = Field(default=None, description='From the .Jobdeck, when present')
    beam_current_na: float | None = Field(default=None, description='STDCUR, in nA')
    objective_aperture: int | None = None


class JobSummary(BaseModel):
    job_id: str = Field(description='Folder name, used as the ID in every call')
    job_name: str | None = Field(default=None, description="JOB/W name in the JDF")
    magazine: str | None = Field(default=None, description='MAGAZIN name in the SDF')
    substrate_inches: float | None = None
    layer_count: int = 0
    beam_currents_na: list[float] = Field(default_factory=list)
    total_bytes: int = 0
    modified_at: datetime | None = None


class EBLJob(JobSummary):
    folder: str = Field(description='Absolute path on the bridge computer')
    files: list[JobFile] = Field(default_factory=list)
    layers: list[LayerInfo] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    def summary(self) -> JobSummary:
        return JobSummary(**{k: getattr(self, k) for k in JobSummary.model_fields})


_LAYER_RE = re.compile(r'^\s*LAYER\s+(\d+)\s*$', re.IGNORECASE)
_PATTERN_RE = re.compile(r"^\s*P\(\d+\)\s+'([^']+)'", re.IGNORECASE)
_JOB_RE = re.compile(r"^\s*JOB/W\s+'([^']*)'\s*,\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_MAGAZINE_RE = re.compile(r"^\s*MAGAZIN\s+'([^']*)'", re.IGNORECASE)


def _numbers(text: str) -> list[float]:
    return [float(x) for x in re.findall(r'-?\d+(?:\.\d+)?', text)]


def _int_or_none(values: list[float], index: int = 0) -> int | None:
    return int(values[index]) if len(values) > index else None


def parse_jdf(path: Path) -> tuple[str | None, float | None, list[LayerInfo]]:
    """Return (job name, wafer size from JOB/W, layers)."""
    job_name = wafer = None
    layers: list[LayerInfo] = []
    current: LayerInfo | None = None
    for raw in path.read_text(errors='replace').splitlines():
        line = raw.split(';', 1)[0].rstrip()
        if not line.strip():
            continue
        if m := _JOB_RE.match(line):
            job_name, wafer = m.group(1), float(m.group(2))
            continue
        if m := _LAYER_RE.match(line):
            current = LayerInfo(jdf=path.name, layer=int(m.group(1)))
            layers.append(current)
            continue
        if current is None:
            continue
        keyword, _, rest = line.strip().partition(' ')
        keyword = keyword.upper().rstrip(',')
        if m := _PATTERN_RE.match(line):
            current.pattern_files.append(m.group(1))
        elif keyword == 'SHOT':
            current.shot_pitch = _int_or_none(_numbers(rest))
        elif keyword == 'RESIST':
            current.resist = _numbers(rest)
        elif keyword == 'EOS':
            current.eos_mode = _int_or_none(_numbers(rest.split(',')[0]))
            if eos := re.search(r"'([^']*)'", rest):
                current.eos_file = eos.group(1)
        elif keyword == 'STDCUR':
            values = _numbers(rest)
            current.beam_current_na = values[0] if values else None
        elif keyword == 'OBJAPT':
            current.objective_aperture = _int_or_none(_numbers(rest))
        elif keyword == 'END':
            current = None
    return job_name, wafer, layers


def parse_sdf(path: Path) -> str | None:
    for line in path.read_text(errors='replace').splitlines():
        if m := _MAGAZINE_RE.match(line):
            return m.group(1)
    return None


def parse_jobdeck(path: Path) -> tuple[float | None, dict[tuple[str, int], str]]:
    """Return (substrate size in inches, {(jdf stem, layer id): EOS description})."""
    root = ET.parse(path).getroot()
    size = None
    if (node := root.find('.//m_Substrate/m_Size')) is not None and node.text:
        size = float(node.text)
    eos: dict[tuple[str, int], str] = {}
    for layer in root.iter():
        layer_id, jdf, desc = layer.find('m_LayerID'), layer.find('m_JDFName'), layer.find('m_EOS/m_Description')
        if layer_id is not None and jdf is not None and desc is not None and layer_id.text and jdf.text:
            eos[(jdf.text, int(layer_id.text))] = desc.text or ''
    return size, eos


def read_job(folder: Path) -> EBLJob:
    """Read one job folder. Parse problems become warnings, never exceptions."""
    folder = folder.resolve()
    files = sorted((p for p in folder.rglob('*') if p.is_file()), key=lambda p: p.as_posix().lower())
    job = EBLJob(
        job_id=folder.name,
        folder=str(folder),
        files=[JobFile(name=p.relative_to(folder).as_posix(), size_bytes=p.stat().st_size) for p in files],
    )
    job.total_bytes = sum(f.size_bytes for f in job.files)
    if files:
        job.modified_at = datetime.fromtimestamp(max(p.stat().st_mtime for p in files), tz=timezone.utc)

    def by_suffix(suffix: str) -> list[Path]:
        return [p for p in files if p.suffix.lower() == suffix]

    wafer_from_jdf = None
    for jdf in by_suffix('.jdf'):
        try:
            name, wafer, layers = parse_jdf(jdf)
        except OSError as e:
            job.warnings.append(f'{jdf.name}: {e}')
            continue
        job.job_name = job.job_name or name
        wafer_from_jdf = wafer_from_jdf or wafer
        job.layers.extend(layers)

    for sdf in by_suffix('.sdf'):
        try:
            job.magazine = job.magazine or parse_sdf(sdf)
        except OSError as e:
            job.warnings.append(f'{sdf.name}: {e}')

    for deck in by_suffix('.jobdeck'):
        try:
            size, eos = parse_jobdeck(deck)
        except (OSError, ET.ParseError, ValueError) as e:
            job.warnings.append(f'{deck.name}: {e}')
            continue
        job.substrate_inches = job.substrate_inches or size
        for layer in job.layers:
            layer.eos_description = layer.eos_description or eos.get((Path(layer.jdf).stem, layer.layer))

    job.substrate_inches = job.substrate_inches or wafer_from_jdf
    job.layer_count = len(job.layers)
    job.beam_currents_na = sorted({l.beam_current_na for l in job.layers if l.beam_current_na is not None})
    if not by_suffix('.jdf'):
        job.warnings.append('No .jdf file in this folder.')
    return job
