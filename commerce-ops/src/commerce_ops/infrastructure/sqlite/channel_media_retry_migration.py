"""Append-only audit tables for explicit channel-media retries (schema 47)."""

CHANNEL_MEDIA_RETRY_MIGRATION = (
    """
    CREATE TABLE channel_media_retry_intents (
        retry_intent_id TEXT PRIMARY KEY NOT NULL,
        actor TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint) = 64),
        plan_id TEXT NOT NULL REFERENCES listing_plans(plan_id),
        source_revision_id TEXT NOT NULL,
        plan_updated_at TEXT NOT NULL,
        plan_fingerprint TEXT NOT NULL CHECK(length(plan_fingerprint) = 64),
        expected_retry_token TEXT NOT NULL CHECK(length(expected_retry_token) = 64),
        previous_upload_ids_json TEXT NOT NULL CHECK(json_valid(previous_upload_ids_json)),
        new_upload_ids_json TEXT NOT NULL CHECK(json_valid(new_upload_ids_json)),
        created_at TEXT NOT NULL,
        UNIQUE(actor, idempotency_key, plan_id)
    ) STRICT
    """,
    """
    CREATE TABLE channel_media_upload_attempts (
        upload_id TEXT PRIMARY KEY NOT NULL,
        retry_intent_id TEXT NOT NULL REFERENCES channel_media_retry_intents(retry_intent_id),
        previous_upload_id TEXT NOT NULL UNIQUE,
        channel_account_key TEXT NOT NULL,
        media_id TEXT NOT NULL,
        sha256 TEXT NOT NULL CHECK(length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
        attempt_no INTEGER NOT NULL CHECK(attempt_no >= 2),
        status TEXT NOT NULL CHECK(status IN ('pending','ready','failed','unknown')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        external_picture_id TEXT,
        failure_kind TEXT,
        UNIQUE(channel_account_key, sha256, attempt_no),
        CHECK((status = 'ready' AND external_picture_id IS NOT NULL AND failure_kind IS NULL)
           OR (status = 'failed' AND external_picture_id IS NULL AND failure_kind IN ('invalid_media','rejected','channel_error'))
           OR (status IN ('pending','unknown') AND external_picture_id IS NULL AND failure_kind IS NULL))
    ) STRICT
    """,
    """
    CREATE TRIGGER channel_media_retry_intents_no_rewrite
    BEFORE UPDATE ON channel_media_retry_intents BEGIN
        SELECT RAISE(ABORT, 'media retry intents are immutable');
    END
    """,
    """
    CREATE TRIGGER channel_media_retry_intents_no_delete
    BEFORE DELETE ON channel_media_retry_intents BEGIN
        SELECT RAISE(ABORT, 'media retry intents are immutable');
    END
    """,
    """
    CREATE TRIGGER channel_media_upload_attempts_insert_pending
    BEFORE INSERT ON channel_media_upload_attempts
    WHEN NEW.status <> 'pending'
      OR NOT EXISTS (
        SELECT 1 FROM channel_media_uploads p
        WHERE p.upload_id = NEW.previous_upload_id
          AND p.status = 'failed'
          AND p.channel_account_key = NEW.channel_account_key
          AND p.media_id = NEW.media_id AND p.sha256 = NEW.sha256
      ) AND NOT EXISTS (
        SELECT 1 FROM channel_media_upload_attempts p
        WHERE p.upload_id = NEW.previous_upload_id
          AND p.status = 'failed'
          AND p.channel_account_key = NEW.channel_account_key
          AND p.media_id = NEW.media_id AND p.sha256 = NEW.sha256
      )
    BEGIN SELECT RAISE(ABORT, 'retry attempt requires a failed parent'); END
    """,
    """
    CREATE TRIGGER channel_media_upload_attempts_settle_only
    BEFORE UPDATE ON channel_media_upload_attempts
    WHEN OLD.status <> 'pending' OR NEW.status = 'pending'
      OR NEW.upload_id <> OLD.upload_id OR NEW.retry_intent_id <> OLD.retry_intent_id
      OR NEW.previous_upload_id <> OLD.previous_upload_id
      OR NEW.channel_account_key <> OLD.channel_account_key OR NEW.media_id <> OLD.media_id
      OR NEW.sha256 <> OLD.sha256 OR NEW.attempt_no <> OLD.attempt_no
      OR NEW.created_at <> OLD.created_at
    BEGIN SELECT RAISE(ABORT, 'retry attempts only settle once'); END
    """,
    """
    CREATE TRIGGER channel_media_upload_attempts_no_delete
    BEFORE DELETE ON channel_media_upload_attempts BEGIN
        SELECT RAISE(ABORT, 'retry attempts are immutable');
    END
    """,
)
