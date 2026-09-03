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
