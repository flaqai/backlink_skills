# Candidate Discovery & Async Screening (`recon`)

```bash
# Search public directories via Brave + curated GitHub/HTML lists
uv run python apps/marketing/spd recon search --batch <batch-id> --curated

# Harvest only the curated GitHub/HTML lists without Brave queries
uv run python apps/marketing/spd recon search --batch <batch-id> --curated-only

# Import custom or Semrush CSV/XLSX candidate list (relative path inside apps/marketing/spd)
uv run python apps/marketing/spd recon import --file data/custom_sites.csv

# Import legacy submitted-domain history (CSV, multi-sheet XLSX, or workspace directory)
uv run python apps/marketing/spd recon import-history --brand <Brand> --file data/legacy_history.xlsx
uv run python apps/marketing/spd recon import-history --brand <Brand> --dir data/legacy_workspace

# Asynchronously probe unscreened / due-retry candidates (HTTP/2 pool, unified proxy, IPv4+IPv6 SSRF guard)
uv run python apps/marketing/spd recon probe --limit 60 --concurrency 32

# Show screening summary from local SQLite
uv run python apps/marketing/spd recon status
```

## Screening Verdict Rules
- `candidate`: Product submission form detected with explicit free submission signal and non-placeholder form action.
- `review`: Product form without explicit free signal, mixed paid/free signals, or submit link/SPA requiring live check.
- `exclude`: Mandatory payment, mandatory reciprocal backlink/badge, mandatory affiliate enrollment, guest-post-only, text-only (no outbound link), closed submissions, or placeholder endpoint.
- `retry`: Transient network/HTTP error; scheduled with exponential backoff (max 4 attempts before `unavailable`).
- Temporary closure / paused free-plan notices (`temporarily closed`, `free plan closed`, `reopening soon`, `暂时关闭`) route to `retry` instead of permanent `exclude`.
- Operator Zone `sources` extensions contribute Brave `queries`, additional `curated_html` lists, and `exclude_hosts` filtering for both search and CSV/XLSX import.
- Legacy history import skips rows whose `Brand`/`品牌` column does not match the target brand and rows explicitly marked `not attempted`/`尚未开始`/`candidate`/`queued`.
