"""Diagnostics commands — special-purpose diagnostic tools.

Migrated from: workspace/tmp/analyze_paris_colors.py

Commands:
- diagnostics analyze-colors  — Color option mapping analysis
- diagnostics read-bundle     — Read cached frontend bundle write path
"""

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from paris_ops.clients.pim_bff import PimBffClient
from paris_ops.clients.public_api import PublicApiClient
from paris_ops.runtime.output import format_output, write_state_json
from paris_ops.runtime.paths import project_root


def register(subparsers):
    """Register diagnostics subcommands."""
    parser = subparsers.add_parser(
        "diagnostics",
        help="Diagnostic tools (color analysis, bundle reading)",
    )
    diag_sub = parser.add_subparsers(dest="diagnostics_command")

    # diagnostics analyze-colors
    p = diag_sub.add_parser(
        "analyze-colors",
        help="Analyze color option mappings from PIM attribute options",
    )
    p.add_argument(
        "--attribute-id",
        default="72",
        help="Color attribute ID to analyze (default: 72)",
    )
    p.add_argument(
        "--query",
        default="",
        help="Search query filter",
    )
    p.add_argument(
        "--save",
        action="store_true",
        help="Save analysis results to state",
    )
    p.set_defaults(func=run_diagnostics_analyze_colors)

    # diagnostics read-bundle
    p = diag_sub.add_parser(
        "read-bundle",
        help="Read cached frontend bundle write path data",
    )
    p.add_argument(
        "--bundle-dir",
        default=None,
        help="Path to bundle cache directory (default: auto-detect)",
    )
    p.set_defaults(func=run_diagnostics_read_bundle)


def run_diagnostics_analyze_colors(args) -> int:
    """Execute color analysis diagnostic."""
    store = args.store
    fmt = args.format

    attribute_id = args.attribute_id

    # Auth
    public = PublicApiClient(store, save_raw_dir=getattr(args, 'save_raw_dir', None))
    auth_result = public.authenticate()
    if not auth_result.ok:
        print(format_output({"error": f"Auth failed: {auth_result.error}"}, fmt))
        return 1

    seller_id = ""
    if isinstance(auth_result.data, dict):
        jwt = auth_result.data.get("jwtPayload", {})
        seller_id = str(jwt.get("seller_id", ""))

    pim = PimBffClient(store, seller_id=seller_id, save_raw_dir=getattr(args, 'save_raw_dir', None))
    pim.set_token(public._token)

    # Fetch color options
    result = pim.search_attribute_options(attribute_id, query=args.query)
    if not result.ok:
        print(format_output({"error": f"Attribute options failed: {result.error}"}, fmt))
        return 1

    data = result.data if isinstance(result.data, dict) else {}
    options = data.get("data", [])

    # Analyze mapping
    analysis = {
        "attribute_id": attribute_id,
        "total_options": len(options),
        "query": args.query,
        "options": [],
    }

    for opt in options:
        analysis["options"].append({
            "id": opt.get("id", ""),
            "name": opt.get("name", opt.get("description", "")),
            "code": opt.get("code", ""),
            "description": opt.get("description", ""),
        })

    # Group by common patterns
    name_counts: dict[str, int] = {}
    for opt in analysis["options"]:
        name = opt["name"]
        name_counts[name] = name_counts.get(name, 0) + 1

    analysis["duplicates"] = {
        name: count for name, count in name_counts.items() if count > 1
    }

    if args.save:
        write_state_json(store, data, "pim",
                         filename=f"color-options.attribute-{attribute_id}.json")

    headers = ["Option ID", "Name", "Code", "Description"]
    rows = []
    for opt in analysis["options"]:
        rows.append([
            str(opt["id"]),
            opt["name"][:40],
            opt["code"][:20],
            opt["description"][:40],
        ])

    print(
        format_output(
            analysis,
            fmt,
            title=f"Color Options Analysis (attribute={attribute_id}, {len(options)} options)",
            headers=headers,
            rows=rows,
        )
    )
    return 0


def run_diagnostics_read_bundle(args) -> int:
    """Read cached frontend bundle write path data."""
    store = args.store
    fmt = args.format

    # Find bundle cache
    bundle_dir = None
    if args.bundle_dir:
        bundle_dir = Path(args.bundle_dir)
    else:
        # Try known locations
        candidates = [
            project_root() / "workspace" / "tmp" / "pim-bundle-cache",
            project_root() / "archive" / "frontend-bundle",
            Path.home() / "Documents" / "CodexProject" / "mercado-ops" / "paris-ops" / "workspace" / "tmp" / "pim-bundle-cache",
        ]
        for c in candidates:
            if c.exists():
                bundle_dir = c
                break

    if bundle_dir is None or not bundle_dir.exists():
        print(format_output(
            {"error": "Bundle directory not found. Use --bundle-dir to specify."},
            fmt,
        ))
        return 1

    # Find bundle write path files
    bundle_files: list[Path] = []
    for ext in ("*.json", "*.js", "*.html"):
        bundle_files.extend(bundle_dir.glob(ext))
    if not bundle_files:
        bundle_files = list(bundle_dir.rglob("*.json"))

    if not bundle_files:
        print(format_output(
            {"error": f"No JSON files found in {bundle_dir}"},
            fmt,
        ))
        return 1

    # Read and summarize each bundle file
    results = []
    api_route_pattern = re.compile(r'"(/[a-z][a-z0-9/_-]*(?:/\\{[^}]+\\}[a-z0-9/_-]*)*)"')
    for bf in sorted(bundle_files):
        try:
            raw_text = bf.read_text(encoding="utf-8", errors="replace")
            paths: list[str] = []

            # Try JSON parse first
            try:
                content = json.loads(raw_text)
                paths = _extract_api_paths(content)
            except (json.JSONDecodeError, ValueError):
                # JS/HTML file — search for API route patterns via regex
                matches = api_route_pattern.findall(raw_text)
                # Filter to known Paris API prefixes
                known_prefixes = ("/v1/", "/v2/", "/v3/", "/api/")
                paths = sorted(set(
                    m for m in matches
                    if any(m.startswith(p) for p in known_prefixes)
                ))

            results.append({
                "file": bf.name,
                "size_bytes": bf.stat().st_size,
                "api_paths_found": len(paths),
                "api_paths": paths[:15],
            })
        except Exception:
            results.append({
                "file": bf.name,
                "error": "Read error",
            })

    headers = ["File", "Size", "API Paths"]
    rows = []
    for r in results:
        rows.append([
            r.get("file", ""),
            str(r.get("size_bytes", 0)),
            "; ".join(r.get("api_paths", ["—"]))[:80],
        ])

    print(
        format_output(
            {"bundles_analyzed": len(results), "results": results},
            fmt,
            title=f"Bundle Write Path Analysis ({bundle_dir})",
            headers=headers,
            rows=rows,
        )
    )
    return 0


def _extract_api_paths(data: Any, depth: int = 0) -> list[str]:
    """Recursively extract API-like paths from bundle data."""
    paths: list[str] = []
    if depth > 5:
        return paths

    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, str) and (
                v.startswith("/api/") or v.startswith("/v1/") or v.startswith("/v2/") or v.startswith("/v3/")
            ):
                paths.append(v)
            else:
                paths.extend(_extract_api_paths(v, depth + 1))
    elif isinstance(data, list):
        for item in data[:20]:
            paths.extend(_extract_api_paths(item, depth + 1))

    return paths
