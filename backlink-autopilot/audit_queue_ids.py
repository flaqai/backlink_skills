"""检查批次账本中的 queue_id 是否跨品牌复用。"""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path


def audit(path: str | Path) -> dict:
    groups = defaultdict(set)
    rows = 0
    p = Path(path)
    if p.exists():
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            qid = item.get("queue_id") or item.get("qid")
            brand = item.get("brand")
            if qid and brand:
                groups[str(qid)].add(str(brand))
                rows += 1
    collisions = {qid: sorted(brands) for qid, brands in groups.items() if len(brands) > 1}
    return {"rows": rows, "queue_ids": len(groups), "collisions": collisions, "valid": not collisions}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("ledger")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    result = audit(args.ledger)
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result)
    return 0 if result["valid"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
