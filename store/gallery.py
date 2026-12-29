"""Additive gallery tables, independent of the SDK schema version."""

from __future__ import annotations

from .visual_store import VisualStore

# Older readers see only active stickers. Archived files stay in place, outside
# generated-image cache management. The FK cascade only removes reservations on undo.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS gallery_archives (
    archive_id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    keeper_id TEXT NOT NULL,
    snapshot TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gallery_reserved (
    sticker_id TEXT PRIMARY KEY,
    archive_id TEXT NOT NULL REFERENCES gallery_archives(archive_id) ON DELETE CASCADE,
    sha256 TEXT UNIQUE NOT NULL,
    phash TEXT NOT NULL,
    scope_mode TEXT NOT NULL,
    byte_size INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gallery_reserved_archive ON gallery_reserved(archive_id);
CREATE TRIGGER IF NOT EXISTS gallery_no_reuse BEFORE INSERT ON stickers
WHEN EXISTS (SELECT 1 FROM gallery_reserved WHERE sticker_id=NEW.sticker_id OR sha256=NEW.sha256)
BEGIN SELECT RAISE(ABORT, 'archived sticker'); END;

CREATE TABLE IF NOT EXISTS isolated_references (
    sticker_id TEXT PRIMARY KEY REFERENCES stickers(sticker_id) ON DELETE CASCADE,
    previous_scope TEXT NOT NULL,
    previous_character TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gallery_version (singleton INTEGER PRIMARY KEY, revision INTEGER NOT NULL);
INSERT OR IGNORE INTO gallery_version VALUES(1, 0);
CREATE TABLE IF NOT EXISTS gallery_changes (sticker_id TEXT PRIMARY KEY, revision INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS idx_gallery_revision ON gallery_changes(revision);
"""
CHANGE_WINDOW = 20000


def ensure_gallery(store: VisualStore) -> None:
    """Journal only candidate-affecting writes, including changes through other connections."""
    with store.transaction() as db:
        db.executescript(_SCHEMA)
        for event, row, condition in (
            ("INSERT", "NEW", ""),
            ("DELETE", "OLD", ""),
            ("UPDATE", "NEW", """WHEN OLD.phash != NEW.phash OR OLD.scope_mode != NEW.scope_mode
                OR OLD.origin_scope != NEW.origin_scope OR OLD.sticker_id != NEW.sticker_id"""),
        ):
            renamed = "" if event != "UPDATE" else """
                INSERT INTO gallery_changes SELECT OLD.sticker_id, revision FROM gallery_version
                WHERE OLD.sticker_id != NEW.sticker_id
                ON CONFLICT(sticker_id) DO UPDATE SET revision=excluded.revision;
            """
            db.execute(f"""
                CREATE TRIGGER IF NOT EXISTS gallery_track_{event} AFTER {event} ON stickers {condition}
                BEGIN
                    UPDATE gallery_version SET revision=revision+1;
                    INSERT INTO gallery_changes SELECT {row}.sticker_id, revision FROM gallery_version WHERE 1
                    ON CONFLICT(sticker_id) DO UPDATE SET revision=excluded.revision;
                    {renamed}
                    DELETE FROM gallery_changes WHERE revision <= (SELECT revision FROM gallery_version) - {CHANGE_WINDOW};
                END
            """)
