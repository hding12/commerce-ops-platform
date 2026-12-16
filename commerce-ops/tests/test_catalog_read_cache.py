import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from commerce_ops.cli.bootstrap import open_runtime
from commerce_ops.cli.media_composition import build_media_api_services
from commerce_ops.application.contracts import CommerceOpsError, ExecutionContext, Source
from commerce_ops.application.product.catalog import ProductCatalogQueryService
from test_product_catalog_web import _RevisionSeeder, _seeded_runtime, _product, _read_context
from test_gallery_thumbnail import image_bytes


def setup_products(tmp_path):
    rt = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(rt)
    for key in ("alpha", "beta"):
        seeder.seed(_product(key, key), revision_id=key+"-r1", revision_number=1, mutation_id=key+"-m1")
    return rt


def trace_decode(monkeypatch):
    seen = []
    real = ProductCatalogQueryService._decode_product
    def traced(self, row):
        seen.append(row.product_key)
        return real(self, row)
    monkeypatch.setattr(ProductCatalogQueryService, "_decode_product", traced)
    return seen


def test_fresh_after_restart_and_only_changed_products_decoded(tmp_path, monkeypatch):
    rt = setup_products(tmp_path)
    first = rt.product_catalog_query.list_products(_read_context())
    seen = trace_decode(monkeypatch)
    service = open_runtime(rt.config).product_catalog_query
    assert service.list_products(_read_context()) == first
    assert seen == []
    with pytest.raises(CommerceOpsError):
        service.list_products(ExecutionContext(actor="alice", source=Source.WEB, capabilities=frozenset()))
    _RevisionSeeder(rt).seed(_product("beta", "Nuevo"), revision_id="beta-r2",
                             revision_number=2, mutation_id="beta-m2", parent_revision_id="beta-r1")
    assert [i.name for i in service.list_products(_read_context()).items] == ["alpha", "Nuevo"]
    assert seen == ["beta"]


def test_corrupt_revision_never_returned_from_cache(tmp_path):
    rt = setup_products(tmp_path)
    rt.product_catalog_query.list_products(_read_context())
    path = Path(rt.data_paths.revisions_root)/"alpha"/"alpha-r1"/"product.json"
    path.write_bytes(b"x" * path.stat().st_size)
    with pytest.raises(CommerceOpsError):
        rt.product_catalog_query.list_products(_read_context())


def test_read_cache_symlink_never_followed(tmp_path):
    rt = setup_products(tmp_path)
    other = tmp_path/"elsewhere"
    other.mkdir()
    (Path(rt.config.data_root)/".read-cache-v1").symlink_to(other, target_is_directory=True)
    assert len(rt.product_catalog_query.list_products(_read_context()).items) == 2
    assert not list(other.iterdir())


def test_concurrent_first_read_builds_once(tmp_path, monkeypatch):
    rt = setup_products(tmp_path)
    seen = trace_decode(monkeypatch)
    with ThreadPoolExecutor(4) as pool:
        rows = list(pool.map(lambda _: rt.product_catalog_query.list_products(_read_context()), range(4)))
    assert all(x == rows[0] for x in rows)
    assert sorted(seen) == ["alpha", "beta"]


def test_restart_thumbnail_cache_checks_source_and_never_rereads_unchanged_blob(tmp_path):
    rt = setup_products(tmp_path)
    content = image_bytes((720, 930), (80, 60, 30, 255))
    sha = hashlib.sha256(content).hexdigest()
    rt.media_blob_files.put(content)
    def renderer():
        return build_media_api_services(open_runtime(rt.config)).gallery_query._thumbnail_renderer
    calls = []
    def load():
        calls.append(1)
        return rt.media_blob_files.get(sha)
    first = renderer().read_cached(sha, load)
    assert renderer().read_cached(sha, load) == first
    assert len(calls) == 1
    path = Path(rt.data_paths.media_blobs_root)/sha
    original = path.stat()
    path.write_bytes(b"x"*len(content))
    os.utime(path, ns=(original.st_atime_ns,original.st_mtime_ns))
    with pytest.raises(CommerceOpsError):
        renderer().read_cached(sha, load)


def test_hero_promotion_and_archive_invalidate_only_this_product(tmp_path, monkeypatch):
    from test_sqlite_hero_repository import _ready, draft, binding, sha, T2, _seed_mutation
    rt = setup_products(tmp_path)
    original = draft(product_key="alpha", bindings=(binding("v-1"), binding("v-2", 2)))
    _seed_mutation(rt.database, "hero-source")
    rt.hero_versions.create_draft(original, source_mutation_id="hero-source")
    service = rt.product_catalog_query
    assert service.list_products(_read_context()).items[0].thumbnail_sha256 is None
    seen = trace_decode(monkeypatch)
    ready = _ready(original, active_variants=["v-1", "v-2"])
    rt.hero_versions.save(original, ready)
    assert service.list_products(_read_context()).items[0].thumbnail_sha256 == sha(1)
    assert service.list_products(_read_context()).items[0].thumbnail_sha256 == sha(1)
    assert seen == ["alpha"]
    rt.hero_versions.save(ready, ready.archive(at=T2))
    assert service.list_products(_read_context()).items[0].thumbnail_sha256 is None
    assert seen == ["alpha", "alpha"]


def test_bad_cached_summary_is_rebuilt_and_unavailable_cache_falls_back(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing
    rt = setup_products(tmp_path)
    service = rt.product_catalog_query
    first = service.list_products(_read_context())
    path = Path(rt.config.data_root)/".read-cache-v1"/"catalog.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE summaries SET name='wrong' WHERE product_key='alpha'")
    seen = trace_decode(monkeypatch)
    assert service.list_products(_read_context()) == first
    assert seen == ["alpha"]
    path.write_bytes(b"broken cache"*100)
    assert service.list_products(_read_context()) == first
    assert seen == ["alpha", "alpha", "beta"]


def test_corrupt_thumbnail_and_concurrent_rebuild(tmp_path):
    import sqlite3
    from contextlib import closing
    rt = setup_products(tmp_path)
    content = image_bytes((750, 500), (0, 0, 200, 255))
    sha = hashlib.sha256(content).hexdigest()
    rt.media_blob_files.put(content)
    def renderer():
        return build_media_api_services(rt).gallery_query._thumbnail_renderer
    first = renderer().read_cached(sha, lambda: content)
    path = Path(rt.config.data_root)/".read-cache-v1"/"thumbs.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE images SET body=?", (b"invalid",))
    calls = []
    def load():
        calls.append(1)
        return content
    fresh = renderer()
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: fresh.read_cached(sha, load), range(4)))
    assert results == [first]*4 and len(calls) == 1


def test_thumbnail_checks_auth_and_ownership_each_time_and_reuses_read_connection(tmp_path, monkeypatch):
    from test_sqlite_gallery_repository import asset
    rt = setup_products(tmp_path)
    content = image_bytes((700, 800), (30, 40, 50, 255))
    sha = hashlib.sha256(content).hexdigest()
    rt.media_blob_files.put(content)
    rt.product_gallery.register(asset(product_key="alpha", sha256=sha, image_format="png",
                                      basename="demo.png", width=700, height=800, byte_size=len(content)))
    query = build_media_api_services(rt).gallery_query
    calls = []
    original = rt.database._connect_read_only
    def traced():
        calls.append(1)
        return original()
    monkeypatch.setattr(rt.database, "_connect_read_only", traced)
    with ThreadPoolExecutor(2) as pool:
        images = list(pool.map(lambda _: query.read_thumbnail("alpha", sha, _read_context()), range(8)))
    assert all(image == images[0] for image in images)
    assert 1 <= len(calls) <= 2
    with pytest.raises(CommerceOpsError):
        query.read_thumbnail("beta", sha, _read_context())
    with pytest.raises(CommerceOpsError):
        query.read_thumbnail("alpha", sha, ExecutionContext(actor="alice", source=Source.WEB, capabilities=frozenset()))
    assert query.read_thumbnail("alpha", sha, _read_context()) == images[0]
    revision = Path(rt.data_paths.revisions_root)/"alpha"/"alpha-r1"/"product.json"
    revision.write_bytes(b"x")
    with pytest.raises(CommerceOpsError):
        query.read_thumbnail("alpha", sha, _read_context())


def test_point_reader_reopens_on_database_replace_and_drops_transactions(tmp_path):
    import sqlite3
    from contextlib import closing
    from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
    path = tmp_path / "point.sqlite3"
    other = tmp_path / "other.sqlite3"
    for target, value in ((path, 1), (other, 2)):
        with closing(sqlite3.connect(target)) as db, db:
            db.execute("CREATE TABLE source AS SELECT ? AS n", (value,))
    db = SQLiteDatabase(path, reuse_point_reads=True)
    with db.point_read() as read:
        assert read.execute("SELECT n FROM source").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            read.execute("UPDATE source SET n=0")
        read.execute("BEGIN")
    with db.point_read() as reader:
        assert not reader.in_transaction and reader is not read
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("UPDATE source SET n=3")
    with db.point_read() as same:
        assert same is reader
        assert same.execute("SELECT n FROM source").fetchone()[0] == 3
    other.replace(path)
    with db.point_read() as replaced:
        assert replaced is not reader
        assert replaced.execute("SELECT n FROM source").fetchone()[0] == 2


def test_thumbnail_disk_budget_reclaims_space(tmp_path, monkeypatch):
    from commerce_ops.infrastructure.sqlite import catalog_read_cache as cache
    rt = setup_products(tmp_path)
    disk = cache.ThumbnailCache(rt.data_paths)
    limit = 128 * 1024
    monkeypatch.setattr(cache, "_MAX_DISK_BYTES", limit)
    for i in range(12):
        key = bytes([i])*32
        assert disk.get(key) is None
        disk.put(key, b"x"*32000)
        assert disk.get(key) == b"x"*32000
    assert disk.get(bytes(32)) is None
    assert (Path(rt.config.data_root)/".read-cache-v1"/"thumbs.sqlite3").stat().st_size <= limit


def test_revision_change_while_building_does_not_cache_mixed_results(tmp_path, monkeypatch):
    rt = setup_products(tmp_path)
    service = rt.product_catalog_query
    real = ProductCatalogQueryService._list_uncached
    def changing(self, keys):
        result = real(self, keys)
        if keys:
            _RevisionSeeder(rt).seed(_product("beta", "Nuevo"), revision_id="beta-r2",
                                     revision_number=2, mutation_id="beta-m2", parent_revision_id="beta-r1")
        return result
    monkeypatch.setattr(ProductCatalogQueryService, "_list_uncached", changing)
    assert service.list_products(_read_context()).items[1].name == "Nuevo"
    monkeypatch.setattr(ProductCatalogQueryService, "_list_uncached", real)
    assert service.list_products(_read_context()).items[1].name == "Nuevo"
