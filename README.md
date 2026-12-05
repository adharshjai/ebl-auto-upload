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
| `step3_transfer/` | Step 3 of the write workflow: copy a job from the Windows PC to the JEOL Linux PC. See its README. |
| `manual_upload_kit/` | The lab's Windows upload kit, code only. Its machine config and upload records stay out of git. |
