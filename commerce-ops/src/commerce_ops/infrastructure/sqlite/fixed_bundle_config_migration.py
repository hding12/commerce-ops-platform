"""Schema migration for fixed bundle product configurations."""

FIXED_BUNDLE_CONFIG_MIGRATION = (
    """CREATE TABLE fixed_bundle_identities (
        bundle_id TEXT PRIMARY KEY NOT NULL CHECK(bundle_id <> ''),
        product_key TEXT NOT NULL REFERENCES sku_product_allocations(product_key),
        kind TEXT NOT NULL CHECK(kind='fixed_bundle'),
        current_version INTEGER NOT NULL CHECK(typeof(current_version)='integer' AND current_version >= 0),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    ) STRICT""",
    """CREATE TABLE fixed_bundle_versions (
        bundle_id TEXT NOT NULL REFERENCES fixed_bundle_identities(bundle_id),
        product_key TEXT NOT NULL REFERENCES sku_product_allocations(product_key),
        version INTEGER NOT NULL CHECK(typeof(version)='integer' AND version >= 1),
        name TEXT NOT NULL CHECK(name <> ''),
        components_json TEXT NOT NULL CHECK(json_valid(components_json) AND json_type(components_json)='array'),
        units_per_sale INTEGER NOT NULL CHECK(typeof(units_per_sale)='integer' AND units_per_sale BETWEEN 2 AND 2147483647),
        internal_skus_json TEXT NOT NULL CHECK(json_valid(internal_skus_json) AND json_type(internal_skus_json)='array'),
        hero_sha256 TEXT REFERENCES media_asset_facts(sha256),
        detail_sha256s_json TEXT NOT NULL CHECK(json_valid(detail_sha256s_json) AND json_type(detail_sha256s_json)='array'),
        active INTEGER NOT NULL CHECK(typeof(active)='integer' AND active IN (0,1)),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        created_by TEXT NOT NULL CHECK(created_by <> ''),
        source_revision_id TEXT NOT NULL,
        unit_basis_revision_id TEXT NOT NULL,
        basis_evidence_json TEXT NOT NULL CHECK(json_valid(basis_evidence_json) AND json_type(basis_evidence_json)='object'),
        PRIMARY KEY(bundle_id, version),
        FOREIGN KEY(product_key,source_revision_id) REFERENCES product_revisions(product_key,revision_id),
        FOREIGN KEY(product_key,unit_basis_revision_id) REFERENCES product_revisions(product_key,revision_id),
        CHECK(json_array_length(internal_skus_json) > 0)
    ) STRICT""",
    """CREATE TRIGGER fixed_bundle_versions_immutable_update
    BEFORE UPDATE ON fixed_bundle_versions BEGIN SELECT RAISE(ABORT, 'fixed bundle versions are immutable'); END""",
    """CREATE TRIGGER fixed_bundle_versions_immutable_delete
    BEFORE DELETE ON fixed_bundle_versions BEGIN SELECT RAISE(ABORT, 'fixed bundle versions are immutable'); END""",
    """CREATE TRIGGER fixed_bundle_version_identity_product_guard
    BEFORE INSERT ON fixed_bundle_versions
      WHEN NOT EXISTS(SELECT 1 FROM fixed_bundle_identities i WHERE i.bundle_id=NEW.bundle_id
        AND i.product_key=NEW.product_key AND i.kind='fixed_bundle')
    BEGIN SELECT RAISE(ABORT, 'fixed bundle identity does not match version'); END""",
    """CREATE TRIGGER fixed_bundle_identity_immutable
    BEFORE UPDATE ON fixed_bundle_identities
    WHEN NEW.bundle_id IS NOT OLD.bundle_id OR NEW.product_key IS NOT OLD.product_key
      OR NEW.kind IS NOT OLD.kind OR NEW.created_at IS NOT OLD.created_at
    BEGIN SELECT RAISE(ABORT, 'fixed bundle identity is immutable'); END""",
    """CREATE TRIGGER fixed_bundle_identity_no_delete
    BEFORE DELETE ON fixed_bundle_identities BEGIN SELECT RAISE(ABORT, 'fixed bundle identity cannot be deleted'); END""",
    """CREATE TRIGGER fixed_bundle_current_version_exists
    BEFORE UPDATE OF current_version ON fixed_bundle_identities
    WHEN NEW.current_version > 0 AND NOT EXISTS(
      SELECT 1 FROM fixed_bundle_versions v WHERE v.bundle_id=NEW.bundle_id AND v.version=NEW.current_version)
    BEGIN SELECT RAISE(ABORT, 'fixed bundle current version must exist'); END""",
    """CREATE INDEX fixed_bundle_versions_revision ON fixed_bundle_versions(source_revision_id)""",
)

__all__ = ["FIXED_BUNDLE_CONFIG_MIGRATION"]
