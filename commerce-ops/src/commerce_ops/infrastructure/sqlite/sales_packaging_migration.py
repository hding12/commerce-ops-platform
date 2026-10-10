"""Schema migration for channel-neutral sales packaging configuration."""

SALES_PACKAGING_MIGRATION = (
    """CREATE TABLE sales_packaging_identities (
        packaging_id TEXT PRIMARY KEY NOT NULL CHECK(packaging_id <> ''),
        product_key TEXT NOT NULL REFERENCES sku_product_allocations(product_key),
        units_per_sale INTEGER NOT NULL CHECK(typeof(units_per_sale)='integer' AND units_per_sale BETWEEN 2 AND 2147483647),
        current_version INTEGER NOT NULL CHECK(typeof(current_version)='integer' AND current_version >= 0),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(product_key, units_per_sale)
    ) STRICT""",
    """CREATE TABLE sales_packaging_versions (
        packaging_id TEXT NOT NULL REFERENCES sales_packaging_identities(packaging_id),
        product_key TEXT NOT NULL REFERENCES sku_product_allocations(product_key),
        version INTEGER NOT NULL CHECK(typeof(version)='integer' AND version >= 1),
        internal_skus_json TEXT NOT NULL CHECK(json_valid(internal_skus_json) AND json_type(internal_skus_json)='array'),
        hero_version_id TEXT REFERENCES hero_versions(hero_version_id),
        active INTEGER NOT NULL CHECK(typeof(active)='integer' AND active IN (0,1)),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        created_by TEXT NOT NULL CHECK(created_by <> ''),
        source_revision_id TEXT NOT NULL,
        unit_basis_revision_id TEXT NOT NULL,
        basis_evidence_json TEXT NOT NULL CHECK(json_valid(basis_evidence_json) AND json_type(basis_evidence_json)='object'),
        PRIMARY KEY(packaging_id, version),
        FOREIGN KEY(product_key,source_revision_id) REFERENCES product_revisions(product_key,revision_id),
        FOREIGN KEY(product_key,unit_basis_revision_id) REFERENCES product_revisions(product_key,revision_id)
    ) STRICT""",
    """CREATE TRIGGER sales_packaging_versions_immutable_update
    BEFORE UPDATE ON sales_packaging_versions BEGIN SELECT RAISE(ABORT, 'sales packaging versions are immutable'); END""",
    """CREATE TRIGGER sales_packaging_versions_immutable_delete
    BEFORE DELETE ON sales_packaging_versions BEGIN SELECT RAISE(ABORT, 'sales packaging versions are immutable'); END""",
    """CREATE TRIGGER sales_packaging_hero_product_guard
    BEFORE INSERT ON sales_packaging_versions WHEN NEW.hero_version_id IS NOT NULL
      AND NOT EXISTS(SELECT 1 FROM hero_versions h WHERE h.hero_version_id=NEW.hero_version_id AND h.product_key=NEW.product_key)
    BEGIN SELECT RAISE(ABORT, 'hero version belongs to another product'); END""",
    """CREATE TRIGGER sales_packaging_identity_product_guard
    BEFORE INSERT ON sales_packaging_versions
      WHEN NOT EXISTS(SELECT 1 FROM sales_packaging_identities i WHERE i.packaging_id=NEW.packaging_id AND i.product_key=NEW.product_key)
    BEGIN SELECT RAISE(ABORT, 'sales packaging identity belongs to another product'); END""",
    """CREATE TRIGGER sales_packaging_identity_immutable
    BEFORE UPDATE ON sales_packaging_identities
    WHEN NEW.packaging_id IS NOT OLD.packaging_id OR NEW.product_key IS NOT OLD.product_key
      OR NEW.units_per_sale IS NOT OLD.units_per_sale OR NEW.created_at IS NOT OLD.created_at
    BEGIN SELECT RAISE(ABORT, 'sales packaging identity is immutable'); END""",
    """CREATE TRIGGER sales_packaging_identity_no_delete
    BEFORE DELETE ON sales_packaging_identities BEGIN SELECT RAISE(ABORT, 'sales packaging identity cannot be deleted'); END""",
    """CREATE TRIGGER sales_packaging_current_version_exists
    BEFORE UPDATE OF current_version ON sales_packaging_identities
    WHEN NEW.current_version > 0 AND NOT EXISTS(
      SELECT 1 FROM sales_packaging_versions v WHERE v.packaging_id=NEW.packaging_id AND v.version=NEW.current_version)
    BEGIN SELECT RAISE(ABORT, 'sales packaging current version must exist'); END""",
    """CREATE TABLE sales_packaging_idempotency (
        operation TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint)=64),
        response_json TEXT NOT NULL CHECK(json_valid(response_json) AND json_type(response_json)='object'),
        created_at TEXT NOT NULL,
        PRIMARY KEY(operation,idempotency_key)
    ) STRICT""",
    """CREATE TRIGGER sales_packaging_idempotency_immutable_update
    BEFORE UPDATE ON sales_packaging_idempotency BEGIN SELECT RAISE(ABORT, 'sales packaging idempotency is immutable'); END""",
    """CREATE TRIGGER sales_packaging_idempotency_immutable_delete
    BEFORE DELETE ON sales_packaging_idempotency BEGIN SELECT RAISE(ABORT, 'sales packaging idempotency is immutable'); END""",
    """CREATE INDEX sales_packaging_versions_revision ON sales_packaging_versions(source_revision_id)""",
)

__all__ = ["SALES_PACKAGING_MIGRATION"]
