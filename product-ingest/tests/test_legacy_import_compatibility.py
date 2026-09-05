"""V2 S3-01 legacy import compatibility.

The V2 `src/product_ingest` package must coexist with the legacy root modules
(raw_ingest, manifest_builder, ingest_pipeline, ...) and must not shadow,
break or depend on them.  No legacy behavior assertions here — the existing
legacy tests cover behavior.
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent

sys.path.insert(0, str(PROJECT))

LEGACY_MODULES = (
    "raw_ingest",
    "manifest_builder",
    "ingest_pipeline",
    "media_pipeline",
    "document_readers",
    "llm_client",
)


def test_legacy_root_modules_still_importable() -> None:
    for name in LEGACY_MODULES:
        module = __import__(name)
        assert module.__file__ is not None
        assert Path(module.__file__).parent == PROJECT  # from project root, not src


def test_product_ingest_import_does_not_pull_legacy_modules() -> None:
    # Drop any pre-imported legacy modules so this is a clean check.
    for name in LEGACY_MODULES:
        sys.modules.pop(name, None)
    import product_ingest  # noqa: F401
    for name in LEGACY_MODULES:
        assert name not in sys.modules, (
            f"product_ingest unexpectedly imports legacy module {name}"
        )


def test_product_ingest_public_api_and_legacy_coexist() -> None:
    from product_ingest import (
        BatchLimits,
        IntakeService,
        ItemStatus,
        ProblemCode,
        UploadItem,
        __version__,
        decode_image,
        render_normalized,
    )
    import product_ingest.contracts as contracts
    import product_ingest.intake as intake_mod
    import product_ingest.manifest as manifest_mod
    import product_ingest.media as media_mod

    assert __version__ == "0.1.0"
    assert ProblemCode.GEOMETRY_MIN_SIDE.value == "GEOMETRY_MIN_SIDE"
    assert ItemStatus.ACCEPTED.value == "ACCEPTED"
    assert issubclass(IntakeService, object)
    assert callable(decode_image) and callable(render_normalized)
    assert BatchLimits().max_files > 0

    # every public module resolves to the src package, not a root module
    for mod in (contracts, intake_mod, manifest_mod, media_mod):
        assert str(Path(mod.__file__).resolve()).startswith(
            str((PROJECT / "src").resolve())
        )

    # legacy import still works side by side
    import raw_ingest
    import manifest_builder

    assert raw_ingest is not None and manifest_builder is not None
