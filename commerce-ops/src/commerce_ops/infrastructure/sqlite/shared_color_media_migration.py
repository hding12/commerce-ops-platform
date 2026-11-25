"""Shared hero ownership; legacy version bindings remain unchanged."""
SHARED_COLOR_MEDIA_MIGRATION = (
    """CREATE TABLE hero_color_media_bindings (
        hero_version_id TEXT NOT NULL REFERENCES hero_versions(hero_version_id),
        media_group_id TEXT NOT NULL CHECK(length(media_group_id)=67 AND substr(media_group_id,1,3)='mg-' AND substr(media_group_id,4) NOT GLOB '*[^0-9a-f]*'),
        media_sha256 TEXT CHECK(media_sha256 IS NULL OR length(media_sha256)=64 AND media_sha256 NOT GLOB '*[^0-9a-f]*'),
        PRIMARY KEY(hero_version_id,media_group_id))""",
    """CREATE TRIGGER hero_color_media_insert_draft BEFORE INSERT ON hero_color_media_bindings
        WHEN (SELECT status FROM hero_versions WHERE hero_version_id=NEW.hero_version_id) <> 'draft'
        BEGIN SELECT RAISE(ABORT, 'shared hero edits require draft'); END""",
    """CREATE TRIGGER hero_color_media_delete_draft BEFORE DELETE ON hero_color_media_bindings
        WHEN (SELECT status FROM hero_versions WHERE hero_version_id=OLD.hero_version_id) <> 'draft'
        BEGIN SELECT RAISE(ABORT, 'shared hero edits require draft'); END""",
    """CREATE TRIGGER hero_color_media_no_update BEFORE UPDATE ON hero_color_media_bindings
        BEGIN SELECT RAISE(ABORT, 'shared hero bindings are immutable rows'); END""",
)
