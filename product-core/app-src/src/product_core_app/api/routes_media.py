"""Media API routes — read and write endpoints.

Read endpoints use the app-scoped repository + ``read_catalog_structure``.
Write endpoints use the tool-src ``core.media_control.service``.
"""
from __future__ import annotations

from json import JSONDecodeError
import tempfile
from pathlib import Path

from fastapi import APIRouter, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse

from core.media_control.hero_version_service import (
    activate_hero_version_set,
    archive_hero_version_set,
    create_hero_version_set,
    list_hero_version_sets,
    rename_hero_version_set,
)
from core.media_control.hero_version_sets import HeroVersionSetError
from core.media_control.models import MediaControlError
from core.media_control.service import (
    add_media_asset,
    remove_media_asset,
    reorder_media_asset,
    reorder_variant_role_assets,
    replace_media_asset,
    set_media_role,
)
from product_core_app.repositories.product_repository import ProductNotFoundError
from product_core_app.services.catalog_structure_reader import (
    CatalogStructureReadError,
    read_catalog_structure,
)
from runtime.product_store import CatalogRepository

router = APIRouter()
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
_UPLOAD_CHUNK_BYTES = 1024 * 1024
_ALLOWED_IMAGE_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif", ".svg",
}


def _resolve_path(value: str | Path) -> Path | None:
    """Normalize a media path without allowing resolution errors to escape."""
    try:
        return Path(value).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def _registered_media_paths(repository: CatalogRepository) -> set[Path]:
    """Return resolved media paths registered by products in this app root."""
    try:
        product_keys = repository.list()
    except Exception:
        return set()

    registered: set[Path] = set()
    for product_key in product_keys:
        try:
            product = repository.read(product_key)
            media_root = repository.media_dir(product_key).resolve(strict=False)
        except Exception:
            # A malformed or concurrently removed product must fail closed.
            continue

        if not isinstance(product, dict):
            continue
        media_assets = product.get("media_assets", [])
        if not isinstance(media_assets, list):
            continue
        for asset in media_assets:
            if not isinstance(asset, dict):
                continue
            source_path = asset.get("source_path")
            if not isinstance(source_path, str) or not source_path:
                continue
            resolved = _resolve_path(source_path)
            if resolved is None:
                continue
            try:
                resolved.relative_to(media_root)
            except ValueError:
                continue
            registered.add(resolved)
    return registered


def _media_file_not_found() -> HTTPException:
    """Use one generic 404 for both absent and unregistered media paths."""
    return HTTPException(status_code=404, detail="Media file not found")


# ── Read endpoints ────────────────────────────────────────────────────────


@router.get("/products/{product_key}/media")
async def get_product_media(product_key: str, request: Request):
    repo = request.app.state.product_repository
    try:
        product = repo.read_product(product_key)
    except ProductNotFoundError:
        raise HTTPException(status_code=404, detail=f"Product '{product_key}' not found")

    try:
        resolved = read_catalog_structure(product)
    except CatalogStructureReadError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    return {"styles": resolved.get("styles", [])}


@router.get("/media-file", name="media_file")
async def get_media_file(path: str, request: Request):
    try:
        candidate_path = Path(path).expanduser()
    except (OSError, RuntimeError, TypeError, ValueError):
        raise _media_file_not_found()

    file_path = _resolve_path(candidate_path)
    if file_path is None:
        raise _media_file_not_found()

    repository = request.app.state.catalog_repository
    if file_path not in _registered_media_paths(repository):
        raise _media_file_not_found()

    if (
        candidate_path.suffix.lower() not in _ALLOWED_IMAGE_SUFFIXES
        or file_path.suffix.lower() not in _ALLOWED_IMAGE_SUFFIXES
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported media file type: {candidate_path.suffix}",
        )

    if not file_path.is_file():
        raise _media_file_not_found()

    return FileResponse(
        file_path,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


# ── Write helpers ─────────────────────────────────────────────────────────


def _save_upload(upload: UploadFile) -> Path:
    suffix = Path(upload.filename or "upload").suffix or ".jpg"
    temporary_file = None
    temporary_path: Path | None = None
    try:
        temporary_file = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
        temporary_path = Path(temporary_file.name)
        total_bytes = 0
        while True:
            chunk = upload.file.read(_UPLOAD_CHUNK_BYTES)
            if not chunk:
                break
            total_bytes += len(chunk)
            if total_bytes > MAX_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail={
                        "code": "upload_too_large",
                        "message": (
                            f"Upload exceeds the {MAX_UPLOAD_BYTES}-byte limit"
                        ),
                    },
                )
            temporary_file.write(chunk)

        if total_bytes == 0:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "empty_upload",
                    "message": "Upload must not be empty",
                },
            )
        temporary_file.close()
        return temporary_path
    except BaseException:
        if temporary_file is not None:
            try:
                temporary_file.close()
            except BaseException:
                pass
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except BaseException:
                pass
        raise


def _media_http_exception(
    exc: Exception,
    default_code: str = "media_control_error",
) -> HTTPException:
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, HeroVersionSetError):
        code = exc.code
    elif isinstance(exc, MediaControlError):
        code = "media_control_error"
    elif isinstance(exc, (KeyError, TypeError, ValueError, JSONDecodeError)):
        code = "invalid_request"
    else:
        code = default_code
    if isinstance(exc, KeyError) and exc.args:
        message = f"Missing required field: {exc.args[0]}"
    else:
        message = str(exc)
    return HTTPException(
        status_code=422,
        detail={"code": code, "message": message},
    )


# ── Write endpoints (multipart, matching HTML form submissions) ───────────


@router.get("/products/{product_key}/media/hero-versions")
async def api_list_hero_versions(product_key: str, request: Request):
    try:
        result = list_hero_version_sets(
            product_key,
            repository=request.app.state.catalog_repository,
        )
    except Exception as exc:
        raise _media_http_exception(
            exc,
            default_code="hero_version_operation_failed",
        ) from None
    return {"status": 200, "result": result}


@router.post("/products/{product_key}/media/hero-versions/create")
async def api_create_hero_version(
    product_key: str,
    request: Request,
    uploads: list[UploadFile],
    name: str = Form(...),
    style_keys: list[str] = Form(...),
    variant_keys: list[str] = Form(...),
):
    if not uploads or not (
        len(style_keys) == len(variant_keys) == len(uploads)
    ):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_upload_mapping",
                "message": (
                    "style_keys, variant_keys, and uploads must be non-empty "
                    "lists of equal length"
                ),
            },
        )

    temporary_paths: list[Path] = []
    try:
        variant_files = []
        for style_key, variant_key, upload in zip(
            style_keys,
            variant_keys,
            uploads,
        ):
            file_path = _save_upload(upload)
            temporary_paths.append(file_path)
            variant_files.append({
                "style_key": style_key,
                "variant_key": variant_key,
                "file_path": file_path,
            })

        result = create_hero_version_set(
            product_key,
            name=name,
            variant_files=variant_files,
            patched_by="web-ui",
            repository=request.app.state.catalog_repository,
        )
    except Exception as exc:
        raise _media_http_exception(
            exc,
            default_code="hero_version_operation_failed",
        ) from None
    finally:
        for temporary_path in temporary_paths:
            temporary_path.unlink(missing_ok=True)

    return {"status": 201, "result": result}


@router.post("/products/{product_key}/media/hero-versions/{version_id}/rename")
async def api_rename_hero_version(
    product_key: str,
    version_id: str,
    request: Request,
    name: str = Form(...),
):
    try:
        result = rename_hero_version_set(
            product_key,
            version_id=version_id,
            name=name,
            patched_by="web-ui",
            repository=request.app.state.catalog_repository,
        )
    except Exception as exc:
        raise _media_http_exception(
            exc,
            default_code="hero_version_operation_failed",
        ) from None
    return {"status": 200, "result": result}


@router.post("/products/{product_key}/media/hero-versions/{version_id}/activate")
async def api_activate_hero_version(
    product_key: str,
    version_id: str,
    request: Request,
):
    try:
        result = activate_hero_version_set(
            product_key,
            version_id=version_id,
            patched_by="web-ui",
            repository=request.app.state.catalog_repository,
        )
    except Exception as exc:
        raise _media_http_exception(
            exc,
            default_code="hero_version_operation_failed",
        ) from None
    return {"status": 200, "result": result}


@router.post("/products/{product_key}/media/hero-versions/{version_id}/archive")
async def api_archive_hero_version(
    product_key: str,
    version_id: str,
    request: Request,
):
    try:
        result = archive_hero_version_set(
            product_key,
            version_id=version_id,
            patched_by="web-ui",
            repository=request.app.state.catalog_repository,
        )
    except Exception as exc:
        raise _media_http_exception(
            exc,
            default_code="hero_version_operation_failed",
        ) from None
    return {"status": 200, "result": result}


@router.post("/products/{product_key}/media/add")
async def api_add_media(
    product_key: str,
    request: Request,
    upload: UploadFile,
    style_key: str = Form(...),
    variant_key: str = Form(...),
    role: str = Form("detail"),
):
    source = _save_upload(upload)
    try:
        result = add_media_asset(
            product_key, source,
            style_key=style_key,
            variant_key=variant_key,
            role=role,
            patched_by="web-ui",
            repository=request.app.state.catalog_repository,
        )
    except BaseException as exc:
        if not isinstance(exc, Exception):
            raise
        raise _media_http_exception(
            exc,
            default_code="operation_failed",
        ) from None
    finally:
        source.unlink(missing_ok=True)
    return {"status": 201, "result": result.to_dict()}


@router.post("/products/{product_key}/media/replace")
async def api_replace_media(
    product_key: str,
    request: Request,
    upload: UploadFile,
    asset_key: str = Form(...),
    dry_run: str = Form("false"),
):
    source = _save_upload(upload)
    try:
        result = replace_media_asset(
            product_key, asset_key, source,
            patched_by="web-ui", dry_run=dry_run.lower() == "true",
            repository=request.app.state.catalog_repository,
        )
    except BaseException as exc:
        if not isinstance(exc, Exception):
            raise
        raise _media_http_exception(
            exc,
            default_code="operation_failed",
        ) from None
    finally:
        source.unlink(missing_ok=True)
    return {"status": 200, "result": result.to_dict()}


@router.post("/products/{product_key}/media/remove")
async def api_remove_media(product_key: str, request: Request, asset_key: str = Form(...), dry_run: str = Form("false")):
    try:
        result = remove_media_asset(
            product_key, asset_key, patched_by="web-ui", dry_run=dry_run.lower() == "true",
            repository=request.app.state.catalog_repository,
        )
    except Exception as exc:
        raise _media_http_exception(
            exc,
            default_code="operation_failed",
        ) from None

    return {"status": 200, "result": result.to_dict()}


@router.post("/products/{product_key}/media/reorder-variant")
async def api_reorder_variant(
    product_key: str,
    request: Request,
    style_key: str = Form(...),
    variant_key: str = Form(...),
    role: str = Form(...),
    asset_keys: str = Form(...),
    dry_run: str = Form("false"),
):
    try:
        keys = [k.strip() for k in asset_keys.split(",") if k.strip()]
        result = reorder_variant_role_assets(
            product_key, style_key, variant_key, role, keys,
            patched_by="web-ui", dry_run=dry_run.lower() == "true",
            repository=request.app.state.catalog_repository,
        )
    except Exception as exc:
        raise _media_http_exception(
            exc,
            default_code="operation_failed",
        ) from None

    return {"status": 200, "result": result.to_dict()}


# ── Write endpoints (JSON, for JS-based calls) ────────────────────────────


@router.post("/products/{product_key}/media/set-role")
async def api_set_media_role(product_key: str, request: Request):
    try:
        body = await request.json()
        result = set_media_role(
            product_key, body["asset_key"], body["role"],
            patched_by="web-api",
            dry_run=body.get("dry_run", False),
            repository=request.app.state.catalog_repository,
        )
    except Exception as exc:
        raise _media_http_exception(
            exc,
            default_code="operation_failed",
        ) from None

    return {"status": 200, "result": result.to_dict()}


@router.post("/products/{product_key}/media/reorder")
async def api_reorder_media(product_key: str, request: Request):
    try:
        body = await request.json()
        result = reorder_media_asset(
            product_key, body["asset_key"], int(body["sort_order"]),
            patched_by="web-api",
            dry_run=body.get("dry_run", False),
            repository=request.app.state.catalog_repository,
        )
    except Exception as exc:
        raise _media_http_exception(
            exc,
            default_code="operation_failed",
        ) from None

    return {"status": 200, "result": result.to_dict()}
