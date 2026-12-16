"""可丢弃的目录摘要、缩略图缓存。业务 SQLite 连接仅用于读取当前依赖身份。"""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime
from hashlib import sha256
import os
from pathlib import Path
import re
import sqlite3
import stat
from threading import Lock

from commerce_ops.application.contracts import CommerceOpsError
from commerce_ops.application.product.catalog import CatalogListing, CatalogProductSummary
from commerce_ops.infrastructure.paths import (
    DataPaths, MEDIA_BLOBS_RELATIVE, REVISIONS_RELATIVE, validate_single_component,
)
from .hero_repository import _require_schema as _require_hero_schema
from .repositories import _require_schema
from .product_catalog_repository import (
    _LIST_ACTIVE_REVISIONS_SQL, _LIST_INITIAL_REVISION_CREATED_AT_SQL,
)

_CACHE_ERRORS = (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, IndexError, KeyError, CommerceOpsError)
_MAX_IMAGE_BYTES = 2 * 1024 * 1024
_MAX_DISK_BYTES = 128 * 1024 * 1024


def _digest(value):
    return sha256(repr(value).encode()).digest()


def _stamp(path, *, directory=False):
    s = os.lstat(path)
    if not (stat.S_ISDIR(s.st_mode) if directory else stat.S_ISREG(s.st_mode)):
        raise ValueError("invalid source file")
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_mode)


def _private(path, directory=False):
    s = os.lstat(path)
    if (s.st_uid != os.geteuid() or s.st_mode & 0o077
            or not (stat.S_ISDIR(s.st_mode) if directory else
                    stat.S_ISREG(s.st_mode) and s.st_nlink == 1)):
        raise ValueError("unsafe derived cache")


@contextmanager
def _cache(paths: DataPaths, name):
    # No credential, user input, or product identifier is part of the cache path.
    _stamp(paths.real_data_root, directory=True)
    directory = Path(paths.real_data_root) / ".read-cache-v1"
    directory.mkdir(mode=0o700, exist_ok=True)
    _private(directory, True)
    path = directory / name
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        pass
    _private(path)
    for suffix in ("-wal", "-shm", "-journal"):
        if os.path.lexists(str(path) + suffix):
            raise ValueError("unexpected cache sidecar")
    with closing(sqlite3.connect(path, timeout=0.15)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA journal_mode=MEMORY")
        with conn:
            yield conn


def _fingerprints(database, paths):
    # A single SQLite snapshot. Include bindings and provenance, even for
    # changes that do not advance the product revision or hero timestamp.
    with closing(database.connect()) as conn:
        conn.execute("BEGIN")
        _require_schema(conn, table="product_revisions")
        _require_hero_schema(conn)
        latest = list(conn.execute(_LIST_ACTIVE_REVISIONS_SQL))
        first = {row["product_key"]: tuple(row) for row in conn.execute(_LIST_INITIAL_REVISION_CREATED_AT_SQL)}
        heroes = {}
        for sql in (
            """SELECT h.product_key, h.*, m.operation, m.action, m.status, m.product_key, m.object_id
               FROM hero_versions h LEFT JOIN media_mutations m ON m.mutation_id=h.source_hero_mutation_id
               ORDER BY h.hero_version_id""",
            """SELECT h.product_key,b.* FROM hero_version_bindings b
               JOIN hero_versions h USING(hero_version_id) ORDER BY b.hero_version_id,b.variant_id,b.sort_order""",
            """SELECT h.product_key,b.* FROM hero_color_media_bindings b
               JOIN hero_versions h USING(hero_version_id) ORDER BY b.hero_version_id,b.media_group_id""",
        ):
            for row in conn.execute(sql):
                heroes.setdefault(row[0], []).append(tuple(row))
    root = paths.require_ready(REVISIONS_RELATIVE)
    result = {}
    for row in latest:
        key = validate_single_component(row["product_key"], field="product_key")
        rid = validate_single_component(row["revision_id"], field="revision_id")
        folder = os.path.join(root, key)
        _stamp(folder, directory=True)
        revision = os.path.join(folder, rid)
        stamps = (_stamp(revision, directory=True),
                  _stamp(os.path.join(revision, "product.json")),
                  _stamp(os.path.join(revision, "media-manifest.json")))
        result[key] = _digest((tuple(row), first.get(key), heroes.get(key), stamps))
    return result


def _values(item):
    return (item.product_key, item.name, item.product_type_key, item.status,
            item.revision_id, item.revision_number, item.style_count, item.variant_count,
            item.active_variant_count, item.thumbnail_sha256, item.thumbnail_hero_version_name,
            item.intake_created_at.isoformat() if item.intake_created_at else None)


class CatalogReadCache:
    """Only a verified summary is reusable. No mutation, revision or audit state."""

    def __init__(self, database, paths):
        self.database = database
        self.paths = paths
        self.lock = Lock()

    def _read(self, identities):
        result = {}
        with _cache(self.paths, "catalog.sqlite3") as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS summaries (
                product_key TEXT PRIMARY KEY, name TEXT, product_type_key TEXT, status TEXT,
                revision_id TEXT, revision_number INTEGER, style_count INTEGER, variant_count INTEGER,
                active_variant_count INTEGER, thumbnail_sha256 TEXT, hero_name TEXT, intake TEXT,
                fingerprint BLOB, checksum BLOB)""")
            for row in conn.execute("SELECT * FROM summaries"):
                if row[0] in identities and identities[row[0]] == row[-2] and _digest(row[:-1]) == row[-1]:
                    result[row[0]] = CatalogProductSummary(*row[:-3],
                        intake_created_at=datetime.fromisoformat(row[-3]) if row[-3] else None)
        return result

    def read(self, build):
        with self.lock:
            try:
                stamps = _fingerprints(self.database, self.paths)
                rows = self._read(stamps)
            except _CACHE_ERRORS:
                return build(None)
            missing = stamps.keys() - rows.keys()
            if missing:
                fresh = build(missing)
                try:
                    current = _fingerprints(self.database, self.paths)
                except _CACHE_ERRORS:
                    current = None
                if stamps != current or {item.product_key for item in fresh.items} != missing:
                    return build(None)
                records = []
                for item in fresh.items:
                    rows[item.product_key] = item
                    record = (*_values(item), stamps[item.product_key])
                    records.append((*record, _digest(record)))
                try:
                    with _cache(self.paths, "catalog.sqlite3") as conn:
                        conn.executemany("INSERT OR REPLACE INTO summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", records)
                except _CACHE_ERRORS:
                    pass  # The verified source result is sufficient for this response.
            return CatalogListing(items=tuple(rows[key] for key in stamps))


class ThumbnailCache:
    def __init__(self, paths):
        self.paths = paths

    def read_or_render(self, digest, preset, render):
        try:
            key = self.identity(digest, preset)
            hit = self.get(key)
            if hit is not None and self.identity(digest, preset) == key:
                return hit
        except _CACHE_ERRORS:
            key = None
        image = render()
        try:
            if key is not None and key == self.identity(digest, preset):
                self.put(key, image)
        except _CACHE_ERRORS:
            pass
        return image

    def identity(self, digest, preset):
        if not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("invalid content digest")
        root = self.paths.require_ready(MEDIA_BLOBS_RELATIVE)
        return _digest((preset, digest, _stamp(os.path.join(root, digest))))

    def get(self, key):
        with _cache(self.paths, "thumbs.sqlite3") as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS images (
                id INTEGER PRIMARY KEY, source BLOB UNIQUE, body BLOB, checksum BLOB)""")
            row = conn.execute("SELECT body,checksum FROM images WHERE source=? AND length(body) BETWEEN 1 AND ?",
                               (key, _MAX_IMAGE_BYTES)).fetchone()
            if row and isinstance(row[0], bytes) and sha256(key + row[0]).digest() == row[1]:
                return row[0]
        return None

    def put(self, key, image):
        if len(image) > _MAX_IMAGE_BYTES:
            return
        with _cache(self.paths, "thumbs.sqlite3") as conn:
            size = conn.execute("PRAGMA page_size").fetchone()[0]
            pages = _MAX_DISK_BYTES // size
            conn.execute(f"PRAGMA max_page_count={pages}")
            conn.execute("BEGIN IMMEDIATE")
            used = conn.execute("PRAGMA page_count").fetchone()[0] - conn.execute("PRAGMA freelist_count").fetchone()[0]
            if used * size + len(image) + 4 * size >= _MAX_DISK_BYTES:
                conn.execute("DELETE FROM images WHERE id IN (SELECT id FROM images ORDER BY id LIMIT 256)")
            conn.execute("INSERT OR REPLACE INTO images(source,body,checksum) VALUES(?,?,?)",
                         (key, image, sha256(key + image).digest()))
