#!/usr/bin/env python3
"""One-off Phase 0 catalog_model backfill runner."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _bootstrap_src() -> None:
    here = Path(__file__).resolve().parent.parent
    src = here / "src"
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Phase 0 one-off backfill from catalog_structure to catalog_model"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write generated catalog_model blocks into product.json files",
    )
    parser.add_argument(
        "--product-key",
        action="append",
        dest="product_keys",
        help="Limit run to one or more product keys",
    )
    args = parser.parse_args(argv)

    _bootstrap_src()

    from core.catalog_model_backfill import run_phase0_catalog_model_backfill

    report = run_phase0_catalog_model_backfill(
        product_keys=args.product_keys,
        apply=args.apply,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
