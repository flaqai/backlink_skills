"""Package launcher so `uv run python apps/marketing/spd <cmd>` works directly."""

from __future__ import annotations

from index import main

if __name__ == "__main__":
    raise SystemExit(main())
