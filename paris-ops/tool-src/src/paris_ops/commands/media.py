"""Media commands — upload temp media, patch product, verify.

Migrated from: workspace/tmp/paris_add_missing_variants.py

Commands:
- media upload-temp    — POST /api/medias/upload-temp (dry-run by default)
- media patch-product  — PATCH /api/products/{id} (dry-run by default, requires --apply)
- media verify         — Verify media state via public API /v2/products/{id}

All write operations default to dry-run. Must pass --apply to execute.
"""

from datetime import datetime, timezone
import math
from pathlib import Path
import dataclasses

from paris_ops.clients.pim_bff import PimBffClient
from paris_ops.clients.public_api import PublicApiClient
from paris_ops.models.result import MediaResult
from paris_ops.runtime.output import format_output, write_state_json

# Serial patch constants
_SERIAL_VERIFY_DELAY_DEFAULT = 2


def register(subparsers):
    """Register media subcommands."""
    parser = subparsers.add_parser("media", help="Media/image operations")
    media_sub = parser.add_subparsers(dest="media_command")

    # media upload-temp
    p = media_sub.add_parser(
        "upload-temp",
        help="Upload image(s) to PIM temp storage (POST /api/medias/upload-temp)",
    )
    p.add_argument(
        "image_paths", nargs="*",
        help="One or more image file paths (JPEG/PNG/GIF/WebP)",
    )
    p.add_argument("--filename", default=None, help="Override filename (single file only)")
    p.add_argument(
        "--manifest", type=str, default=None,
        help="Path to text/JSON file listing image paths (one per line, or JSON array)",
    )
    p.add_argument(
        "--dir", type=str, default=None,
        help="Upload all images in a directory",
    )
    p.add_argument(
        "--glob", type=str, default=None,
        help="Glob pattern filter when using --dir (e.g. '*.jpg' or '**/*.png')",
    )
    p.add_argument(
        "--batch-size", type=int, default=10,
        help="Max files per batch (default: 10)",
    )
    p.add_argument(
        "--max-total-bytes", type=int, default=10485760,
        help="Max bytes per batch (default: 10485760 = 10MB). Also the max single file size.",
    )
    p.add_argument(
        "--resume-from", type=str, default=None,
        help="JSON file with already-uploaded results to skip",
    )
    p.add_argument(
        "--only-failed-from", type=str, default=None,
        help="Re-upload only failed files from a previous run",
    )
    p.add_argument(
        "--fail-fast", action="store_true",
        help="Abort immediately on first batch failure (default: keep going)",
    )
    p.add_argument(
        "--keep-going", action="store_true",
        help="Continue on batch failure (default behavior)",
    )
    p.add_argument(
        "--http-timeout", type=int, default=30,
        help="HTTP request timeout in seconds (default: 30)",
    )
    p.add_argument(
        "--apply",
        action="store_true",
        help="Actually upload (default: dry-run, just show file info)",
    )
    p.add_argument(
        "--save",
        action="store_true",
        help="Save temp URL to state",
    )
    p.set_defaults(func=run_media_upload_temp)

    # media patch-product
    p = media_sub.add_parser(
        "patch-product",
        help="Patch product media via BFF (PATCH /api/products/{id})",
    )
    p.add_argument("product_id", help="PIM product ID")
    p.add_argument(
        "--payload",
        help="Path to JSON payload file (or inline JSON string)",
    )
    p.add_argument(
        "--apply",
        action="store_true",
        help="Actually execute the patch (default: dry-run)",
    )
    p.add_argument(
        "--save",
        action="store_true",
        help="Save before/after snapshots to state",
    )
    p.add_argument("--allow-partial-variants", action="store_true",
        help="Allow partial variants payload (DANGER: may delete existing variants)")
    p.add_argument("--allow-incomplete-product", action="store_true",
        help="Allow patches with incomplete product context (DANGER)")
    p.add_argument("--target-sku", action="append", default=[], dest="target_skus",
        help="Target specific SKU(s) for media patching (may repeat). "
             "When set, only these SKUs' medias are changed; other variants' medias are auto-filled from live product.")
    p.add_argument("--verify-delay", type=int, default=_SERIAL_VERIFY_DELAY_DEFAULT,
        help="Seconds to wait before verify after each PATCH (default: {}).".format(_SERIAL_VERIFY_DELAY_DEFAULT))
    p.set_defaults(func=run_media_patch_product)

    # media verify
    p = media_sub.add_parser(
        "verify",
        help="Verify media state (GET /v2/products/{id})",
    )
    p.add_argument("product_id", help="Product ID to verify")
    p.add_argument(
        "--save",
        action="store_true",
        help="Save verification result to state",
    )
    p.set_defaults(func=run_media_verify)


def _ensure_public_client(store: str, save_raw_dir: str | None = None) -> tuple[PublicApiClient, str]:
    """Get authenticated public API client.

    Returns:
        (client, seller_id) — seller_id from the auth JWT payload.
    """
    client = PublicApiClient(store, save_raw_dir=save_raw_dir)
    result = client.authenticate()
    if not result.ok:
        raise RuntimeError(f"Auth failed: {result.error}")
    seller_id = ""
    if isinstance(result.data, dict):
        jwt = result.data.get("jwtPayload", {})
        seller_id = str(jwt.get("seller_id", ""))
    return client, seller_id


def _ensure_pim_client(store: str, public: PublicApiClient, save_raw_dir: str | None = None, seller_id: str | None = None, http_timeout: int = 30) -> PimBffClient:
    """Get authenticated PIM BFF client."""
    if not seller_id and public._token:
        # Extract seller_id from first auth result (no second call)
        pass
    if not seller_id:
        # No cached seller_id — need one more call
        auth_result = public.authenticate()
        if auth_result.ok and isinstance(auth_result.data, dict):
            jwt = auth_result.data.get("jwtPayload", {})
            seller_id = str(jwt.get("seller_id", ""))

    pim = PimBffClient(store, seller_id=seller_id, save_raw_dir=save_raw_dir, http_timeout=http_timeout)
    pim.set_token(public._token)
    return pim


# ── Helpers ──────────────────────────────────────────────────────────


def _detect_mime(path: Path) -> str:
    """Detect MIME type from file extension."""
    ext = path.suffix.lower()
    if ext in (".jpg", ".jpeg"):
        return "image/jpeg"
    if ext == ".png":
        return "image/png"
    if ext == ".gif":
        return "image/gif"
    if ext == ".webp":
        return "image/webp"
    return "image/jpeg"


def _collect_image_paths(args) -> list[Path]:
    """Collect, deduplicate, and validate image file paths from all sources.

    Sources (in order):
    - ``image_paths`` positional args
    - ``--manifest`` (text file: one per line, or JSON array)
    - ``--dir`` (optionally filtered by ``--glob``)

    Returns:
        List of resolved absolute Paths, preserving input order, deduplicated.
    """
    import json

    result: list[Path] = []
    seen_paths: set[str] = set()

    def _add(path: Path) -> None:
        resolved = path.resolve()
        key = str(resolved)
        if key not in seen_paths:
            seen_paths.add(key)
            result.append(resolved)

    # 1. Positional args
    for p in args.image_paths or []:
        path = Path(p)
        if not path.exists():
            raise FileNotFoundError(f"Image not found: {path}")
        _add(path)

    # 2. Manifest file
    if args.manifest:
        manifest_path = Path(args.manifest)
        if not manifest_path.exists():
            raise FileNotFoundError(f"Manifest not found: {manifest_path}")
        raw = manifest_path.read_text(encoding="utf-8").strip()
        if not raw:
            raise ValueError(f"Manifest file is empty: {manifest_path}")
        # Try JSON array first
        try:
            entries = json.loads(raw)
            if not isinstance(entries, list):
                raise ValueError(f"Manifest JSON must be an array, got {type(entries).__name__}")
        except json.JSONDecodeError:
            # One path per line
            entries = [line.strip() for line in raw.splitlines() if line.strip()]
        for entry in entries:
            path = Path(str(entry))
            if not path.exists():
                raise FileNotFoundError(f"Image from manifest not found: {path}")
            _add(path)

    # 3. Directory
    if args.dir:
        dir_path = Path(args.dir)
        if not dir_path.is_dir():
            raise NotADirectoryError(f"Not a directory: {dir_path}")
        if args.glob:
            candidates = sorted(dir_path.glob(args.glob))
        else:
            candidates = sorted(dir_path.iterdir())
        for child in candidates:
            if child.is_file():
                # Skip non-image extensions
                ext = child.suffix.lower()
                if ext in (".jpg", ".jpeg", ".png", ".gif", ".webp"):
                    _add(child)

    # 4. Result list is already in input order (deduplicated during collection)

    if not result:
        raise ValueError(
            "No images found. Provide paths, --manifest, or --dir."
        )

    return result


def _split_batches(
    files: list[tuple[Path, int]], batch_size: int, max_bytes: int
) -> list[list[tuple[Path, int]]]:
    """Split files into batches by count and total bytes.

    Args:
        files: List of (path, size_bytes) tuples.
        batch_size: Max files per batch.
        max_bytes: Max total bytes per batch.

    Returns:
        List of batches, each a list of (path, size_bytes).

    Raises:
        ValueError: If a single file exceeds max_bytes.
    """
    batches: list[list[tuple[Path, int]]] = []
    current_batch: list[tuple[Path, int]] = []
    current_bytes = 0

    for entry in files:
        path, size = entry
        if size > max_bytes:
            raise ValueError(
                f"File {path} ({size} bytes) exceeds max-total-bytes "
                f"({max_bytes}). Try: --max-total-bytes {math.ceil(size * 1.1)}"
            )

        # Start new batch if current would exceed limits
        if current_batch and (
            len(current_batch) >= batch_size
            or current_bytes + size > max_bytes
        ):
            batches.append(current_batch)
            current_batch = []
            current_bytes = 0

        current_batch.append(entry)
        current_bytes += size

    if current_batch:
        batches.append(current_batch)

    return batches


def _extract_temp_urls(data_raw: object) -> list[str]:
    """Extract temp URLs from various response shapes.

    Supports:
    - ``list[str]``
    - ``{\"results\": [...]}``
    - ``{\"url\": \"...\"}``
    - ``{\"tempUrl\": \"...\"}``
    """
    temp_urls: list[str] = []

    if isinstance(data_raw, list):
        temp_urls = [u for u in data_raw if isinstance(u, str) and u.startswith("http")]
    elif isinstance(data_raw, dict):
        if "results" in data_raw and isinstance(data_raw["results"], list):
            temp_urls = [u for u in data_raw["results"] if isinstance(u, str) and u.startswith("http")]
        elif "url" in data_raw and isinstance(data_raw["url"], str) and data_raw["url"].startswith("http"):
            temp_urls = [data_raw["url"]]
        elif "tempUrl" in data_raw and isinstance(data_raw["tempUrl"], str) and data_raw["tempUrl"].startswith("http"):
            temp_urls = [data_raw["tempUrl"]]

    return temp_urls


def _is_transient(status_code: int) -> bool:
    """Check if a status code indicates a transient failure worth retrying.

    Transient: connection error (0), 408 Request Timeout, 429 Too Many Requests,
    500 Internal Server Error, 502 Bad Gateway, 503 Service Unavailable, 504 Gateway Timeout.

    Non-transient: 400 Bad Request, 401 Unauthorized, 403 Forbidden.
    """
    if status_code == 0:  # Connection/network error
        return True
    return status_code in (408, 429, 500, 502, 503, 504)


# ── Media comparison helpers (for changed-media detection) ───────────


def _variant_sku(v: dict) -> str:
    """Extract SKU identifier from a variant dict."""
    return v.get("skuSeller") or v.get("sku") or v.get("skuId") or v.get("id") or ""


def _medias_by_position(medias: list) -> dict[int, dict]:
    """Build {position: media_obj} from a medias list."""
    result: dict[int, dict] = {}
    for m in medias:
        pos = m.get("position")
        if pos is not None:
            result[int(pos)] = m
    return result


def _medias_differ(payload_medias, live_medias) -> bool:
    """Check if two medias lists differ meaningfully (count or content).

    Safely handles None lists (treated as empty list).
    """
    if payload_medias is None:
        payload_medias = []
    if live_medias is None:
        live_medias = []
    if len(payload_medias) != len(live_medias):
        return True
    payload_by_pos = _medias_by_position(payload_medias)
    live_by_pos = _medias_by_position(live_medias)
    if set(payload_by_pos.keys()) != set(live_by_pos.keys()):
        return True
    for pos, p_med in payload_by_pos.items():
        l_med = live_by_pos.get(pos, {})
        p_src = p_med.get("src", "") or p_med.get("url", "") or ""
        l_src = l_med.get("src", "") or l_med.get("url", "") or ""
        if p_src != l_src:
            return True
    return False


def _detect_changed_media_skus(
    live_variants: list[dict],
    payload_variants: list[dict],
) -> list[str]:
    """Return list of SKUs whose medias differ between payload and live.

    Compares each payload variant's medias against the matching live
    variant by SKU identity. Only SKUs present in *both* are compared;
    extra payload-only SKUs are ignored (they may be new variants, not
    media changes). Returns sorted unique list.
    """
    live_by_sku: dict[str, dict] = {}
    for v in live_variants:
        sku = _variant_sku(v)
        if sku:
            live_by_sku[sku] = v

    changed: set[str] = set()
    for pv in payload_variants:
        sku = _variant_sku(pv)
        if not sku or sku not in live_by_sku:
            continue
        live_v = live_by_sku[sku]
        live_medias = live_v.get("medias", [])
        payload_medias = pv.get("medias", [])
        if _medias_differ(payload_medias, live_medias):
            changed.add(sku)

    return sorted(changed)


def _build_serial_payload(
    live_data: dict,
    payload: dict,
    target_sku: str,
) -> dict:
    """Build a per-attempt payload for serial SKU patching.

    Takes the live product data and original payload. Returns a new
    payload where only *target_sku*'s medias come from the original
    payload; all other SKUs' medias are set to their live values.
    Product-level fields come from the original payload.
    """
    import copy

    live_by_sku: dict[str, dict] = {}
    for v in live_data.get("variants", []):
        sku = _variant_sku(v)
        if sku:
            live_by_sku[sku] = v

    payload_by_sku: dict[str, dict] = {}
    for v in payload.get("variants", []):
        sku = _variant_sku(v)
        if sku:
            payload_by_sku[sku] = v

    merged_variants: list[dict] = []
    for v in live_data.get("variants", []):
        sku = _variant_sku(v)
        if not sku:
            merged_variants.append(copy.deepcopy(v))
            continue
        if sku == target_sku and sku in payload_by_sku:
            merged_variants.append(copy.deepcopy(payload_by_sku[sku]))
        elif sku in payload_by_sku:
            # Use payload variant but override medias with live values
            pv = copy.deepcopy(payload_by_sku[sku])
            pv["medias"] = copy.deepcopy(v.get("medias", []))
            merged_variants.append(pv)
        else:
            merged_variants.append(copy.deepcopy(v))

    result = copy.deepcopy(payload)
    result["variants"] = merged_variants
    # Also merge product-level from live if payload is incomplete
    product_field_overrides = ["name", "sellerSku", "familyId", "category", "attributes"]
    product_dict = result.get("product", result)
    for f in product_field_overrides:
        if f not in product_dict or not product_dict.get(f):
            live_val = live_data.get(f)
            if live_val is not None and f in product_dict:
                product_dict[f] = live_val
    return result


def _verify_sku_medias(
    sku: str,
    expected_medias: list[dict],
    after_data: dict,
) -> dict:
    """Verify a target SKU's medias after a PATCH attempt.

    Args:
        sku: Target SKU to verify.
        expected_medias: The medias list we expect to see.
        after_data: Live product data from GET /v2/products/{id}.

    Returns:
        A dict with verification results:
        - sku: str
        - converged: bool (all expected medias present with correct positions)
        - expected_count: int
        - actual_count: int
        - missing_positions: list[int] (positions expected but missing)
        - extra_positions: list[int] (positions present but not expected)
        - matched_positions: list[dict] (pos, expected_src, actual_src)
    """
    after_variants = after_data.get("variants", []) if after_data else []
    actual_variant = None
    for v in after_variants:
        if _variant_sku(v) == sku:
            actual_variant = v
            break

    if actual_variant is None:
        return {
            "sku": sku,
            "converged": False,
            "error": f"SKU {sku} not found in live product after PATCH",
            "expected_count": len(expected_medias),
            "actual_count": 0,
            "missing_positions": [],
            "extra_positions": [],
            "matched_positions": [],
        }

    actual_medias = actual_variant.get("medias", [])
    expected_by_pos = _medias_by_position(expected_medias)
    actual_by_pos = _medias_by_position(actual_medias)

    expected_positions = set(expected_by_pos.keys())
    actual_positions = set(actual_by_pos.keys())

    missing_positions = sorted(expected_positions - actual_positions)
    extra_positions = sorted(actual_positions - expected_positions)

    matched_positions = []
    for pos in sorted(expected_positions & actual_positions):
        expected_src = expected_by_pos[pos].get("src", "") or expected_by_pos[pos].get("url", "") or ""
        actual_src = actual_by_pos[pos].get("src", "") or actual_by_pos[pos].get("url", "") or ""
        matched_positions.append({
            "position": pos,
            "expected_src": expected_src[:80],
            "actual_src": actual_src[:80],
            "match": expected_src == actual_src,
        })

    converged = (
        len(missing_positions) == 0
        and len(extra_positions) == 0
    )
    # Note: src URL equality is NOT checked as a convergence criterion.
    # PATCH payload uses temp URLs (temp/product-medias/...) while the
    # Public API returns permanent CDN URLs (product-medias/...).
    # Exact string match would falsely flag successful patches as failures.

    return {
        "sku": sku,
        "converged": converged,
        "expected_count": len(expected_medias),
        "actual_count": len(actual_medias),
        "missing_positions": missing_positions,
        "extra_positions": extra_positions,
        "matched_positions": matched_positions,
        "statusApproval": actual_variant.get("statusApproval", ""),
    }


# ── Command handler ──────────────────────────────────────────────────


def run_media_upload_temp(args) -> int:
    """Execute media upload-temp command with multi-file batch support."""
    store = args.store
    fmt = args.format

    # --- Dry-run mode (no API calls) ---
    if not args.apply:
        # Collect paths (but don't fail on missing files in dry-run mode for convenience)
        try:
            paths = _collect_image_paths(args)
        except (FileNotFoundError, NotADirectoryError, ValueError) as e:
            print(format_output({"error": str(e), "dry_run": True}, fmt))
            return 1

        file_infos = []
        total_bytes = 0
        for path in paths:
            st = path.stat()
            file_infos.append({
                "path": str(path),
                "filename": path.name,
                "size_bytes": st.st_size,
                "mime": _detect_mime(path),
            })
            total_bytes += st.st_size

        try:
            batches = _split_batches(
                [(p, p.stat().st_size) for p in paths],
                args.batch_size,
                args.max_total_bytes,
            )
        except ValueError as e:
            print(format_output({"error": str(e)}, fmt))
            return 1

        data = {
            "dry_run": True,
            "file_count": len(paths),
            "total_bytes": total_bytes,
            "batch_count": len(batches),
            "batches": [
                {
                    "batch_index": i,
                    "file_count": len(b),
                    "total_bytes": sum(sz for _, sz in b),
                }
                for i, b in enumerate(batches)
            ],
            "files": file_infos,
        }
        print(format_output(
            data,
            fmt,
            title="Media Upload-Temp (DRY RUN — pass --apply to upload)",
        ))
        return 0

    # --- Execute: authenticate once ---
    import json

    public, seller_id = _ensure_public_client(store, save_raw_dir=getattr(args, 'save_raw_dir', None))
    pim = _ensure_pim_client(store, public, save_raw_dir=getattr(args, 'save_raw_dir', None), seller_id=seller_id, http_timeout=getattr(args, 'http_timeout', 30))

    # Collect and validate all image paths
    try:
        paths = _collect_image_paths(args)
    except (FileNotFoundError, NotADirectoryError, ValueError) as e:
        print(format_output({"error": str(e)}, fmt))
        return 1

    # Load resume data if specified
    resume_map: dict[str, str] = {}  # resolved_path -> temp_url
    if args.resume_from:
        resume_path = Path(args.resume_from)
        if not resume_path.exists():
            print(format_output({"error": f"Resume file not found: {resume_path}"}, fmt))
            return 1
        resume_data = json.loads(resume_path.read_text(encoding="utf-8"))
        # Support multiple formats
        if isinstance(resume_data, dict):
            file_map = resume_data.get("file_map", {})
            if file_map:
                resume_map = file_map
            elif "files" in resume_data:
                for f in resume_data["files"]:
                    if f.get("success") and f.get("temp_url"):
                        resume_map[f["path"]] = f["temp_url"]

    # Load only-failed-from data
    only_failed_paths: set[str] = set()
    if args.only_failed_from:
        failed_path = Path(args.only_failed_from)
        if not failed_path.exists():
            print(format_output({"error": f"Failed file not found: {failed_path}"}, fmt))
            return 1
        failed_data = json.loads(failed_path.read_text(encoding="utf-8"))
        if isinstance(failed_data, dict):
            files_list = failed_data.get("files", [])
            for f in files_list:
                if not f.get("success"):
                    only_failed_paths.add(f["path"])
        # Filter paths to only those in only_failed_paths
        paths = [p for p in paths if str(p) in only_failed_paths]
        if not paths:
            print(format_output({
                "error": "No failed files found from previous run",
                "only_failed_paths_in_file": list(only_failed_paths),
            }, fmt))
            return 1

    # Filter out already-uploaded (resume)
    if resume_map:
        filtered: list[Path] = []
        for p in paths:
            if str(p) in resume_map:
                pass  # skip
            else:
                filtered.append(p)
        skipped_count = len(paths) - len(filtered)
        paths = filtered
    else:
        skipped_count = 0

    if not paths:
        print(format_output({
            "success": True,
            "message": "All files already uploaded (resume-from covered everything)",
            "skipped_count": skipped_count,
        }, fmt))
        return 0

    # Split into batches
    file_sizes = [(p, p.stat().st_size) for p in paths]
    try:
        batches = _split_batches(file_sizes, args.batch_size, args.max_total_bytes)
    except ValueError as e:
        print(format_output({"error": str(e)}, fmt))
        return 1

    fail_fast = args.fail_fast

    # Track results
    all_temp_urls: list[str] = []
    file_results: list[dict] = []
    batch_results: list[dict] = []
    overall_success = True
    uploaded_count = 0
    input_count = len(paths)

    # Build file_map for resume
    file_map: dict[str, str] = dict(resume_map)  # start with already-uploaded

    for batch_idx, batch_entries in enumerate(batches):
        batch_files: list[tuple[str, bytes, str]] = []
        batch_paths: list[Path] = []
        batch_total_bytes = 0

        for path, size in batch_entries:
            try:
                file_bytes = path.read_bytes()
            except OSError as e:
                result_entry = {
                    "path": str(path),
                    "filename": args.filename if args.filename else path.name,
                    "size_bytes": size,
                    "batch_index": batch_idx,
                    "success": False,
                    "temp_url": None,
                    "error": f"Read error: {e}",
                }
                file_results.append(result_entry)
                if fail_fast:
                    print(format_output({
                        "error": f"Failed to read {path}: {e}",
                        "batch_index": batch_idx,
                        "fail_fast": True,
                    }, fmt))
                    return 1
                continue

            mime = _detect_mime(path)
            # Apply --filename override for single-file scenarios
            upload_filename = args.filename if args.filename else path.name
            batch_files.append((upload_filename, file_bytes, mime))
            batch_paths.append(path)
            batch_total_bytes += size

        if not batch_files:
            # All files in this batch had errors
            batch_results.append({
                "batch_index": batch_idx,
                "file_count": 0,
                "total_bytes": 0,
                "success": False,
                "error": "All files in batch had read errors",
                "temp_urls": [],
            })
            overall_success = False
            continue

        # Upload the batch with retry logic
        max_retries = 2
        retry_delays = [2, 5]
        attempts: list[dict] = []

        # Track pending files by original index
        pending_data: list[tuple[int, str, bytes, str]] = [
            (i, batch_files[i][0], batch_files[i][1], batch_files[i][2])
            for i in range(len(batch_files))
        ]
        url_by_index: dict[int, str] = {}  # original_idx -> temp_url

        for attempt_num in range(max_retries + 1):
            if not pending_data:
                break  # All files already uploaded

            if attempt_num > 0:
                delay = retry_delays[min(attempt_num - 1, len(retry_delays) - 1)]
                __import__("time").sleep(delay)

            current_files: list[tuple[str, bytes, str]] = [
                (fname, fbytes, fmime) for _, fname, fbytes, fmime in pending_data
            ]
            current_indices: list[int] = [idx for idx, _, _, _ in pending_data]

            attempt_info: dict = {
                "attempt_number": attempt_num + 1,
                "retried_file_count": len(current_files),
                "success": False,
                "error": None,
                "temp_urls": [],
            }
            batch_success = False

            try:
                result = pim.upload_temp_medias(current_files)

                if result.ok:
                    temp_urls = _extract_temp_urls(result.data)
                    attempt_info["temp_urls"] = temp_urls

                    if len(temp_urls) >= len(current_files):
                        # Full success for this batch / subset
                        for j, idx in enumerate(current_indices):
                            url_by_index[idx] = temp_urls[j]
                        attempt_info["success"] = True
                        attempts.append(attempt_info)
                        batch_success = True
                        break  # Batch complete

                    elif len(temp_urls) > 0:
                        # Partial success — keep URLs, retry remaining
                        for j, idx in enumerate(current_indices[:len(temp_urls)]):
                            url_by_index[idx] = temp_urls[j]
                        # Keep only files that didn't get a URL
                        remaining = [
                            pending_data[j] for j in range(len(temp_urls), len(pending_data))
                        ]
                        pending_data = remaining
                        attempt_info["success"] = True
                        attempt_info["error"] = (
                            f"Partial success: got {len(temp_urls)}/"
                            f"{len(current_files)} URLs, retrying remaining"
                        )
                        attempts.append(attempt_info)
                        continue  # Retry remaining

                    else:
                        # OK response but no URLs — partial failure
                        attempt_info["success"] = False
                        attempt_info["error"] = result.error or "No URLs returned"
                        attempts.append(attempt_info)
                        break  # Don't retry

                else:
                    # Non-OK response
                    attempt_info["error"] = result.error or f"HTTP {result.status_code}"
                    attempts.append(attempt_info)

                    if not _is_transient(result.status_code):
                        break  # Non-transient, don't retry
                    # Transient — fall through to retry

            except Exception as exc:
                attempt_info["error"] = str(exc)
                attempts.append(attempt_info)
                # Exception is transient — retry if attempts remain

        # Build file_results from accumulated urls
        batch_temp_urls: list[str] = []
        for i, (path, size) in enumerate(batch_entries):
            if i in url_by_index:
                url = url_by_index[i]
                file_results.append({
                    "path": str(path),
                    "filename": batch_entries[i][0],
                    "size_bytes": batch_entries[i][1],
                    "batch_index": batch_idx,
                    "success": True,
                    "temp_url": url,
                })
                all_temp_urls.append(url)
                file_map[str(path)] = url
                uploaded_count += 1
                batch_temp_urls.append(url)
            else:
                file_results.append({
                    "path": str(path),
                    "filename": batch_entries[i][0],
                    "size_bytes": batch_entries[i][1],
                    "batch_index": batch_idx,
                    "success": False,
                    "temp_url": None,
                    "error": "Upload failed after retries",
                })
                overall_success = False

        # Determine batch-level success
        batch_all_succeeded = len(url_by_index) == len(batch_files)
        batch_any_succeeded = len(url_by_index) > 0
        batch_error = None
        if not batch_all_succeeded:
            # Find the last error from attempts
            for att in reversed(attempts):
                if att.get("error"):
                    batch_error = att["error"]
                    break
            if not batch_error:
                batch_error = "Upload failed after retries"

        batch_results.append({
            "batch_index": batch_idx,
            "file_count": len(batch_files),
            "total_bytes": batch_total_bytes,
            "success": batch_any_succeeded,
            "temp_urls": batch_temp_urls,
            "error": None if batch_all_succeeded else batch_error,
            "attempts": attempts,
        })

        if not batch_all_succeeded and fail_fast:
            print(format_output({
                "error": f"Batch {batch_idx} failed: {batch_error}",
                "fail_fast": True,
            }, fmt))
            return 1

    # Build final output
    output = {
        "success": overall_success,
        "input_count": input_count,
        "uploaded_count": uploaded_count,
        "skipped_count": skipped_count,
        "batch_count": len(batches),
        "batches": batch_results,
        "files": file_results,
        "temp_urls": all_temp_urls,
        "file_map": file_map,
    }

    # Backward compat: single file gets temp_url directly
    if input_count == 1 and all_temp_urls:
        output["temp_url"] = all_temp_urls[0]
        output["filename"] = file_results[0]["filename"] if file_results else ""
    elif input_count == 1 and file_results:
        output["filename"] = file_results[0]["filename"]

    print(format_output(output, fmt, title="Media Upload Result"))

    # Save to state if requested
    if args.save:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        write_state_json(
            store, output, "pim", "uploads",
            filename=f"upload.batch-summary.{ts}.json",
        )
        for b in batch_results:
            b_idx = b["batch_index"]
            write_state_json(
                store, b, "pim", "uploads",
                filename=f"upload.batch-{b_idx:03d}.{ts}.json",
            )

    return 0 if overall_success else 1


def run_media_patch_product(args) -> int:
    """Execute media patch-product command with serial per-SKU support."""
    store = args.store
    fmt = args.format
    product_id = args.product_id
    import time
    import copy

    # Parse payload
    payload: dict = {}
    if args.payload:
        payload_path = Path(args.payload)
        try:
            payload_exists = payload_path.exists()
        except OSError:
            payload_exists = False
        if payload_exists:
            import json
            payload = json.loads(payload_path.read_text(encoding="utf-8"))
        else:
            try:
                import json
                payload = json.loads(args.payload)
            except (json.JSONDecodeError, ValueError):
                print(format_output(
                    {"error": f"Invalid payload. Provide a file path or JSON string."},
                    fmt,
                ))
                return 1

    allow_partial = getattr(args, "allow_partial_variants", False)
    allow_incomplete = getattr(args, "allow_incomplete_product", False)
    explicit_target_skus = list(getattr(args, "target_skus", []))
    verify_delay = getattr(args, "verify_delay", _SERIAL_VERIFY_DELAY_DEFAULT)

    # Read current product for variant comparison
    public, seller_id = _ensure_public_client(store, save_raw_dir=getattr(args, 'save_raw_dir', None))
    before_result = public.get_product(product_id)

    # Fail-closed: if we can't read the live product, don't patch
    if not before_result.ok:
        print(format_output({
            "error": f"Cannot read current product {product_id}: {before_result.error or 'unknown error'}",
            "status_code": before_result.status_code,
            "hint": "Resolve the product read issue before patching",
        }, fmt))
        return 1

    before_data = before_result.data if isinstance(before_result.data, dict) else {}

    live_variants = before_data.get("variants", []) if isinstance(before_data, dict) else []
    payload_variants = payload.get("variants", [])
    live_count = len(live_variants)
    payload_count = len(payload_variants)

    # Compare variant identity sets (sku/skuSeller), not just count
    def _variant_key(v: dict, idx: int) -> str:
        return v.get("skuSeller") or v.get("sku") or v.get("skuId") or v.get("id") or f"<index {idx}>"

    live_skus = {_variant_key(v, i) for i, v in enumerate(live_variants)}
    payload_skus = {_variant_key(v, i) for i, v in enumerate(payload_variants)}
    missing_skus = sorted(live_skus - payload_skus)

    # is_partial: payload doesn't cover all live variants
    is_partial = bool(missing_skus)

    # --- Detect changed media SKUs ---
    changed_media_skus = _detect_changed_media_skus(live_variants, payload_variants)

    # --- Determine target SKUs and mode ---
    use_serial = bool(explicit_target_skus)
    target_skus = explicit_target_skus if use_serial else changed_media_skus

    if use_serial:
        mode = "serial"
        # Verify all target_skus exist in live
        for sku in target_skus:
            if sku not in live_skus:
                print(format_output({
                    "error": f"Target SKU '{sku}' not found in live product variants",
                    "product_id": product_id,
                    "live_skus": sorted(live_skus),
                }, fmt))
                return 1
    elif len(changed_media_skus) == 1:
        mode = "single"
    else:
        mode = "single"  # No media changes or >1 (handled below)

    # --- Product completeness validation ---
    REQUIRED_PRODUCT_FIELDS = ["id", "name", "sellerSku", "familyId", "category", "attributes"]
    REQUIRED_VARIANT_FIELDS = ["id", "attributes", "medias"]  # sku OR skuSeller is checked separately

    def _is_valid_nonempty_str(val) -> bool:
        return isinstance(val, str) and len(val) > 0

    def _is_nonempty_list(val) -> bool:
        return isinstance(val, list) and len(val) > 0

    product_dict = payload.get("product", payload)
    product_top_keys = set(product_dict.keys())
    missing_product_fields = []

    for f in ["id", "name", "sellerSku", "familyId", "category"]:
        if f not in product_top_keys or not _is_valid_nonempty_str(product_dict.get(f)):
            missing_product_fields.append(f)

    attrs_val = product_dict.get("attributes")
    if not _is_nonempty_list(attrs_val):
        missing_product_fields.append("attributes")

    missing_variant_fields: list[dict] = []
    for vi, v in enumerate(payload_variants):
        v_missing = []
        for f in ["id"]:
            if not _is_valid_nonempty_str(v.get(f)):
                v_missing.append(f)
        # sku OR skuSeller, at least one non-empty string
        sku = v.get("sku", "")
        sku_seller = v.get("skuSeller", "")
        if not _is_valid_nonempty_str(sku) and not _is_valid_nonempty_str(sku_seller):
            v_missing.append("sku/skuSeller")
        # attributes must be a list
        if not isinstance(v.get("attributes"), list):
            v_missing.append("attributes")
        # medias must be a list
        if not isinstance(v.get("medias"), list):
            v_missing.append("medias")
        if v_missing:
            missing_variant_fields.append({str(vi): v_missing})

    is_incomplete_product = bool(missing_product_fields)
    is_incomplete_variant = bool(missing_variant_fields)

    # Determine original risk_level for display
    if not is_partial and not is_incomplete_product and not is_incomplete_variant:
        risk_level = "safe"
    elif is_partial and (is_incomplete_product or is_incomplete_variant):
        risk_level = "partial_and_incomplete"
    elif is_partial:
        risk_level = "partial_variants"
    else:
        risk_level = "incomplete_product"

    # --- Dry-run ---
    if not args.apply:
        data: dict = {
            "dry_run": True,
            "mode": mode,
            "risk_level": risk_level,
            "product_id": product_id,
            "live_variants": live_count,
            "payload_variants": payload_count,
            "live_variant_keys": sorted(live_skus),
            "payload_variant_keys": sorted(payload_skus),
            "missing_variant_keys": missing_skus,
            "is_partial": is_partial,
            "allow_partial_variants": allow_partial,
            "missing_product_fields": missing_product_fields,
            "missing_variant_fields": missing_variant_fields,
            "allow_incomplete_product": allow_incomplete,
            "changed_media_skus": changed_media_skus,
            "target_skus": target_skus,
            "payload": payload,
        }
        if mode == "serial":
            data["planned_attempts"] = len(target_skus)
        if is_partial:
            data["missing_skus"] = missing_skus
            if not allow_partial:
                data["variant_warning"] = (
                    f"DANGER: payload has {payload_count} variant(s) but product has {live_count} "
                    f"live variant(s). {len(missing_skus)} live variant(s) not covered by payload. "
                    f"Pass --allow-partial-variants to proceed."
                )
            else:
                data["variant_warning"] = (
                    f"WARNING: payload has {payload_count} variant(s) but product has {live_count} "
                    f"live variant(s). {len(missing_skus)} live variant(s) not covered by payload."
                )
        if is_incomplete_product:
            if not allow_incomplete:
                data["product_warning"] = (
                    f"DANGER: payload product context is incomplete. "
                    f"Missing product fields: {missing_product_fields}. "
                    f"Pass --allow-incomplete-product to proceed."
                )
            else:
                data["product_warning"] = (
                    f"WARNING: payload product context is incomplete. "
                    f"Missing product fields: {missing_product_fields}."
                )
        if is_incomplete_variant:
            data["variant_fields_warning"] = (
                f"DANGER: payload variant fields are incomplete. "
                f"Variant(s) with missing fields: {missing_variant_fields}. "
                f"Ensure all required variant fields are present."
            )
        print(format_output(
            data,
            fmt,
            title=f"Media Patch-Product (DRY RUN — pass --apply to execute)",
        ))
        return 0

    # --- Apply mode ---

    # Block bulk multi-SKU PATCH when no --target-sku given
    if not use_serial and len(changed_media_skus) > 1:
        print(format_output({
            "error": "Multi-SKU media change detected — use --target-sku for serial per-SKU patching",
            "product_id": product_id,
            "changed_media_skus": changed_media_skus,
            "message": (
                f"Payload changes medias for {len(changed_media_skus)} SKU(s): "
                f"{', '.join(changed_media_skus)}. "
                f"Use --target-sku SKU (repeatable) to patch one SKU at a time "
                f"with write-after verification."
            ),
        }, fmt))
        return 1

    # Safety guard for partial variants (apply mode)
    if is_partial and not allow_partial:
        print(format_output(
            {
                "error": "Partial variants payload rejected by safety guard",
                "product_id": product_id,
                "live_variants": live_count,
                "payload_variants": payload_count,
                "missing_skus": missing_skus,
                "message": (
                    f"Payload has {payload_count} variant(s) but product has {live_count} "
                    f"live variant(s). {len(missing_skus)} live variant(s) not covered by payload. "
                    f"Pass --allow-partial-variants to bypass this safety guard."
                ),
            },
            fmt,
            title="Safety Guard Blocked Patch",
        ))
        return 1

    # Safety guard for incomplete product (apply mode)
    if is_incomplete_product and not allow_incomplete:
        print(format_output(
            {
                "error": "Incomplete product payload rejected by safety guard",
                "product_id": product_id,
                "missing_product_fields": missing_product_fields,
                "message": (
                    f"Payload product context is incomplete. "
                    f"Missing fields: {missing_product_fields}. "
                    f"Pass --allow-incomplete-product to bypass this safety guard."
                ),
            },
            fmt,
            title="Safety Guard Blocked Patch",
        ))
        return 1

    # Safety guard for incomplete variant fields (always blocked)
    if is_incomplete_variant:
        print(format_output(
            {
                "error": "Incomplete variant fields rejected by safety guard",
                "product_id": product_id,
                "missing_variant_fields": missing_variant_fields,
                "message": (
                    f"Payload variant(s) are missing required fields: {missing_variant_fields}. "
                    f"Ensure all variants have id, sku/skuSeller, attributes, and medias."
                ),
            },
            fmt,
            title="Safety Guard Blocked Patch",
        ))
        return 1

    # ── Serial per-SKU patching mode ────────────────────────────────
    if mode == "serial":
        pim = _ensure_pim_client(store, public, seller_id=seller_id,
                                  save_raw_dir=getattr(args, 'save_raw_dir', None))

        # Track per-SKU results
        attempt_results: list[dict] = []
        overall_success = True
        overall_errors: list[str] = []

        # Save before snapshot once
        first_before = copy.deepcopy(before_data)

        for attempt_idx, target_sku in enumerate(target_skus):
            # 1. Re-fetch live product
            live_result = public.get_product(product_id)
            if not live_result.ok:
                overall_success = False
                err = f"Attempt {attempt_idx + 1}/{len(target_skus)}: Cannot re-fetch product for SKU '{target_sku}': {live_result.error}"
                overall_errors.append(err)
                attempt_results.append({
                    "sku": target_sku,
                    "attempt": attempt_idx + 1,
                    "total_attempts": len(target_skus),
                    "success": False,
                    "error": err,
                })
                break

            live_data = live_result.data if isinstance(live_result.data, dict) else {}

            # 2. Build per-attempt payload
            attempt_payload = _build_serial_payload(live_data, payload, target_sku)

            # 3. PATCH via BFF
            patch_result = pim.patch_product(product_id, attempt_payload)

            # 4. Wait for propagation
            if verify_delay > 0:
                time.sleep(verify_delay)

            # 5. Re-fetch via public API
            after_result = public.get_product(product_id)
            after_data = after_result.data if after_result.ok else {}

            # 6. Verify target SKU's medias
            target_payload_variant = None
            for v in payload.get("variants", []):
                if _variant_sku(v) == target_sku:
                    target_payload_variant = v
                    break

            expected_medias = target_payload_variant.get("medias", []) if target_payload_variant else []
            verify_result = _verify_sku_medias(target_sku, expected_medias, after_data)

            attempt_converged = verify_result.get("converged", False)
            attempt_success = patch_result.ok and attempt_converged

            # 7. Record attempt result
            attempt_info = {
                "sku": target_sku,
                "attempt": attempt_idx + 1,
                "total_attempts": len(target_skus),
                "success": attempt_success,
                "patch_http_ok": patch_result.ok,
                "patch_status_code": patch_result.status_code,
                "patch_error": patch_result.error,
                "verify": verify_result,
            }
            attempt_results.append(attempt_info)

            # Build attempt snapshot
            if args.save:
                ts = _now()
                write_state_json(store, {
                    "target_sku": target_sku,
                    "attempt": attempt_idx + 1,
                    "before": live_data,
                    "attempt_payload": attempt_payload,
                    "patch_response": patch_result.data if patch_result.data else {},
                    "after": after_data,
                    "verify_result": verify_result,
                }, "pim", "update-payloads",
                   filename=f"patch.{product_id}.{target_sku}.a{attempt_idx + 1}.{ts}.json")

            if not attempt_success:
                overall_success = False
                if not patch_result.ok:
                    overall_errors.append(f"SKU '{target_sku}': PATCH failed ({patch_result.status_code}): {patch_result.error}")
                if not attempt_converged:
                    mp = verify_result.get("missing_positions", [])
                    ep = verify_result.get("extra_positions", [])
                    err_parts = []
                    if mp:
                        err_parts.append(f"missing positions {mp}")
                    if ep:
                        err_parts.append(f"extra positions {ep}")
                    overall_errors.append(f"SKU '{target_sku}': verify failed — {'; '.join(err_parts)}")
                # Stop on first failure (no subsequent attempts)
                break

        # Build final result
        result = MediaResult(
            store=store,
            operation="patch-product",
            dry_run=False,
            timestamp=_now(),
            success=overall_success,
            mode=mode,
            target_skus=target_skus,
            changed_media_skus=changed_media_skus,
            attempts=attempt_results,
        )

        # Compute media counts from before/after of last attempt
        if isinstance(first_before, dict):
            before_variants = first_before.get("variants", [])
            result.before_media_count = sum(
                len(v.get("medias", [])) for v in before_variants
            )
        if after_data:
            after_variants = after_data.get("variants", [])
            result.after_media_count = sum(
                len(v.get("medias", [])) for v in after_variants
            )

        result.errors = overall_errors

        print(format_output(
            dataclasses.asdict(result),
            fmt,
            title=f"Media Patch-Product {product_id} — Serial ({len(target_skus)} SKUs)",
        ))
        if result.errors and fmt != "json":
            print(f"\nErrors: {'; '.join(result.errors)}")
        return 0 if result.success else 1

    # ── Single-shot mode with write-after verification ──────────────
    pim = _ensure_pim_client(store, public, seller_id=seller_id,
                              save_raw_dir=getattr(args, 'save_raw_dir', None))

    # Execute patch
    patch_result = pim.patch_product(product_id, payload)

    # Wait then verify via public API
    import time
    verify_delay = getattr(args, "verify_delay", 2)
    time.sleep(verify_delay)
    after_result = public.get_product(product_id)
    after_data = after_result.data if after_result.ok else {}

    # Verify each changed SKU's medias
    verify_results = []
    all_converged = True
    if isinstance(after_data, dict):
        after_variants = after_data.get("variants", [])
        after_by_sku = {(_variant_key(v, i)): v for i, v in enumerate(after_variants)}
        for changed_sku in changed_media_skus:
            # Find expected medias from payload
            expected_medias = []
            for pv in payload_variants:
                pv_sku = _variant_key(pv, 0)
                if pv_sku == changed_sku:
                    expected_medias = pv.get("medias", [])
                    break
            v_result = _verify_sku_medias(
                changed_sku, expected_medias, after_data
            )
            verify_results.append(v_result)
            if not v_result["converged"]:
                all_converged = False

    # Build result — success = patch API ok AND all changed SKUs converged
    result = MediaResult(
        store=store,
        operation="patch-product",
        dry_run=False,
        timestamp=_now(),
        success=patch_result.ok and all_converged,
        mode=mode,
        target_skus=target_skus,
        changed_media_skus=changed_media_skus,
    )

    # Extract media counts
    if isinstance(before_data, dict):
        before_variants = before_data.get("variants", [])
        result.before_media_count = sum(
            len(v.get("medias", [])) for v in before_variants
        )
    if isinstance(after_data, dict):
        after_variants = after_data.get("variants", [])
        result.after_media_count = sum(
            len(v.get("medias", [])) for v in after_variants
        )

    if not patch_result.ok:
        result.errors.append(patch_result.error or "Patch failed")
    if not all_converged:
        result.errors.append(
            f"Write-after verify failed for some SKUs: "
            + "; ".join(
                f"{v['sku']}: missing_pos={v['missing_positions']}, "
                f"src_mismatch={sum(1 for m in v.get('matched_positions', []) if not m['match'])}/{len(v.get('matched_positions', []))}"
                for v in verify_results if not v["converged"]
            )
        )

    # Save snapshots
    if args.save:
        write_state_json(store, {
            "before": before_data,
            "payload": payload,
            "response": patch_result.data if patch_result.data else {},
            "after": after_data,
            "verify_results": verify_results,
        }, "pim", "update-payloads",
           filename=f"patch.{product_id}.{_now()}.json")

    # Report
    headers = ["Field", "Before", "After"]
    rows = [
        ["Media count", str(result.before_media_count), str(result.after_media_count)],
        ["Patch success", "—", "✅" if patch_result.ok else "❌"],
        ["Verify converged", "—", "✅" if all_converged else "❌"],
        ["Variants (live)", str(live_count), str(len(after_data.get("variants", []))) if isinstance(after_data, dict) else "?"],
    ]
    if is_partial:
        rows.insert(2, ["Partial variants", "—", f"⚠ allowed ({payload_count}/{live_count})"])
    if is_incomplete_product:
        rows.insert(2, ["Incomplete product", "—", f"⚠ allowed (missing: {', '.join(missing_product_fields)})"])

    print(
        format_output(
            dataclasses.asdict(result),
            fmt,
            title=f"Media Patch-Product {product_id} — Single",
            headers=headers,
            rows=rows,
        )
    )
    if result.errors and fmt != "json":
        print(f"\nErrors: {'; '.join(result.errors)}")

    return 0 if result.success else 1


def run_media_verify(args) -> int:
    """Execute media verify command with per-variant position info."""
    store = args.store
    fmt = args.format

    public, _seller_id = _ensure_public_client(store, save_raw_dir=getattr(args, 'save_raw_dir', None))
    result = public.get_product(args.product_id)

    if not result.ok:
        print(format_output({"error": result.error}, fmt))
        return 1

    data = result.data if isinstance(result.data, dict) else {}
    variants = data.get("variants", [])

    if args.save:
        write_state_json(store, data, "products", "by-sku",
                         filename=f"{args.product_id}.verify.json")

    # Build per-variant output showing position, sku, missing_positions, statusApproval
    verify_details = []
    for v in variants:
        medias = v.get("medias", [])
        sku = _variant_sku(v)
        actual_positions = sorted([
            m.get("position", i + 1) for i, m in enumerate(medias)
        ])
        # Detect missing positions (gaps)
        missing_positions = []
        if actual_positions:
            max_pos = max(actual_positions)
            expected_set = set(range(1, max_pos + 1))
            actual_set = set(actual_positions)
            missing_positions = sorted(expected_set - actual_set)
        verify_details.append({
            "sku": sku,
            "media_count": len(medias),
            "positions": actual_positions,
            "missing_positions": missing_positions,
            "statusApproval": v.get("statusApproval", ""),
            "hero_url": medias[0].get("url", medias[0].get("src", ""))[:60] if medias else "",
        })

    headers = ["Position", "SKU", "Media Count", "Missing Positions", "statusApproval"]
    rows = []
    for vd in verify_details:
        rows.append([
            str(vd["positions"]),
            vd["sku"],
            str(vd["media_count"]),
            str(vd["missing_positions"]) if vd["missing_positions"] else "—",
            vd["statusApproval"],
        ])

    print(
        format_output(
            data,
            fmt,
            title=f"Media Verify: {args.product_id} ({len(variants)} variants)",
            headers=headers,
            rows=rows,
        )
    )
    return 0


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
