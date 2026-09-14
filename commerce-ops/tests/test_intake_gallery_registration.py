"""Intake Product Apply → Gallery 原子登记回归测试。"""

from __future__ import annotations

import sqlite3
from dataclasses import replace

import pytest

from commerce_ops.application.product import (
    InitialHeroVersionIntent,
    HeroVersionBinding,
    decode_initial_hero_version_intent,
    encode_initial_hero_version_intent,
)
from commerce_ops.application.product.gallery import GalleryAssetFact
from commerce_ops.application.contracts.errors import CommerceOpsError
from commerce_ops.infrastructure.sqlite import SQLiteMutationUnitOfWork
from commerce_ops.infrastructure.sqlite.gallery_repository import SQLiteProductGalleryRepository

from test_sqlite_product_hero_uow import (
    PRODUCT_KEY,
    _artifact,
    _audit,
    _hero_intent,
    _intent,
    _journal,
    _metadata,
    _migrated_database,
    _request,
    _select,
    _at,
)


_SHA = "a" * 64


def _gallery_hero() -> InitialHeroVersionIntent:
    """两个 Hero binding 共享一 SHA，持久 Gallery facts 只能出现一份。"""
    return replace(
        _hero_intent(
            bindings=(
                HeroVersionBinding(variant_id="v-1", sha256=_SHA),
                HeroVersionBinding(variant_id="v-2", sha256=_SHA),
            )
        ),
        gallery_assets=(
            GalleryAssetFact(
                sha256=_SHA,
                basename="hero.jpg",
                image_format="jpeg",
                width=800,
                height=1000,
                byte_size=12,
            ),
        ),
    )


def test_finalize_registers_hero_and_detail_same_sha_once(tmp_path) -> None:
    database = _migrated_database(str(tmp_path / "finalize.db"))
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    request = _request()
    hero = _gallery_hero()

    uow.create_product_pending(intent, journal, _artifact(), request, hero_intent=hero)
    completed, _ = uow.finalize_product_success(
        _metadata(intent, journal), _audit(intent, journal), _at(10)
    )

    assets = SQLiteProductGalleryRepository(database).list(PRODUCT_KEY)
    assert completed.status.value == "completed"
    assert len(assets) == 1
    assert assets[0].sha256 == _SHA
    assert _select(str(tmp_path / "finalize.db"), "SELECT count(*) AS n FROM media_asset_facts")[0]["n"] == 1


def test_resume_registers_gallery_from_persisted_intent(tmp_path) -> None:
    database = _migrated_database(str(tmp_path / "resume.db"))
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(
        intent, journal, _artifact(), _request(), hero_intent=_gallery_hero()
    )

    # Reconstructing a new UoW proves resume reads the immutable stored intent.
    resumed = SQLiteMutationUnitOfWork(database).resume_success(
        _metadata(intent, journal), _audit(intent, journal), _at(20)
    )
    assets = SQLiteProductGalleryRepository(database).list(PRODUCT_KEY)
    assert resumed.status.value == "completed"
    assert tuple(asset.sha256 for asset in assets) == (_SHA,)


def test_gallery_registration_failure_rolls_back_finalize(tmp_path, monkeypatch) -> None:
    database = _migrated_database(str(tmp_path / "rollback.db"))
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(
        intent, journal, _artifact(), _request(), hero_intent=_gallery_hero()
    )
    original = uow._gallery.register_locked

    def fail_after_gallery_write(conn: sqlite3.Connection, asset: object):
        original(conn, asset)
        raise sqlite3.OperationalError("synthetic test failure")

    monkeypatch.setattr(uow._gallery, "register_locked", fail_after_gallery_write)
    with pytest.raises(CommerceOpsError):
        uow.finalize_product_success(
            _metadata(intent, journal), _audit(intent, journal), _at(10)
        )

    db_path = str(tmp_path / "rollback.db")
    assert SQLiteProductGalleryRepository(database).list(PRODUCT_KEY) == ()
    assert _select(db_path, "SELECT count(*) AS n FROM product_revisions")[0]["n"] == 0
    assert _select(db_path, "SELECT count(*) AS n FROM audit_events")[0]["n"] == 0
    assert _select(db_path, "SELECT status FROM mutation_journal")[0]["status"] == "pending"


def test_legacy_hero_intent_bytes_round_trip_without_gallery_field() -> None:
    legacy = (
        '{"bindings":[{"sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",'
        '"variant_id":"v-1"},{"sha256":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",'
        '"variant_id":"v-2"}],"hero_version_id":"hv-0001","product_key":"cal-0001",'
        '"version_name":"\\u9996\\u7248\\u4e3b\\u56fe"}'
    )
    decoded = decode_initial_hero_version_intent(legacy)
    assert encode_initial_hero_version_intent(decoded) == legacy
    assert decoded.gallery_assets == ()
