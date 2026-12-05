# EBL auto-upload

Send EBL job files to the PCL database automatically after a successful write, and report each job to iHub, the web dashboard for ORNL's INTERSECT instrument network.

```
Linux EBL computer (JEOL JBX-8100FS)
   └─ FTP ─▶ Windows laptop: watch folder ─▶ upload kit ─ Globus ─▶ ARC + database record
                                └─ EBL bridge ─ RabbitMQ ─▶ iHub
                                     └─ job_written event ─▶ transfer service
```

| Folder | What it is |
|---|---|
| `example_data/` | One EBL job as BEAMER exports it (70 nA, 4-inch wafer, 2 layers) |
| `intersect_ebl_bridge/` | INTERSECT service for the EBL: lists jobs, stages new ones, announces finished writes. See its README. |
| `manual_upload_kit/` | The lab's Windows upload kit, code only. Its machine config and upload records stay out of git. |
