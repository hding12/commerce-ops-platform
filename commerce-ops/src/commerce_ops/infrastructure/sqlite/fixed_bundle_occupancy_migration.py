"""Schema migration for atomic send-time occupancy reservations."""

FIXED_BUNDLE_OCCUPANCY_MIGRATION = (
    "DROP TRIGGER reallocation_plans_guarded_delete",
    "DROP TRIGGER reallocation_plan_steps_guarded_delete",
    "DROP TRIGGER reallocation_plan_history_guarded_delete",
    "DROP TRIGGER occupancy_change_history_no_update",
    "DROP TRIGGER occupancy_change_history_no_delete",
    """CREATE TABLE occupancy_change_history_v39 (
        change_id TEXT NOT NULL CHECK(change_id <> '' AND change_id NOT GLOB '*[' || char(1) || '-' || char(32) || char(127) || ']*'),
        status TEXT NOT NULL CHECK(status IN ('draft','confirmed','queued','cancelled','reserved','succeeded','unknown','failed','needs_review','released_no_side_effect')),
        operation_id TEXT NOT NULL CHECK(operation_id <> '' AND operation_id NOT GLOB '*[' || char(1) || '-' || char(32) || char(127) || ']*'),
        internal_sku TEXT NOT NULL REFERENCES sku_assignments(internal_sku) CHECK(internal_sku <> '' AND internal_sku NOT GLOB '*[' || char(1) || '-' || char(32) || char(127) || ']*'),
        channel_account_key TEXT NOT NULL CHECK(channel_account_key <> '' AND channel_account_key NOT GLOB '*[' || char(1) || '-' || char(32) || char(127) || ']*'),
        quantity_delta INTEGER NOT NULL CHECK(quantity_delta <> 0),
        confirmed_after INTEGER NOT NULL CHECK(confirmed_after >= 0),
        unknown_after INTEGER NOT NULL CHECK(unknown_after >= 0),
        request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint)=64 AND request_fingerprint NOT GLOB '*[^0-9a-f]*'),
        PRIMARY KEY(change_id,status)
    ) STRICT""",
    "INSERT INTO occupancy_change_history_v39 SELECT * FROM occupancy_change_history",
    "DROP TABLE occupancy_change_history",
    "ALTER TABLE occupancy_change_history_v39 RENAME TO occupancy_change_history",
    """CREATE TRIGGER occupancy_change_history_no_update BEFORE UPDATE ON occupancy_change_history
       BEGIN SELECT RAISE(ABORT, 'occupancy change history is append-only'); END""",
    """CREATE TRIGGER occupancy_change_history_no_delete BEFORE DELETE ON occupancy_change_history
       BEGIN SELECT RAISE(ABORT, 'occupancy change history is append-only'); END""",
    """CREATE TRIGGER reallocation_plans_guarded_delete BEFORE DELETE ON reallocation_plans
       FOR EACH ROW WHEN OLD.status NOT IN ('draft','approved') OR EXISTS (
       SELECT 1 FROM occupancy_change_history AS c WHERE c.operation_id=OLD.operation_id)
       BEGIN SELECT RAISE(ABORT, 'reallocation plans are removable only while unstarted'); END""",
    """CREATE TRIGGER reallocation_plan_steps_guarded_delete BEFORE DELETE ON reallocation_plan_steps
       FOR EACH ROW WHEN NOT EXISTS (SELECT 1 FROM reallocation_plans AS p
       WHERE p.plan_id=OLD.plan_id AND p.status IN ('draft','approved') AND NOT EXISTS (
       SELECT 1 FROM occupancy_change_history AS c WHERE c.operation_id=p.operation_id))
       BEGIN SELECT RAISE(ABORT, 'reallocation plan steps are removable only with their unstarted plan'); END""",
    """CREATE TRIGGER reallocation_plan_history_guarded_delete BEFORE DELETE ON reallocation_plan_history
       FOR EACH ROW WHEN NOT EXISTS (SELECT 1 FROM reallocation_plans AS p
       WHERE p.plan_id=OLD.plan_id AND p.status IN ('draft','approved') AND NOT EXISTS (
       SELECT 1 FROM occupancy_change_history AS c WHERE c.operation_id=p.operation_id))
       BEGIN SELECT RAISE(ABORT, 'reallocation plan history is removable only with its unstarted plan'); END""",
    """CREATE TABLE fixed_bundle_channel_occupancy (
        channel_account_key TEXT NOT NULL,
        listing_key TEXT NOT NULL,
        member_key TEXT NOT NULL,
        internal_sku TEXT NOT NULL REFERENCES sku_assignments(internal_sku),
        sale_identity TEXT NOT NULL,
        plan_id TEXT NOT NULL,
        snapshot_seq INTEGER NOT NULL CHECK(snapshot_seq >= 1),
        component_quantity INTEGER NOT NULL CHECK(component_quantity >= 1),
        base_units INTEGER NOT NULL CHECK(base_units >= 1),
        state TEXT NOT NULL CHECK(state IN ('reserved','confirmed','unknown','released_no_side_effect')),
        updated_at TEXT NOT NULL,
        PRIMARY KEY(channel_account_key,listing_key,member_key,internal_sku),
        FOREIGN KEY(channel_account_key,listing_key,member_key)
          REFERENCES fixed_bundle_listing_members(channel_account_key,listing_key,member_key),
        FOREIGN KEY(plan_id,snapshot_seq,sale_identity)
          REFERENCES fixed_bundle_plan_members(plan_id,snapshot_seq,sale_identity)
    ) STRICT""",
    """CREATE TABLE fixed_bundle_channel_occupancy_effects (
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
        base_units INTEGER NOT NULL CHECK(base_units >= 1),
        effect_kind TEXT NOT NULL CHECK(effect_kind IN ('reserve','confirm','mark_unknown','confirm_unknown','release_no_side_effect')),
        resulting_state TEXT NOT NULL CHECK(resulting_state IN ('reserved','confirmed','unknown','released_no_side_effect')),
        fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64 AND fingerprint NOT GLOB '*[^0-9a-f]*'),
        occurred_at TEXT NOT NULL,
        FOREIGN KEY(channel_account_key,listing_key,member_key)
          REFERENCES fixed_bundle_listing_members(channel_account_key,listing_key,member_key),
        FOREIGN KEY(plan_id,snapshot_seq,sale_identity)
          REFERENCES fixed_bundle_plan_members(plan_id,snapshot_seq,sale_identity)
    ) STRICT""",
    "CREATE INDEX fixed_bundle_occupancy_by_sku ON fixed_bundle_channel_occupancy(channel_account_key,internal_sku,state)",
    """CREATE TRIGGER fixed_bundle_occupancy_no_delete BEFORE DELETE ON fixed_bundle_channel_occupancy
       BEGIN SELECT RAISE(ABORT, 'fixed bundle occupancy is permanent'); END""",
    """CREATE TRIGGER fixed_bundle_occupancy_effect_no_update BEFORE UPDATE ON fixed_bundle_channel_occupancy_effects
       BEGIN SELECT RAISE(ABORT, 'fixed bundle occupancy effects are append-only'); END""",
    """CREATE TRIGGER fixed_bundle_occupancy_effect_no_delete BEFORE DELETE ON fixed_bundle_channel_occupancy_effects
       BEGIN SELECT RAISE(ABORT, 'fixed bundle occupancy effects are append-only'); END""",
)
