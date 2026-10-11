"""Schema migration for zero-quantity fixed-bundle occupancy adjustments."""

FIXED_BUNDLE_ADJUSTMENT_MIGRATION = (
    "PRAGMA defer_foreign_keys = ON",
    "DROP TRIGGER fixed_bundle_occupancy_no_delete",
    "DROP TRIGGER fixed_bundle_occupancy_effect_no_update",
    "DROP TRIGGER fixed_bundle_occupancy_effect_no_delete",
    """CREATE TABLE fixed_bundle_channel_occupancy_v41 (
        channel_account_key TEXT NOT NULL,
        listing_key TEXT NOT NULL,
        member_key TEXT NOT NULL,
        internal_sku TEXT NOT NULL REFERENCES sku_assignments(internal_sku),
        sale_identity TEXT NOT NULL,
        plan_id TEXT NOT NULL,
        snapshot_seq INTEGER NOT NULL CHECK(snapshot_seq >= 1),
        component_quantity INTEGER NOT NULL CHECK(component_quantity >= 1),
        base_units INTEGER NOT NULL CHECK(base_units >= 0),
        state TEXT NOT NULL CHECK(state IN ('reserved','confirmed','unknown','released_no_side_effect')),
        updated_at TEXT NOT NULL,
        PRIMARY KEY(channel_account_key,listing_key,member_key,internal_sku),
        FOREIGN KEY(channel_account_key,listing_key,member_key)
          REFERENCES fixed_bundle_listing_members(channel_account_key,listing_key,member_key),
        FOREIGN KEY(plan_id,snapshot_seq,sale_identity)
          REFERENCES fixed_bundle_plan_members(plan_id,snapshot_seq,sale_identity)
    ) STRICT""",
    "INSERT INTO fixed_bundle_channel_occupancy_v41 SELECT * FROM fixed_bundle_channel_occupancy",
    "DROP TABLE fixed_bundle_channel_occupancy",
    "ALTER TABLE fixed_bundle_channel_occupancy_v41 RENAME TO fixed_bundle_channel_occupancy",
    """CREATE TABLE fixed_bundle_channel_occupancy_effects_v41 (
        effect_id TEXT PRIMARY KEY NOT NULL,
        submission_id TEXT NOT NULL REFERENCES submissions(submission_id),
        channel_account_key TEXT NOT NULL,
        listing_key TEXT NOT NULL,
        member_key TEXT NOT NULL,
        sale_identity TEXT NOT NULL,
        internal_sku TEXT NOT NULL REFERENCES sku_assignments(internal_sku),
        plan_id TEXT NOT NULL,
        snapshot_seq INTEGER NOT NULL,
        component_quantity INTEGER NOT NULL CHECK(component_quantity >= 1),
        base_units INTEGER NOT NULL CHECK(base_units >= 0),
        effect_kind TEXT NOT NULL CHECK(effect_kind IN ('reserve','confirm','mark_unknown','confirm_unknown','release_no_side_effect')),
        resulting_state TEXT NOT NULL CHECK(resulting_state IN ('reserved','confirmed','unknown','released_no_side_effect')),
        fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64 AND fingerprint NOT GLOB '*[^0-9a-f]*'),
        occurred_at TEXT NOT NULL,
        FOREIGN KEY(channel_account_key,listing_key,member_key)
          REFERENCES fixed_bundle_listing_members(channel_account_key,listing_key,member_key),
        FOREIGN KEY(plan_id,snapshot_seq,sale_identity)
          REFERENCES fixed_bundle_plan_members(plan_id,snapshot_seq,sale_identity)
    ) STRICT""",
    "INSERT INTO fixed_bundle_channel_occupancy_effects_v41 SELECT * FROM fixed_bundle_channel_occupancy_effects",
    "DROP TABLE fixed_bundle_channel_occupancy_effects",
    "ALTER TABLE fixed_bundle_channel_occupancy_effects_v41 RENAME TO fixed_bundle_channel_occupancy_effects",
    "CREATE INDEX fixed_bundle_occupancy_by_sku ON fixed_bundle_channel_occupancy(channel_account_key,internal_sku,state)",
    """CREATE TRIGGER fixed_bundle_occupancy_no_delete BEFORE DELETE ON fixed_bundle_channel_occupancy
       BEGIN SELECT RAISE(ABORT, 'fixed bundle occupancy is permanent'); END""",
    """CREATE TRIGGER fixed_bundle_occupancy_effect_no_update BEFORE UPDATE ON fixed_bundle_channel_occupancy_effects
       BEGIN SELECT RAISE(ABORT, 'fixed bundle occupancy effects are append-only'); END""",
    """CREATE TRIGGER fixed_bundle_occupancy_effect_no_delete BEFORE DELETE ON fixed_bundle_channel_occupancy_effects
       BEGIN SELECT RAISE(ABORT, 'fixed bundle occupancy effects are append-only'); END""",
    """CREATE TABLE fixed_bundle_distribution_occupancy_effects (
        effect_id TEXT PRIMARY KEY NOT NULL,
        distribution_id TEXT NOT NULL REFERENCES inventory_distributions(distribution_id),
        channel_account_key TEXT NOT NULL,
        listing_key TEXT NOT NULL,
        member_key TEXT NOT NULL,
        sale_identity TEXT NOT NULL,
        internal_sku TEXT NOT NULL REFERENCES sku_assignments(internal_sku),
        plan_id TEXT NOT NULL,
        snapshot_seq INTEGER NOT NULL,
        component_quantity INTEGER NOT NULL CHECK(component_quantity >= 1),
        before_base_units INTEGER NOT NULL CHECK(before_base_units >= 0),
        after_base_units INTEGER NOT NULL CHECK(after_base_units >= 0),
        outcome TEXT NOT NULL CHECK(outcome IN ('reserved','confirmed','failed','unknown')),
        fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64 AND fingerprint NOT GLOB '*[^0-9a-f]*'),
        occurred_at TEXT NOT NULL,
        UNIQUE(distribution_id,internal_sku,outcome),
        FOREIGN KEY(channel_account_key,listing_key,member_key)
          REFERENCES fixed_bundle_listing_members(channel_account_key,listing_key,member_key),
        FOREIGN KEY(plan_id,snapshot_seq,sale_identity)
          REFERENCES fixed_bundle_plan_members(plan_id,snapshot_seq,sale_identity)
    ) STRICT""",
    """CREATE TRIGGER fixed_bundle_distribution_occupancy_effect_no_update
       BEFORE UPDATE ON fixed_bundle_distribution_occupancy_effects
       BEGIN SELECT RAISE(ABORT, 'fixed bundle distribution effects are append-only'); END""",
    """CREATE TRIGGER fixed_bundle_distribution_occupancy_effect_no_delete
       BEFORE DELETE ON fixed_bundle_distribution_occupancy_effects
       BEGIN SELECT RAISE(ABORT, 'fixed bundle distribution effects are append-only'); END""",
    "PRAGMA defer_foreign_keys = OFF",
)
