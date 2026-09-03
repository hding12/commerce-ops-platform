from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

from mercado_ops.meli.api_client import (
    MeliApiError,
    _read_json,
    _SSL_CONTEXT,
    meli_get,
    meli_multipart_post,
    meli_post,
)


def _build_multipart(file_path: str, boundary: str) -> tuple[bytes, str]:
    """Build multipart/form-data body for image upload."""
    path = Path(file_path)
    suffix = path.suffix.lower()
    content_type = "image/png" if suffix == ".png" else "image/jpeg"
    filename = path.name

    with open(file_path, "rb") as f:
        file_data = f.read()

    parts = []
    parts.append(f"--{boundary}\r\n".encode())
    parts.append(f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode())
    parts.append(f"Content-Type: {content_type}\r\n\r\n".encode())
    parts.append(file_data)
    parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def fetch_category(category_id: str, workspace_dir: Path, store_key: str) -> dict[str, Any]:
    """GET /categories/{category_id}"""
    return meli_get(f"/categories/{category_id}", workspace_dir, store_key)


def fetch_category_attributes(category_id: str, workspace_dir: Path, store_key: str) -> list[dict[str, Any]]:
    """GET /categories/{category_id}/attributes"""
    return meli_get(f"/categories/{category_id}/attributes", workspace_dir, store_key)


def create_size_chart(chart_body: dict[str, Any], workspace_dir: Path, store_key: str) -> dict[str, Any]:
    """POST /catalog/charts"""
    return meli_post(workspace_dir, store_key, "/catalog/charts", chart_body)


def upload_picture(file_path: str, workspace_dir: Path, store_key: str) -> dict[str, Any]:
    """POST /pictures/items/upload (multipart/form-data) with 401 refresh and SSL retry."""
    boundary = uuid.uuid4().hex
    body, content_type = _build_multipart(file_path, boundary)

    return meli_multipart_post(
        workspace_dir,
        store_key,
        "https://api.mercadolibre.com/pictures/items/upload",
        body,
        content_type,
    )
