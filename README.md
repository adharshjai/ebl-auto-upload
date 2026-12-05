# EBL auto-upload

Send EBL job files to the PCL database automatically after a successful write, and report each job to ORNL's INTERSECT network, where it shows up in iHub, INTERSECT's web portal.

```
Linux EBL computer (JEOL JBX-8100FS)
   └─ FTP ─▶ Windows laptop: watch folder ─▶ upload kit ─ Globus ─▶ ARC + database record
                                                └─ iHub adapter (same laptop) ─▶ iHub
```

| Folder | What it is |
|---|---|
| `example_data/` | One EBL job as BEAMER exports it (70 nA, 4-inch wafer, 2 layers) |
| `manual_upload_kit/` | The lab's Windows upload kit, code only. Its machine config and upload records stay out of git. |
| `ihub_adapter/` | Reports kit jobs to iHub and takes `mark_ready` requests. See its README. |
