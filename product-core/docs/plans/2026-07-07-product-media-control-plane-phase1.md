# Product Media Control Plane Phase 1 Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Build the Phase 1 media control plane for approved products: inspect/tree/doctor/orphans plus replace, set-role, reorder, remove, and gc with validation, archive, audit, and CLI wiring.

**Architecture:** Add a new `core.media_control` package as the only write controller for product media state. It reads/writes `media_assets` and `catalog_model`, compiles `catalog_structure` through the existing compiler, validates through existing catalog validators, and exposes all operations through `product-core product media ...` CLI commands.

**Tech Stack:** Python 3.12, argparse CLI, pytest, existing `runtime.product_store`, existing `core.catalog_model`, existing `core.catalog_structure`, existing product-local filesystem storage.

---

## Scope

This plan implements Phase 1 from `docs/superpowers/specs/2026-07-06-product-media-control-design.md`.

Included:

- Read commands: `inspect`, `tree`, `doctor`, `orphans`
- Write commands: `replace`, `set-role`, `reorder`, `remove`, `gc`
- Shared service layer: `core.media_control`
- Archive and audit records
- Dry-run for every write command
- Validation gates before and after writes

Deferred to Phase 2:

- `import`
- `add`
- `move`
- `restore`
- Browser/API write endpoints

## Current Code Context

Key files to read before implementing:

- `tool-src/src/core/catalog_model.py`
- `tool-src/src/core/catalog_compiler.py`
- `tool-src/src/core/catalog_structure.py`
- `tool-src/src/core/catalog_diagnostics.py`
- `tool-src/src/core/product_media_storage.py`
- `tool-src/src/runtime/product_store.py`
- `tool-src/src/runtime/paths.py`
- `tool-src/src/cli/main.py`
- `tool-src/tests/test_product_media_storage.py`
- `tool-src/tests/test_product_structure_cli.py`

Important rules:

- Do not add media writes to `product_patch.py`.
- Do not directly patch `catalog_structure`; always rebuild through `rebuild_catalog_structure(product)`.
- `catalog_model` is the editable hierarchy source.
- `media_assets` is the asset registry.
- File deletes must archive first.

## Commit Guidance

The current local checkout may not expose `.git` metadata. If `git status` fails, skip commit steps and include that fact in the delivery report. If git is available, commit after each task.

---

## Task 1: Add Core Package, Models, and Fixtures

**Files:**

- Create: `tool-src/src/core/media_control/__init__.py`
- Create: `tool-src/src/core/media_control/models.py`
- Create: `tool-src/tests/test_media_control_models.py`

**Step 1: Write failing model tests**

Create `tool-src/tests/test_media_control_models.py`:

```python
from __future__ import annotations

from core.media_control.models import (
    MediaControlError,
    MediaMutationResult,
    MediaTarget,
)


def test_media_target_requires_known_scope() -> None:
    try:
        MediaTarget(asset_scope="style")
    except MediaControlError as exc:
        assert "asset_scope" in str(exc)
    else:
        raise AssertionError("expected MediaControlError")


def test_media_target_accepts_color_scope() -> None:
    target = MediaTarget(
        asset_scope="color",
        style_key="style-1",
        color_key="azul",
    )
    assert target.asset_scope == "color"
    assert target.style_key == "style-1"
    assert target.color_key == "azul"


def test_media_mutation_result_serializes() -> None:
    result = MediaMutationResult(
        product_key="p1",
        operation="replace",
        dry_run=True,
        changed=False,
        messages=["validated"],
        audit_path=None,
    )
    assert result.to_dict()["operation"] == "replace"
    assert result.to_dict()["dry_run"] is True
```

**Step 2: Run tests and verify failure**

Run:

```bash
cd tool-src
python -m pytest tests/test_media_control_models.py -q
```

Expected: FAIL because `core.media_control.models` does not exist.

**Step 3: Implement minimal models**

Create `tool-src/src/core/media_control/__init__.py`:

```python
"""Controlled media operations for approved products."""
```

Create `tool-src/src/core/media_control/models.py`:

```python
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any


class MediaControlError(Exception):
    """Raised when a controlled media operation cannot be completed."""


_VALID_SCOPES = {"listing", "color", "size"}
_VALID_ROLES = {"hero", "detail", "size_chart"}


@dataclass(frozen=True)
class MediaTarget:
    asset_scope: str
    style_key: str | None = None
    color_key: str | None = None
    size_key: str | None = None

    def __post_init__(self) -> None:
        if self.asset_scope not in _VALID_SCOPES:
            raise MediaControlError(
                f"Invalid asset_scope {self.asset_scope!r}; expected listing, color, or size"
            )
        if self.asset_scope in {"color", "size"} and not self.style_key:
            raise MediaControlError("style_key is required for color/size media")
        if self.asset_scope in {"color", "size"} and not self.color_key:
            raise MediaControlError("color_key is required for color/size media")
        if self.asset_scope == "size" and not self.size_key:
            raise MediaControlError("size_key is required for size media")


@dataclass(frozen=True)
class MediaMutationResult:
    product_key: str
    operation: str
    dry_run: bool
    changed: bool
    messages: list[str]
    audit_path: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "product_key": self.product_key,
            "operation": self.operation,
            "dry_run": self.dry_run,
            "changed": self.changed,
            "messages": self.messages,
            "audit_path": str(self.audit_path) if self.audit_path else None,
        }


def validate_role(role: str) -> str:
    normalized = role.strip().lower()
    if normalized not in _VALID_ROLES:
        raise MediaControlError(
            f"Invalid role {role!r}; expected hero, detail, or size_chart"
        )
    return normalized
```

**Step 4: Run tests**

Run:

```bash
cd tool-src
python -m pytest tests/test_media_control_models.py -q
```

Expected: PASS.

**Step 5: Commit**

```bash
git add tool-src/src/core/media_control tool-src/tests/test_media_control_models.py
git commit -m "feat(product-core): add media control models"
```

---

## Task 2: Add Read-Only Inspection Service

**Files:**

- Create: `tool-src/src/core/media_control/reader.py`
- Create: `tool-src/tests/test_media_control_reader.py`

**Step 1: Write failing reader tests**

Create `tool-src/tests/test_media_control_reader.py` with a local product fixture:

```python
from __future__ import annotations

from pathlib import Path

from core.media_control.reader import (
    find_orphan_media_files,
    inspect_product_media,
    product_media_tree,
)


def _product(root: Path) -> dict:
    media = root / "media" / "style-1" / "azul"
    media.mkdir(parents=True)
    hero = media / "hero.jpg"
    detail = media / "detail-1.jpg"
    orphan = media / "old.png"
    hero.write_bytes(b"hero")
    detail.write_bytes(b"detail")
    orphan.write_bytes(b"orphan")
    return {
        "product_key": "p1",
        "product_type": "boxer",
        "media_assets": [
            {
                "asset_key": "a1",
                "source_path": str(hero.resolve()),
                "asset_scope": "color",
                "style_key": "style-1",
                "color_key": "azul",
                "sub_role": "hero",
                "sort_order": 1,
            },
            {
                "asset_key": "a2",
                "source_path": str(detail.resolve()),
                "asset_scope": "color",
                "style_key": "style-1",
                "color_key": "azul",
                "sub_role": "detail",
                "sort_order": 2,
            },
        ],
        "catalog_model": {
            "schema_version": "2",
            "catalog_version": "1",
            "category_key": "boxer",
            "product_key": "p1",
            "axes_order": ["color", "size"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": [{
                "style_key": "style-1",
                "style_label": "Style 1",
                "colors": [{
                    "color_key": "azul",
                    "color_label": "Azul",
                    "hero_asset_keys": ["a1"],
                    "detail_asset_keys": ["a2"],
                    "sizes": [],
                }],
            }],
        },
    }


def test_inspect_product_media_counts_assets(tmp_path: Path) -> None:
    product = _product(tmp_path / "p1")
    report = inspect_product_media(product)
    assert report["asset_count"] == 2
    assert report["roles"] == {"hero": 1, "detail": 1}


def test_product_media_tree_groups_by_model(tmp_path: Path) -> None:
    product = _product(tmp_path / "p1")
    tree = product_media_tree(product)
    assert tree["styles"][0]["style_key"] == "style-1"
    assert tree["styles"][0]["colors"][0]["color_key"] == "azul"
    assert tree["styles"][0]["colors"][0]["hero_asset_keys"] == ["a1"]


def test_find_orphan_media_files(tmp_path: Path) -> None:
    root = tmp_path / "p1"
    product = _product(root)
    orphans = find_orphan_media_files(product, root)
    assert [p.name for p in orphans] == ["old.png"]
```

**Step 2: Run tests and verify failure**

Run:

```bash
cd tool-src
python -m pytest tests/test_media_control_reader.py -q
```

Expected: FAIL because `reader.py` does not exist.

**Step 3: Implement reader**

Create `tool-src/src/core/media_control/reader.py`:

```python
from __future__ import annotations

from pathlib import Path
from typing import Any


def inspect_product_media(product: dict[str, Any]) -> dict[str, Any]:
    assets = product.get("media_assets", [])
    roles: dict[str, int] = {}
    scopes: dict[str, int] = {}
    for asset in assets:
        role = asset.get("sub_role") or asset.get("role") or "detail"
        scope = asset.get("asset_scope") or "legacy"
        roles[role] = roles.get(role, 0) + 1
        scopes[scope] = scopes.get(scope, 0) + 1
    return {
        "product_key": product.get("product_key", ""),
        "asset_count": len(assets),
        "roles": roles,
        "scopes": scopes,
        "has_catalog_model": bool(product.get("catalog_model")),
        "has_catalog_structure": bool(product.get("catalog_structure")),
    }


def product_media_tree(product: dict[str, Any]) -> dict[str, Any]:
    model = product.get("catalog_model") or {}
    return {
        "product_key": product.get("product_key", ""),
        "category_key": model.get("category_key", product.get("product_type", "")),
        "listing_assets": model.get("listing_assets", {"hero_asset_keys": [], "detail_asset_keys": []}),
        "styles": model.get("styles", []),
    }


def find_orphan_media_files(product: dict[str, Any], product_root: Path) -> list[Path]:
    media_root = product_root / "media"
    if not media_root.is_dir():
        return []

    referenced = {
        str(Path(asset.get("source_path", "")).resolve())
        for asset in product.get("media_assets", [])
        if asset.get("source_path")
    }
    orphans: list[Path] = []
    for path in media_root.rglob("*"):
        if path.is_file() and str(path.resolve()) not in referenced:
            orphans.append(path)
    return sorted(orphans, key=lambda p: str(p))
```

**Step 4: Run tests**

Run:

```bash
cd tool-src
python -m pytest tests/test_media_control_reader.py -q
```

Expected: PASS.

**Step 5: Commit**

```bash
git add tool-src/src/core/media_control/reader.py tool-src/tests/test_media_control_reader.py
git commit -m "feat(product-core): inspect product media state"
```

---

## Task 3: Add Doctor Validation for Media Control

**Files:**

- Create: `tool-src/src/core/media_control/doctor.py`
- Create: `tool-src/tests/test_media_control_doctor.py`

**Step 1: Write failing doctor tests**

Create `tool-src/tests/test_media_control_doctor.py`:

```python
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from core.media_control.doctor import diagnose_media_control_state


def _base_product(path: Path) -> dict:
    path.parent.mkdir(parents=True)
    path.write_bytes(b"img")
    return {
        "product_key": "p1",
        "product_type": "shawl",
        "media_assets": [{
            "asset_key": "a1",
            "source_path": str(path.resolve()),
            "asset_scope": "color",
            "style_key": "style-1",
            "color_key": "negro",
            "sub_role": "hero",
        }],
        "catalog_model": {
            "schema_version": "2",
            "catalog_version": "1",
            "category_key": "shawl",
            "product_key": "p1",
            "axes_order": ["color", "size"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": [{
                "style_key": "style-1",
                "colors": [{
                    "color_key": "negro",
                    "hero_asset_keys": ["a1"],
                    "detail_asset_keys": [],
                    "sizes": [],
                }],
            }],
        },
        "catalog_structure": {
            "schema_version": "1",
            "category_key": "shawl",
            "product_key": "p1",
            "mapping_status": "ready",
            "mapping_source": "test",
            "generated_at": "2026-07-07T00:00:00+00:00",
            "styles": [],
            "listing_level_asset_keys": [],
        },
    }


def test_diagnose_media_control_state_ready(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    product = _base_product(product_root / "media" / "style-1" / "negro" / "hero.jpg")
    with patch("core.catalog_structure.product_dir", return_value=product_root):
        report = diagnose_media_control_state(product, product_root)
    assert report["ok"] is True
    assert report["issues"] == []


def test_diagnose_missing_file(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    product = _base_product(product_root / "media" / "style-1" / "negro" / "hero.jpg")
    Path(product["media_assets"][0]["source_path"]).unlink()
    with patch("core.catalog_structure.product_dir", return_value=product_root):
        report = diagnose_media_control_state(product, product_root)
    assert report["ok"] is False
    assert "missing_media_file" in report["issues"]


def test_diagnose_unbound_registered_asset(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    product = _base_product(product_root / "media" / "style-1" / "negro" / "hero.jpg")
    product["catalog_model"]["styles"][0]["colors"][0]["hero_asset_keys"] = []
    with patch("core.catalog_structure.product_dir", return_value=product_root):
        report = diagnose_media_control_state(product, product_root)
    assert report["ok"] is False
    assert "unbound_registered_asset" in report["issues"]
```

**Step 2: Run tests and verify failure**

Run:

```bash
cd tool-src
python -m pytest tests/test_media_control_doctor.py -q
```

Expected: FAIL because `doctor.py` does not exist.

**Step 3: Implement doctor**

Create `tool-src/src/core/media_control/doctor.py`:

```python
from __future__ import annotations

from pathlib import Path
from typing import Any

from core.catalog_model import validate_catalog_model
from core.catalog_structure import validate_catalog_structure
from core.media_control.reader import find_orphan_media_files


def diagnose_media_control_state(
    product: dict[str, Any],
    product_root: Path,
) -> dict[str, Any]:
    issues: list[str] = []
    warnings: list[str] = []

    model = product.get("catalog_model")
    if not model:
        issues.append("missing_catalog_model")
    else:
        model_report = validate_catalog_model(model)
        if not model_report["ok"]:
            issues.append("invalid_catalog_model")
            warnings.extend(model_report.get("errors", []))

    structure_report = validate_catalog_structure(product)
    if not structure_report["ok"]:
        issues.append("invalid_catalog_structure")
        warnings.extend(structure_report.get("errors", []))

    media_assets = product.get("media_assets", [])
    asset_keys = {asset.get("asset_key") for asset in media_assets if asset.get("asset_key")}
    bound_keys = _collect_catalog_model_asset_keys(model or {})

    for asset in media_assets:
        source = asset.get("source_path")
        if source and not Path(source).is_file():
            issues.append("missing_media_file")
            break

    if asset_keys - bound_keys:
        issues.append("unbound_registered_asset")

    orphan_count = len(find_orphan_media_files(product, product_root))

    return {
        "product_key": product.get("product_key", ""),
        "ok": not issues,
        "issues": sorted(set(issues)),
        "warnings": warnings,
        "orphan_file_count": orphan_count,
        "asset_count": len(media_assets),
    }


def _collect_catalog_model_asset_keys(model: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    listing = model.get("listing_assets", {})
    keys.update(listing.get("hero_asset_keys", []))
    keys.update(listing.get("detail_asset_keys", []))
    for style in model.get("styles", []):
        for color in style.get("colors", []):
            keys.update(color.get("hero_asset_keys", []))
            keys.update(color.get("detail_asset_keys", []))
            for size in color.get("sizes", []):
                keys.update(size.get("hero_asset_keys", []))
                keys.update(size.get("detail_asset_keys", []))
                keys.update(size.get("size_chart_asset_keys", []))
    return keys
```

**Step 4: Run tests**

Run:

```bash
cd tool-src
python -m pytest tests/test_media_control_doctor.py -q
```

Expected: PASS.

**Step 5: Commit**

```bash
git add tool-src/src/core/media_control/doctor.py tool-src/tests/test_media_control_doctor.py
git commit -m "feat(product-core): diagnose media control state"
```

---

## Task 4: Add Archive and Audit Helpers

**Files:**

- Create: `tool-src/src/core/media_control/archive.py`
- Create: `tool-src/src/core/media_control/audit.py`
- Create: `tool-src/tests/test_media_control_archive_audit.py`

**Step 1: Write failing archive/audit tests**

Create `tool-src/tests/test_media_control_archive_audit.py`:

```python
from __future__ import annotations

import json
from pathlib import Path

from core.media_control.archive import archive_file
from core.media_control.audit import write_media_audit


def test_archive_file_moves_to_media_archive(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = product_root / "media" / "style-1" / "azul" / "old.jpg"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"old")

    archived = archive_file(product_root, source, operation_id="op1")

    assert not source.exists()
    assert archived.exists()
    assert archived.read_bytes() == b"old"
    assert "media-archive" in archived.parts
    manifest = product_root / "media-archive" / "op1" / "manifest.json"
    assert manifest.is_file()


def test_write_media_audit_writes_jsonl(tmp_path: Path) -> None:
    path = write_media_audit(
        tmp_path / "p1",
        {
            "operation_id": "op1",
            "operation": "replace",
            "product_key": "p1",
        },
    )
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["operation"] == "replace"
```

**Step 2: Run tests and verify failure**

Run:

```bash
cd tool-src
python -m pytest tests/test_media_control_archive_audit.py -q
```

Expected: FAIL because helpers do not exist.

**Step 3: Implement archive and audit**

Create `tool-src/src/core/media_control/archive.py`:

```python
from __future__ import annotations

import json
import shutil
from pathlib import Path


def archive_file(product_root: Path, source: Path, operation_id: str) -> Path:
    archive_root = product_root / "media-archive" / operation_id
    archive_root.mkdir(parents=True, exist_ok=True)

    relative = source.relative_to(product_root)
    target = archive_root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(target))

    manifest_path = archive_root / "manifest.json"
    entry = {
        "operation_id": operation_id,
        "old_path": str(source),
        "archive_path": str(target),
    }
    existing = []
    if manifest_path.is_file():
        existing = json.loads(manifest_path.read_text(encoding="utf-8"))
    existing.append(entry)
    manifest_path.write_text(
        json.dumps(existing, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target
```

Create `tool-src/src/core/media_control/audit.py`:

```python
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def write_media_audit(product_root: Path, payload: dict[str, Any]) -> Path:
    audit_dir = product_root / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    path = audit_dir / "media-control.jsonl"
    record = {
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **payload,
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return path
```

**Step 4: Run tests**

Run:

```bash
cd tool-src
python -m pytest tests/test_media_control_archive_audit.py -q
```

Expected: PASS.

**Step 5: Commit**

```bash
git add tool-src/src/core/media_control/archive.py tool-src/src/core/media_control/audit.py tool-src/tests/test_media_control_archive_audit.py
git commit -m "feat(product-core): archive and audit media mutations"
```

---

## Task 5: Implement Media Mutation Service for Replace

**Files:**

- Create: `tool-src/src/core/media_control/service.py`
- Test: `tool-src/tests/test_media_control_service.py`

**Step 1: Write failing replace tests**

Create `tool-src/tests/test_media_control_service.py`:

```python
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from core.media_control.service import replace_media_asset


def _write_product(product_root: Path, source: Path) -> dict:
    current = product_root / "media" / "style-1" / "azul" / "hero.jpg"
    current.parent.mkdir(parents=True)
    current.write_bytes(b"old")
    product = {
        "product_key": "p1",
        "product_type": "boxer",
        "media_assets": [{
            "asset_key": "a1",
            "source_path": str(current.resolve()),
            "asset_scope": "color",
            "style_key": "style-1",
            "color_key": "azul",
            "sub_role": "hero",
            "sort_order": 1,
        }],
        "catalog_model": {
            "schema_version": "2",
            "catalog_version": "1",
            "category_key": "boxer",
            "product_key": "p1",
            "axes_order": ["color", "size"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": [{
                "style_key": "style-1",
                "colors": [{
                    "color_key": "azul",
                    "hero_asset_keys": ["a1"],
                    "detail_asset_keys": [],
                    "sizes": [],
                }],
            }],
        },
    }
    product["catalog_structure"] = {
        "schema_version": "1",
        "category_key": "boxer",
        "product_key": "p1",
        "mapping_status": "ready",
        "mapping_source": "test",
        "generated_at": "2026-07-07T00:00:00+00:00",
        "styles": [],
        "listing_level_asset_keys": [],
    }
    (product_root / "product.json").write_text(json.dumps(product), encoding="utf-8")
    source.write_bytes(b"new")
    return product


def test_replace_media_asset_dry_run_does_not_write(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "new.jpg"
    _write_product(product_root, source)

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", return_value=json.loads((product_root / "product.json").read_text())):
        result = replace_media_asset("p1", "a1", source, patched_by="tester", dry_run=True)

    assert result.dry_run is True
    assert result.changed is False
    assert (product_root / "media" / "style-1" / "azul" / "hero.jpg").read_bytes() == b"old"


def test_replace_media_asset_replaces_file_and_audits(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "new.jpg"
    _write_product(product_root, source)

    def write_product(_key: str, payload: dict) -> Path:
        path = product_root / "product.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", return_value=json.loads((product_root / "product.json").read_text())), \
         patch("core.media_control.service.write_product", side_effect=write_product), \
         patch("core.catalog_structure.product_dir", return_value=product_root):
        result = replace_media_asset("p1", "a1", source, patched_by="tester", dry_run=False)

    assert result.changed is True
    assert (product_root / "media" / "style-1" / "azul" / "hero.jpg").read_bytes() == b"new"
    assert (product_root / "audit" / "media-control.jsonl").is_file()
    assert (product_root / "media-archive").is_dir()
```

**Step 2: Run tests and verify failure**

Run:

```bash
cd tool-src
python -m pytest tests/test_media_control_service.py::test_replace_media_asset_dry_run_does_not_write -q
```

Expected: FAIL because `service.py` does not exist.

**Step 3: Implement replace service**

Create `tool-src/src/core/media_control/service.py` with:

```python
from __future__ import annotations

import shutil
import uuid
from pathlib import Path

from core.catalog_structure import rebuild_catalog_structure, validate_catalog_structure
from core.media_control.archive import archive_file
from core.media_control.audit import write_media_audit
from core.media_control.doctor import diagnose_media_control_state
from core.media_control.models import MediaControlError, MediaMutationResult, validate_role
from runtime.paths import product_dir
from runtime.product_store import read_product, write_product


def replace_media_asset(
    product_key: str,
    asset_key: str,
    new_file: Path,
    *,
    patched_by: str,
    dry_run: bool = False,
) -> MediaMutationResult:
    product_root = product_dir(product_key)
    product = read_product(product_key)
    asset = _find_asset(product, asset_key)
    source_path = Path(asset.get("source_path", ""))
    if not source_path.is_file():
        raise MediaControlError(f"Current media file not found: {source_path}")
    if not new_file.is_file():
        raise MediaControlError(f"Replacement file not found: {new_file}")

    if dry_run:
        return MediaMutationResult(
            product_key=product_key,
            operation="replace",
            dry_run=True,
            changed=False,
            messages=[f"Would replace {asset_key} file"],
        )

    operation_id = f"media-replace-{uuid.uuid4().hex[:12]}"
    archive_file(product_root, source_path, operation_id)
    shutil.copy2(new_file, source_path)

    product = rebuild_catalog_structure(product)
    _require_valid_after_write(product, product_root)
    write_product(product_key, product)
    audit_path = write_media_audit(product_root, {
        "operation_id": operation_id,
        "operation": "replace",
        "product_key": product_key,
        "asset_key": asset_key,
        "patched_by": patched_by,
    })
    return MediaMutationResult(
        product_key=product_key,
        operation="replace",
        dry_run=False,
        changed=True,
        messages=[f"Replaced {asset_key}"],
        audit_path=audit_path,
    )


def set_media_role(
    product_key: str,
    asset_key: str,
    role: str,
    *,
    patched_by: str,
    dry_run: bool = False,
) -> MediaMutationResult:
    raise NotImplementedError


def reorder_media_asset(
    product_key: str,
    asset_key: str,
    sort_order: int,
    *,
    patched_by: str,
    dry_run: bool = False,
) -> MediaMutationResult:
    raise NotImplementedError


def remove_media_asset(
    product_key: str,
    asset_key: str,
    *,
    patched_by: str,
    dry_run: bool = False,
) -> MediaMutationResult:
    raise NotImplementedError


def gc_orphan_media(
    product_key: str,
    *,
    patched_by: str,
    dry_run: bool = True,
) -> MediaMutationResult:
    raise NotImplementedError


def _find_asset(product: dict, asset_key: str) -> dict:
    for asset in product.get("media_assets", []):
        if asset.get("asset_key") == asset_key:
            return asset
    raise MediaControlError(f"Asset not found: {asset_key}")


def _require_valid_after_write(product: dict, product_root: Path) -> None:
    report = validate_catalog_structure(product)
    if not report["ok"]:
        raise MediaControlError("; ".join(report.get("errors", [])))
    doctor = diagnose_media_control_state(product, product_root)
    blocking = [issue for issue in doctor.get("issues", []) if issue != "unbound_registered_asset"]
    if blocking:
        raise MediaControlError(f"Media doctor failed: {blocking}")
```

Implementation notes:

- The `NotImplementedError` stubs are temporary so imports can be wired task by task.
- Keep `replace` preserving the existing `asset_key` and `source_path`.
- Archive old file before copying the new file.

**Step 4: Run replace tests**

Run:

```bash
cd tool-src
python -m pytest tests/test_media_control_service.py::test_replace_media_asset_dry_run_does_not_write tests/test_media_control_service.py::test_replace_media_asset_replaces_file_and_audits -q
```

Expected: PASS.

**Step 5: Commit**

```bash
git add tool-src/src/core/media_control/service.py tool-src/tests/test_media_control_service.py
git commit -m "feat(product-core): replace registered media assets"
```

---

## Task 6: Implement Set-Role and Reorder

**Files:**

- Modify: `tool-src/src/core/media_control/service.py`
- Test: `tool-src/tests/test_media_control_service.py`

**Step 1: Add failing tests**

Append:

```python
from core.media_control.service import reorder_media_asset, set_media_role


def test_set_media_role_moves_asset_between_role_buckets(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "new.jpg"
    _write_product(product_root, source)

    def read_product(_key: str) -> dict:
        return json.loads((product_root / "product.json").read_text())

    def write_product(_key: str, payload: dict) -> Path:
        path = product_root / "product.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", side_effect=read_product), \
         patch("core.media_control.service.write_product", side_effect=write_product), \
         patch("core.catalog_structure.product_dir", return_value=product_root):
        result = set_media_role("p1", "a1", "detail", patched_by="tester")

    saved = read_product("p1")
    color = saved["catalog_model"]["styles"][0]["colors"][0]
    assert result.changed is True
    assert saved["media_assets"][0]["sub_role"] == "detail"
    assert color["hero_asset_keys"] == []
    assert color["detail_asset_keys"] == ["a1"]


def test_reorder_media_asset_updates_sort_order(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "new.jpg"
    _write_product(product_root, source)

    def read_product(_key: str) -> dict:
        return json.loads((product_root / "product.json").read_text())

    def write_product(_key: str, payload: dict) -> Path:
        path = product_root / "product.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", side_effect=read_product), \
         patch("core.media_control.service.write_product", side_effect=write_product), \
         patch("core.catalog_structure.product_dir", return_value=product_root):
        result = reorder_media_asset("p1", "a1", 5, patched_by="tester")

    saved = read_product("p1")
    assert result.changed is True
    assert saved["media_assets"][0]["sort_order"] == 5
```

**Step 2: Run tests and verify failure**

Run:

```bash
cd tool-src
python -m pytest tests/test_media_control_service.py::test_set_media_role_moves_asset_between_role_buckets tests/test_media_control_service.py::test_reorder_media_asset_updates_sort_order -q
```

Expected: FAIL with `NotImplementedError`.

**Step 3: Implement role and reorder logic**

In `service.py`, replace `set_media_role` and `reorder_media_asset` stubs:

```python
def set_media_role(
    product_key: str,
    asset_key: str,
    role: str,
    *,
    patched_by: str,
    dry_run: bool = False,
) -> MediaMutationResult:
    normalized_role = validate_role(role)
    product_root = product_dir(product_key)
    product = read_product(product_key)
    asset = _find_asset(product, asset_key)

    if dry_run:
        return MediaMutationResult(product_key, "set-role", True, False, [f"Would set {asset_key} to {normalized_role}"])

    old_role = asset.get("sub_role", "detail")
    asset["sub_role"] = normalized_role
    asset["role"] = normalized_role
    _move_asset_between_model_role_buckets(product.get("catalog_model", {}), asset_key, old_role, normalized_role)
    product = rebuild_catalog_structure(product)
    _require_valid_after_write(product, product_root)
    write_product(product_key, product)
    audit_path = write_media_audit(product_root, {
        "operation_id": f"media-set-role-{uuid.uuid4().hex[:12]}",
        "operation": "set-role",
        "product_key": product_key,
        "asset_key": asset_key,
        "old_role": old_role,
        "new_role": normalized_role,
        "patched_by": patched_by,
    })
    return MediaMutationResult(product_key, "set-role", False, True, [f"Set {asset_key} to {normalized_role}"], audit_path)


def reorder_media_asset(
    product_key: str,
    asset_key: str,
    sort_order: int,
    *,
    patched_by: str,
    dry_run: bool = False,
) -> MediaMutationResult:
    if sort_order < 0:
        raise MediaControlError("sort_order must be >= 0")
    product_root = product_dir(product_key)
    product = read_product(product_key)
    asset = _find_asset(product, asset_key)
    if dry_run:
        return MediaMutationResult(product_key, "reorder", True, False, [f"Would set {asset_key} sort_order to {sort_order}"])
    old_order = asset.get("sort_order")
    asset["sort_order"] = sort_order
    product = rebuild_catalog_structure(product)
    _require_valid_after_write(product, product_root)
    write_product(product_key, product)
    audit_path = write_media_audit(product_root, {
        "operation_id": f"media-reorder-{uuid.uuid4().hex[:12]}",
        "operation": "reorder",
        "product_key": product_key,
        "asset_key": asset_key,
        "old_sort_order": old_order,
        "new_sort_order": sort_order,
        "patched_by": patched_by,
    })
    return MediaMutationResult(product_key, "reorder", False, True, [f"Reordered {asset_key}"], audit_path)
```

Add helper:

```python
def _move_asset_between_model_role_buckets(
    model: dict,
    asset_key: str,
    old_role: str,
    new_role: str,
) -> None:
    new_bucket_name = _bucket_names_for_role(new_role)[0]
    containing_node = None

    for node, bucket_name, bucket in _iter_model_asset_buckets(model):
        if asset_key in bucket:
            containing_node = node
            break

    if containing_node is None:
        raise MediaControlError(f"Asset {asset_key} is not bound in catalog_model")

    # Remove from every role bucket in the same node. This is safer than trusting
    # the old media_assets.sub_role value when historical data is partially stale.
    for bucket_name in ("hero_asset_keys", "detail_asset_keys", "size_chart_asset_keys"):
        bucket = containing_node.setdefault(bucket_name, [])
        bucket[:] = [k for k in bucket if k != asset_key]

    target = containing_node.setdefault(new_bucket_name, [])
    if asset_key not in target:
        target.append(asset_key)


def _unbind_asset_from_model(model: dict, asset_key: str) -> None:
    for _node, _bucket_name, bucket in _iter_model_asset_buckets(model):
        bucket[:] = [k for k in bucket if k != asset_key]


def _bucket_names_for_role(role: str) -> list[str]:
    if role == "hero":
        return ["hero_asset_keys"]
    if role == "size_chart":
        return ["size_chart_asset_keys"]
    return ["detail_asset_keys"]


def _iter_model_asset_buckets(model: dict):
    listing = model.get("listing_assets", {})
    for name in ("hero_asset_keys", "detail_asset_keys"):
        yield listing, name, listing.setdefault(name, [])
    for style in model.get("styles", []):
        for color in style.get("colors", []):
            for name in ("hero_asset_keys", "detail_asset_keys"):
                yield color, name, color.setdefault(name, [])
            for size in color.get("sizes", []):
                for name in ("hero_asset_keys", "detail_asset_keys", "size_chart_asset_keys"):
                    yield size, name, size.setdefault(name, [])
```

**Step 4: Run tests**

Run:

```bash
cd tool-src
python -m pytest tests/test_media_control_service.py -q
```

Expected: PASS.

**Step 5: Commit**

```bash
git add tool-src/src/core/media_control/service.py tool-src/tests/test_media_control_service.py
git commit -m "feat(product-core): update media asset role and order"
```

---

## Task 7: Implement Remove and GC

**Files:**

- Modify: `tool-src/src/core/media_control/service.py`
- Test: `tool-src/tests/test_media_control_service.py`

**Step 1: Add failing tests**

Append:

```python
from core.media_control.service import gc_orphan_media, remove_media_asset


def test_remove_media_asset_unbinds_unregisters_and_archives(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "new.jpg"
    _write_product(product_root, source)

    def read_product(_key: str) -> dict:
        return json.loads((product_root / "product.json").read_text())

    def write_product(_key: str, payload: dict) -> Path:
        path = product_root / "product.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", side_effect=read_product), \
         patch("core.media_control.service.write_product", side_effect=write_product), \
         patch("core.catalog_structure.product_dir", return_value=product_root):
        result = remove_media_asset("p1", "a1", patched_by="tester")

    saved = read_product("p1")
    assert result.changed is True
    assert saved["media_assets"] == []
    assert saved["catalog_model"]["styles"][0]["colors"][0]["hero_asset_keys"] == []
    assert (product_root / "media-archive").is_dir()


def test_gc_orphan_media_archives_unregistered_files(tmp_path: Path) -> None:
    product_root = tmp_path / "p1"
    source = tmp_path / "new.jpg"
    _write_product(product_root, source)
    orphan = product_root / "media" / "style-1" / "azul" / "old-orphan.jpg"
    orphan.write_bytes(b"orphan")

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", return_value=json.loads((product_root / "product.json").read_text())):
        dry = gc_orphan_media("p1", patched_by="tester", dry_run=True)
    assert dry.changed is False
    assert orphan.exists()

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", return_value=json.loads((product_root / "product.json").read_text())):
        applied = gc_orphan_media("p1", patched_by="tester", dry_run=False)
    assert applied.changed is True
    assert not orphan.exists()
    assert (product_root / "media-archive").is_dir()
```

**Step 2: Run tests and verify failure**

Run:

```bash
cd tool-src
python -m pytest tests/test_media_control_service.py::test_remove_media_asset_unbinds_unregisters_and_archives tests/test_media_control_service.py::test_gc_orphan_media_archives_unregistered_files -q
```

Expected: FAIL with `NotImplementedError`.

**Step 3: Implement remove and gc**

Replace stubs:

```python
def remove_media_asset(
    product_key: str,
    asset_key: str,
    *,
    patched_by: str,
    dry_run: bool = False,
) -> MediaMutationResult:
    product_root = product_dir(product_key)
    product = read_product(product_key)
    asset = _find_asset(product, asset_key)
    source_path = Path(asset.get("source_path", ""))

    if dry_run:
        return MediaMutationResult(product_key, "remove", True, False, [f"Would remove {asset_key}"])

    operation_id = f"media-remove-{uuid.uuid4().hex[:12]}"
    if source_path.is_file():
        archive_file(product_root, source_path, operation_id)
    product["media_assets"] = [
        a for a in product.get("media_assets", [])
        if a.get("asset_key") != asset_key
    ]
    _unbind_asset_from_model(product.get("catalog_model", {}), asset_key)
    product = rebuild_catalog_structure(product)
    write_product(product_key, product)
    audit_path = write_media_audit(product_root, {
        "operation_id": operation_id,
        "operation": "remove",
        "product_key": product_key,
        "asset_key": asset_key,
        "patched_by": patched_by,
    })
    return MediaMutationResult(product_key, "remove", False, True, [f"Removed {asset_key}"], audit_path)


def gc_orphan_media(
    product_key: str,
    *,
    patched_by: str,
    dry_run: bool = True,
) -> MediaMutationResult:
    product_root = product_dir(product_key)
    product = read_product(product_key)
    from core.media_control.reader import find_orphan_media_files

    orphans = find_orphan_media_files(product, product_root)
    if dry_run:
        return MediaMutationResult(product_key, "gc", True, False, [f"Would archive {len(orphans)} orphan files"])
    operation_id = f"media-gc-{uuid.uuid4().hex[:12]}"
    for path in orphans:
        archive_file(product_root, path, operation_id)
    audit_path = write_media_audit(product_root, {
        "operation_id": operation_id,
        "operation": "gc",
        "product_key": product_key,
        "orphan_count": len(orphans),
        "patched_by": patched_by,
    })
    return MediaMutationResult(product_key, "gc", False, bool(orphans), [f"Archived {len(orphans)} orphan files"], audit_path)
```

Add helper if it was not already added in Task 6:

```python
def _unbind_asset_from_model(model: dict, asset_key: str) -> None:
    for _node, _bucket_name, bucket in _iter_model_asset_buckets(model):
        bucket[:] = [k for k in bucket if k != asset_key]
```

Implementation note:

- `remove` may leave a color with no hero; that is allowed, but `doctor` should report the risk in a later enhancement if required.
- Do not hard-delete anything.

**Step 4: Run tests**

Run:

```bash
cd tool-src
python -m pytest tests/test_media_control_service.py -q
```

Expected: PASS.

**Step 5: Commit**

```bash
git add tool-src/src/core/media_control/service.py tool-src/tests/test_media_control_service.py
git commit -m "feat(product-core): remove and garbage collect media assets"
```

---

## Task 8: Wire CLI Commands

**Files:**

- Modify: `tool-src/src/cli/main.py`
- Create: `tool-src/tests/test_media_control_cli.py`

**Step 1: Write failing CLI tests**

Create `tool-src/tests/test_media_control_cli.py`:

```python
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from cli.main import main


def test_media_inspect_cli_prints_json(capsys) -> None:
    product = {
        "product_key": "p1",
        "product_type": "shawl",
        "media_assets": [],
        "catalog_model": {
            "schema_version": "2",
            "catalog_version": "1",
            "category_key": "shawl",
            "product_key": "p1",
            "axes_order": ["color", "size"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": [],
        },
        "catalog_structure": {
            "schema_version": "1",
            "category_key": "shawl",
            "product_key": "p1",
            "mapping_status": "degraded",
            "mapping_source": "test",
            "generated_at": "2026-07-07T00:00:00+00:00",
            "styles": [],
            "listing_level_asset_keys": [],
        },
    }
    with patch("cli.main.read_product", return_value=product):
        rc = main(["product", "media", "inspect", "--product-key", "p1", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["product_key"] == "p1"


def test_media_replace_cli_requires_patched_by(tmp_path: Path) -> None:
    file_path = tmp_path / "new.jpg"
    file_path.write_bytes(b"new")
    rc = main([
        "product", "media", "replace",
        "--product-key", "p1",
        "--asset-key", "a1",
        "--file", str(file_path),
    ])
    assert rc == 2
```

**Step 2: Run tests and verify failure**

Run:

```bash
cd tool-src
python -m pytest tests/test_media_control_cli.py -q
```

Expected: FAIL because CLI commands do not exist or are not wired.

**Step 3: Add argparse subcommands**

In `tool-src/src/cli/main.py`, extend existing `product media` parser:

Add imports near the existing core/runtime imports:

```python
from pathlib import Path

from core.media_control.doctor import diagnose_media_control_state
from core.media_control.models import MediaControlError
from core.media_control.reader import (
    find_orphan_media_files,
    inspect_product_media,
    product_media_tree,
)
from core.media_control.service import (
    gc_orphan_media,
    remove_media_asset,
    reorder_media_asset,
    replace_media_asset,
    set_media_role,
)
from runtime.paths import product_dir
from runtime.product_store import read_product
```

```python
media_inspect_parser = media_subparsers.add_parser("inspect")
media_inspect_parser.add_argument("--product-key", required=True)
media_inspect_parser.add_argument("--json", action="store_true", default=False)

media_tree_parser = media_subparsers.add_parser("tree")
media_tree_parser.add_argument("--product-key", required=True)
media_tree_parser.add_argument("--json", action="store_true", default=False)

media_doctor_parser = media_subparsers.add_parser("doctor")
media_doctor_parser.add_argument("--product-key", required=True)
media_doctor_parser.add_argument("--json", action="store_true", default=False)

media_orphans_parser = media_subparsers.add_parser("orphans")
media_orphans_parser.add_argument("--product-key", required=True)
media_orphans_parser.add_argument("--json", action="store_true", default=False)

media_replace_parser = media_subparsers.add_parser("replace")
media_replace_parser.add_argument("--product-key", required=True)
media_replace_parser.add_argument("--asset-key", required=True)
media_replace_parser.add_argument("--file", required=True)
media_replace_parser.add_argument("--patched-by", required=True)
media_replace_parser.add_argument("--dry-run", action="store_true", default=False)

media_set_role_parser = media_subparsers.add_parser("set-role")
media_set_role_parser.add_argument("--product-key", required=True)
media_set_role_parser.add_argument("--asset-key", required=True)
media_set_role_parser.add_argument("--role", required=True)
media_set_role_parser.add_argument("--patched-by", required=True)
media_set_role_parser.add_argument("--dry-run", action="store_true", default=False)

media_reorder_parser = media_subparsers.add_parser("reorder")
media_reorder_parser.add_argument("--product-key", required=True)
media_reorder_parser.add_argument("--asset-key", required=True)
media_reorder_parser.add_argument("--sort-order", type=int, required=True)
media_reorder_parser.add_argument("--patched-by", required=True)
media_reorder_parser.add_argument("--dry-run", action="store_true", default=False)

media_remove_parser = media_subparsers.add_parser("remove")
media_remove_parser.add_argument("--product-key", required=True)
media_remove_parser.add_argument("--asset-key", required=True)
media_remove_parser.add_argument("--patched-by", required=True)
media_remove_parser.add_argument("--dry-run", action="store_true", default=False)

media_gc_parser = media_subparsers.add_parser("gc")
media_gc_parser.add_argument("--product-key", required=True)
media_gc_parser.add_argument("--patched-by", required=True)
media_gc_parser.add_argument("--apply", action="store_true", default=False)
```

Add runner functions:

```python
def _print_json_or_summary(payload: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
```

Then wire each command using:

- `inspect_product_media`
- `product_media_tree`
- `diagnose_media_control_state`
- `find_orphan_media_files`
- `replace_media_asset`
- `set_media_role`
- `reorder_media_asset`
- `remove_media_asset`
- `gc_orphan_media`

Also add `MediaControlError` to the exception tuple in `main`.

**Step 4: Run CLI tests**

Run:

```bash
cd tool-src
python -m pytest tests/test_media_control_cli.py -q
```

Expected: PASS.

**Step 5: Run CLI help smoke test**

Run:

```bash
cd tool-src
python -m cli.main product media --help
```

Expected output includes:

- `inspect`
- `tree`
- `doctor`
- `orphans`
- `replace`
- `set-role`
- `reorder`
- `remove`
- `gc`

**Step 6: Commit**

```bash
git add tool-src/src/cli/main.py tool-src/tests/test_media_control_cli.py
git commit -m "feat(product-core): expose media control CLI"
```

---

## Task 9: Add Integration Test on Realistic Product Shape

**Files:**

- Create: `tool-src/tests/test_media_control_integration.py`

**Step 1: Write integration test**

Create a test that exercises the closed loop:

```python
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from core.media_control.doctor import diagnose_media_control_state
from core.media_control.service import reorder_media_asset, set_media_role


def test_media_control_closed_loop_updates_catalog_structure(tmp_path: Path) -> None:
    product_root = tmp_path / "products" / "boxer-1"
    media = product_root / "media" / "style-1" / "azul"
    media.mkdir(parents=True)
    hero = media / "hero.jpg"
    detail = media / "detail-1.jpg"
    hero.write_bytes(b"hero")
    detail.write_bytes(b"detail")

    product = {
        "product_key": "boxer-1",
        "product_type": "boxer",
        "media_assets": [
            {"asset_key": "a1", "source_path": str(hero.resolve()), "asset_scope": "color", "style_key": "style-1", "color_key": "azul", "sub_role": "hero", "sort_order": 1},
            {"asset_key": "a2", "source_path": str(detail.resolve()), "asset_scope": "color", "style_key": "style-1", "color_key": "azul", "sub_role": "detail", "sort_order": 2},
        ],
        "catalog_model": {
            "schema_version": "2",
            "catalog_version": "1",
            "category_key": "boxer",
            "product_key": "boxer-1",
            "axes_order": ["color", "size"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": [{"style_key": "style-1", "colors": [{"color_key": "azul", "hero_asset_keys": ["a1"], "detail_asset_keys": ["a2"], "sizes": []}]}],
        },
        "catalog_structure": {
            "schema_version": "1",
            "category_key": "boxer",
            "product_key": "boxer-1",
            "mapping_status": "ready",
            "mapping_source": "test",
            "generated_at": "2026-07-07T00:00:00+00:00",
            "styles": [],
            "listing_level_asset_keys": [],
        },
    }
    (product_root / "product.json").write_text(json.dumps(product, ensure_ascii=False), encoding="utf-8")

    def read_product(_key: str) -> dict:
        return json.loads((product_root / "product.json").read_text())

    def write_product(_key: str, payload: dict) -> Path:
        path = product_root / "product.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    with patch("core.media_control.service.product_dir", return_value=product_root), \
         patch("core.media_control.service.read_product", side_effect=read_product), \
         patch("core.media_control.service.write_product", side_effect=write_product), \
         patch("core.catalog_structure.product_dir", return_value=product_root):
        set_media_role("boxer-1", "a2", "hero", patched_by="tester")
        reorder_media_asset("boxer-1", "a2", 0, patched_by="tester")

    saved = read_product("boxer-1")
    report = diagnose_media_control_state(saved, product_root)
    assert report["ok"] is True
    assert saved["catalog_structure"]["mapping_source"] == "compiled_from_catalog_model_v2"
    assert "a2" in saved["catalog_structure"]["styles"][0]["variants"][0]["hero_asset_keys"]
```

**Step 2: Run integration test**

Run:

```bash
cd tool-src
python -m pytest tests/test_media_control_integration.py -q
```

Expected: PASS.

**Step 3: Commit**

```bash
git add tool-src/tests/test_media_control_integration.py
git commit -m "test(product-core): cover media control closed loop"
```

---

## Task 10: Documentation and Full Regression

**Files:**

- Modify: `docs/superpowers/specs/2026-07-06-product-media-control-design.md`
- Create or Modify: `tool-src/docs/plans/README.md` only if an existing operational docs index exists

**Step 1: Update spec status**

In `docs/superpowers/specs/2026-07-06-product-media-control-design.md`, append a short implementation status section:

```markdown
## 19. Phase 1 Implementation Status

Phase 1 implemented:

- `product media inspect`
- `product media tree`
- `product media doctor`
- `product media orphans`
- `product media replace`
- `product media set-role`
- `product media reorder`
- `product media remove`
- `product media gc`

Phase 2 remains:

- `import`
- `add`
- `move`
- `restore`
- Browser/API writes
```

**Step 2: Run targeted tests**

Run:

```bash
cd tool-src
python -m pytest \
  tests/test_media_control_models.py \
  tests/test_media_control_reader.py \
  tests/test_media_control_doctor.py \
  tests/test_media_control_archive_audit.py \
  tests/test_media_control_service.py \
  tests/test_media_control_cli.py \
  tests/test_media_control_integration.py \
  -q
```

Expected: all pass.

**Step 3: Run product-core regression**

Run:

```bash
cd tool-src
python -m pytest tests/ -q
```

Expected: all existing tests pass or only documented pre-existing failures remain.

**Step 4: Run real workspace smoke checks**

Run:

```bash
cd tool-src
python -m cli.main product media inspect --product-key boxer-nino-001 --json
python -m cli.main product media tree --product-key boxer-nino-001 --json
python -m cli.main product media doctor --product-key boxer-nino-001 --json
python -m cli.main product media orphans --product-key boxer-nino-001 --json
```

Expected:

- inspect returns asset counts
- tree returns 5 styles for `boxer-nino-001`
- doctor returns `ok: true`
- orphans returns empty list after the previous cleanup

**Step 5: Commit**

```bash
git add docs/superpowers/specs/2026-07-06-product-media-control-design.md
git commit -m "docs(product-core): document media control phase one"
```

---

## Final Acceptance Criteria

The developer may report completion only when all are true:

- `product media --help` shows all Phase 1 commands.
- `replace` preserves `asset_key` and archives the old file.
- `set-role` updates both `media_assets` and `catalog_model` role buckets.
- `reorder` updates asset order without moving files.
- `remove` unregisters the asset and archives the file.
- `gc` archives only unregistered files and does not alter registered assets.
- Every write command supports `--dry-run`.
- Every successful write emits `audit/media-control.jsonl`.
- `catalog_structure` is rebuilt through existing compiler and validator.
- Targeted tests pass.
- Full `tool-src/tests` regression passes or only known pre-existing failures remain.

## Developer Handoff

Implement tasks in order. Do not skip failing-test steps. Keep `product_patch.py` unchanged for media fields. If the existing catalog compiler blocks a valid media operation, stop and report the exact failing product shape instead of adding a workaround in the media control layer.
