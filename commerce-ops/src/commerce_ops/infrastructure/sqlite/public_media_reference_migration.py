"""Append-only source evidence, separate from channel upload attempt history."""
PUBLIC_MEDIA_REFERENCE_MIGRATION = (
    """CREATE TABLE channel_public_media_references (
        reference_id TEXT PRIMARY KEY NOT NULL,
        plan_id TEXT NOT NULL REFERENCES listing_plans(plan_id),
        actor TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        preview_fingerprint TEXT NOT NULL CHECK(length(preview_fingerprint)=64),
        binding_hash TEXT NOT NULL CHECK(length(binding_hash)=64),
        evidence_json TEXT NOT NULL CHECK(json_valid(evidence_json)),
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        UNIQUE(actor,idempotency_key,plan_id)
    ) STRICT""",
    "CREATE INDEX public_media_plan_binding ON channel_public_media_references(plan_id,binding_hash,created_at)",
    """CREATE TRIGGER public_media_reference_no_update BEFORE UPDATE ON channel_public_media_references
    BEGIN SELECT RAISE(ABORT,'public media references are immutable'); END""",
    """CREATE TRIGGER public_media_reference_no_delete BEFORE DELETE ON channel_public_media_references
    BEGIN SELECT RAISE(ABORT,'public media references are immutable'); END""",
)
