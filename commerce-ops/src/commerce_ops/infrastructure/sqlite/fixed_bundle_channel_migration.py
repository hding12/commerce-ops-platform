"""Schema migration for immutable fixed-bundle channel snapshots."""

FIXED_BUNDLE_CHANNEL_MIGRATION = (
    """CREATE TABLE fixed_bundle_plan_members (
        plan_id TEXT NOT NULL,
        snapshot_seq INTEGER NOT NULL CHECK(typeof(snapshot_seq)='integer' AND snapshot_seq >= 1),
        member_ordinal INTEGER NOT NULL CHECK(typeof(member_ordinal)='integer' AND member_ordinal >= 1),
        sale_identity TEXT NOT NULL CHECK(sale_identity <> ''),
        product_key TEXT NOT NULL REFERENCES sku_product_allocations(product_key),
        internal_sku TEXT CHECK(internal_sku IS NULL),
        variant_key TEXT CHECK(variant_key IS NULL),
        price_clp INTEGER NOT NULL CHECK(typeof(price_clp)='integer' AND price_clp >= 1),
        publish_quantity INTEGER NOT NULL CHECK(typeof(publish_quantity)='integer' AND publish_quantity >= 1),
        units_per_sale INTEGER NOT NULL CHECK(typeof(units_per_sale)='integer' AND units_per_sale >= 2),
        seller_sku TEXT CHECK(seller_sku IS NULL OR seller_sku <> ''),
        packaging_id TEXT NOT NULL,
        packaging_version INTEGER NOT NULL CHECK(typeof(packaging_version)='integer' AND packaging_version >= 1),
        packaging_name TEXT NOT NULL CHECK(packaging_name <> ''),
        components_json TEXT NOT NULL CHECK(json_valid(components_json) AND json_type(components_json)='array'),
        hero_sha256 TEXT REFERENCES media_asset_facts(sha256),
        detail_sha256s_json TEXT NOT NULL CHECK(json_valid(detail_sha256s_json) AND json_type(detail_sha256s_json)='array'),
        PRIMARY KEY(plan_id, snapshot_seq, sale_identity),
        UNIQUE(plan_id, snapshot_seq, member_ordinal),
        FOREIGN KEY(plan_id, snapshot_seq) REFERENCES listing_plan_snapshots(plan_id, snapshot_seq),
        FOREIGN KEY(packaging_id, packaging_version) REFERENCES fixed_bundle_versions(bundle_id, version)
    ) STRICT""",
    """CREATE TRIGGER fixed_bundle_plan_member_insert_guard
    BEFORE INSERT ON fixed_bundle_plan_members
    WHEN EXISTS(SELECT 1 FROM listing_plan_members m WHERE m.plan_id=NEW.plan_id AND m.snapshot_seq=NEW.snapshot_seq)
      OR NOT EXISTS(
        SELECT 1 FROM listing_plans p
        JOIN fixed_bundle_versions v ON v.bundle_id=NEW.packaging_id AND v.version=NEW.packaging_version
        WHERE p.plan_id=NEW.plan_id AND p.product_key=NEW.product_key AND v.product_key=p.product_key
      )
    BEGIN SELECT RAISE(ABORT, 'fixed bundle plan member binding is invalid'); END""",
    """CREATE TRIGGER fixed_bundle_plan_member_no_update
    BEFORE UPDATE ON fixed_bundle_plan_members
    BEGIN SELECT RAISE(ABORT, 'fixed bundle plan members are immutable'); END""",
    """CREATE TRIGGER fixed_bundle_plan_member_no_delete
    BEFORE DELETE ON fixed_bundle_plan_members
    WHEN EXISTS(SELECT 1 FROM listing_plan_snapshots s
      WHERE s.plan_id=OLD.plan_id AND s.snapshot_seq=OLD.snapshot_seq AND s.status <> 'draft')
    BEGIN SELECT RAISE(ABORT, 'confirmed fixed bundle plan members are immutable'); END""",
    """CREATE TRIGGER listing_plan_member_no_bundle_mix
    BEFORE INSERT ON listing_plan_members
    WHEN EXISTS(SELECT 1 FROM fixed_bundle_plan_members m WHERE m.plan_id=NEW.plan_id AND m.snapshot_seq=NEW.snapshot_seq)
    BEGIN SELECT RAISE(ABORT, 'plan snapshot cannot mix fixed bundle and scalar members'); END""",
    """CREATE TABLE fixed_bundle_listing_members (
        channel_account_key TEXT NOT NULL,
        listing_key TEXT NOT NULL,
        member_key TEXT NOT NULL CHECK(member_key <> ''),
        product_key TEXT NOT NULL REFERENCES sku_product_allocations(product_key),
        internal_sku TEXT CHECK(internal_sku IS NULL),
        variant_key TEXT CHECK(variant_key IS NULL),
        sale_identity TEXT NOT NULL CHECK(sale_identity <> ''),
        seller_sku TEXT CHECK(seller_sku IS NULL OR seller_sku <> ''),
        external_variant_id TEXT CHECK(external_variant_id IS NULL OR external_variant_id <> ''),
        packaging_id TEXT NOT NULL,
        packaging_version INTEGER NOT NULL CHECK(typeof(packaging_version)='integer' AND packaging_version >= 1),
        packaging_name TEXT NOT NULL CHECK(packaging_name <> ''),
        components_json TEXT NOT NULL CHECK(json_valid(components_json) AND json_type(components_json)='array'),
        source_plan_id TEXT NOT NULL,
        source_snapshot_seq INTEGER NOT NULL CHECK(typeof(source_snapshot_seq)='integer' AND source_snapshot_seq >= 1),
        mapping_fingerprint TEXT NOT NULL CHECK(length(mapping_fingerprint)=64 AND mapping_fingerprint NOT GLOB '*[^0-9a-f]*'),
        PRIMARY KEY(channel_account_key, listing_key, member_key),
        UNIQUE(channel_account_key, listing_key, sale_identity),
        UNIQUE(channel_account_key, listing_key, external_variant_id),
        FOREIGN KEY(channel_account_key, listing_key) REFERENCES channel_listings(channel_account_key, listing_key),
        FOREIGN KEY(source_plan_id, source_snapshot_seq) REFERENCES listing_plan_snapshots(plan_id, snapshot_seq),
        FOREIGN KEY(packaging_id, packaging_version) REFERENCES fixed_bundle_versions(bundle_id, version)
    ) STRICT""",
    """CREATE INDEX fixed_bundle_listing_by_external_identity
    ON fixed_bundle_listing_members(channel_account_key, listing_key, external_variant_id)""",
    """CREATE TRIGGER fixed_bundle_listing_member_insert_guard
    BEFORE INSERT ON fixed_bundle_listing_members
    WHEN EXISTS(SELECT 1 FROM channel_listing_members m
        WHERE m.channel_account_key=NEW.channel_account_key AND m.listing_key=NEW.listing_key)
      OR NOT EXISTS(
        SELECT 1 FROM channel_listings l
        JOIN listing_plan_snapshots s ON s.plan_id=NEW.source_plan_id AND s.snapshot_seq=NEW.source_snapshot_seq
        JOIN fixed_bundle_plan_members p ON p.plan_id=NEW.source_plan_id AND p.snapshot_seq=NEW.source_snapshot_seq
          AND p.sale_identity=NEW.sale_identity
        WHERE l.channel_account_key=NEW.channel_account_key AND l.listing_key=NEW.listing_key
          AND l.product_key=NEW.product_key AND l.created_from_plan_id=NEW.source_plan_id
          AND s.status='confirmed' AND p.product_key=NEW.product_key
          AND p.packaging_id=NEW.packaging_id AND p.packaging_version=NEW.packaging_version
          AND p.packaging_name=NEW.packaging_name AND p.components_json=NEW.components_json
          AND p.hero_sha256 IS (SELECT hero_sha256 FROM fixed_bundle_plan_members WHERE plan_id=NEW.source_plan_id AND snapshot_seq=NEW.source_snapshot_seq AND sale_identity=NEW.sale_identity)
          AND p.detail_sha256s_json IS (SELECT detail_sha256s_json FROM fixed_bundle_plan_members WHERE plan_id=NEW.source_plan_id AND snapshot_seq=NEW.source_snapshot_seq AND sale_identity=NEW.sale_identity)
          AND p.seller_sku IS NEW.seller_sku
      )
    BEGIN SELECT RAISE(ABORT, 'fixed bundle listing source is not a confirmed snapshot'); END""",
    """CREATE TRIGGER fixed_bundle_listing_member_identity_immutable
    BEFORE UPDATE ON fixed_bundle_listing_members
    WHEN NEW.channel_account_key IS NOT OLD.channel_account_key OR NEW.listing_key IS NOT OLD.listing_key
      OR NEW.member_key IS NOT OLD.member_key OR NEW.product_key IS NOT OLD.product_key
      OR NEW.internal_sku IS NOT OLD.internal_sku OR NEW.variant_key IS NOT OLD.variant_key
      OR NEW.sale_identity IS NOT OLD.sale_identity OR NEW.seller_sku IS NOT OLD.seller_sku
      OR NEW.packaging_id IS NOT OLD.packaging_id OR NEW.packaging_version IS NOT OLD.packaging_version
      OR NEW.packaging_name IS NOT OLD.packaging_name OR NEW.components_json IS NOT OLD.components_json
      OR NEW.source_plan_id IS NOT OLD.source_plan_id OR NEW.source_snapshot_seq IS NOT OLD.source_snapshot_seq
      OR NEW.mapping_fingerprint IS NOT OLD.mapping_fingerprint
    BEGIN SELECT RAISE(ABORT, 'fixed bundle listing identity is immutable'); END""",
    """CREATE TRIGGER fixed_bundle_listing_member_external_id_once
    BEFORE UPDATE OF external_variant_id ON fixed_bundle_listing_members
    WHEN OLD.external_variant_id IS NOT NULL AND NEW.external_variant_id IS NOT OLD.external_variant_id
    BEGIN SELECT RAISE(ABORT, 'fixed bundle external variant id is not rewritable'); END""",
    """CREATE TRIGGER fixed_bundle_listing_member_no_delete
    BEFORE DELETE ON fixed_bundle_listing_members
    BEGIN SELECT RAISE(ABORT, 'fixed bundle listing members are retained'); END""",
    """CREATE TRIGGER channel_listing_member_no_bundle_mix
    BEFORE INSERT ON channel_listing_members
    WHEN EXISTS(SELECT 1 FROM fixed_bundle_listing_members m
      WHERE m.channel_account_key=NEW.channel_account_key AND m.listing_key=NEW.listing_key)
    BEGIN SELECT RAISE(ABORT, 'listing cannot mix fixed bundle and scalar members'); END""",
)

__all__ = ["FIXED_BUNDLE_CHANNEL_MIGRATION"]
