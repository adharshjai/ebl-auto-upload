# EBL auto-upload

Send EBL job files to the PCL database automatically after a successful write, and report each job to iHub (formerly INTERSECT).

```
Linux EBL computer (JEOL JBX-8100FS)
   └─ FTP ─▶ Windows laptop: watch folder ─▶ upload kit ─ Globus ─▶ ARC + database record
                                                └─ iHub adapter (same laptop) ─▶ iHub
```

| Folder | What it is |
|---|---|
| `example_data/` | One EBL job as BEAMER exports it (70 nA, 4-inch wafer, 2 layers) |
| `job_checker/` | Read-only check of a job folder (SDF, JDF, V30, JDI) against the VT manual rules. Run `python job_checker/check_job.py <job_folder>` |
| `manual_upload_kit/` | The lab's Windows upload kit, code only. Its machine config and upload records stay out of git. |
