# One-Way Redacted Export (`export`)

```bash
uv run python apps/marketing/spd export --batch <batch-id>
```

Generates shareable, redacted read-only artifacts from `data/local/spd.sqlite3` into `data/exports/<batch-id>/`:
- `复盘.md` — Per-brand and per-round counts, receipt breakdown, pending follow-ups, and scheduled public checks.
- `复盘.md` — also includes stage and AV/Skydive stage metrics.
- `逐站明细.csv` — Formula-injection-safe (`safe_cell`) UTF-8-BOM spreadsheet of every job, including stage, duplicate check, submit observation, problem type, verification kind, closing state, follow-up, and AV/Skydive counters.
- `summary.json` — Machine-readable redacted summary with `stage`, `counts`, and `verification` counters (AV detected/calls/interaction attempts/interactions/passed/seconds; Skydive dispatches/passes/seconds).

`data/local/spd.sqlite3` itself remains strictly local and is never copied into `data/exports/`.
