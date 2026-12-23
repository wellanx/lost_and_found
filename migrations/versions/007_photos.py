"""очищенные фото, порядок альбома и очередь удаления объектов."""

from alembic import op

revision = "007"
down_revision = "006"


def upgrade() -> None:
    op.execute("""CREATE TABLE listing_photos (
        object_key text PRIMARY KEY CHECK(object_key ~ '^[0-9a-f]{32}$'),
        draft_id bigint NOT NULL REFERENCES drafts ON DELETE CASCADE,
        listing_id bigint REFERENCES listings ON DELETE CASCADE,
        position integer NOT NULL CHECK(position BETWEEN 1 AND 10),
        digest text NOT NULL,
        thumb_digest text NOT NULL,
        state text NOT NULL CHECK(state IN ('pending','review','approved','rejected')),
        CHECK(listing_id IS NULL OR state='approved'),
        UNIQUE(draft_id,position),
        UNIQUE(listing_id,position)
    )""")
    op.execute("""CREATE TABLE photo_cleanup (
        object_key text PRIMARY KEY,
        due_at timestamptz NOT NULL DEFAULT now()
    )""")
    op.execute("""CREATE FUNCTION discard_photos() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            DELETE FROM listing_photos WHERE draft_id=NEW.id AND listing_id IS NULL;
            RETURN NEW;
        END $$""")
    op.execute("""CREATE TRIGGER changed_uploads AFTER UPDATE OF uploads ON drafts
        FOR EACH ROW WHEN (OLD.uploads IS DISTINCT FROM NEW.uploads)
        EXECUTE FUNCTION discard_photos()""")
    op.execute("""CREATE FUNCTION queue_photo_cleanup() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO photo_cleanup(object_key) VALUES (OLD.object_key)
            ON CONFLICT(object_key) DO UPDATE SET due_at=now();
            RETURN OLD;
        END $$""")
    op.execute("""CREATE TRIGGER removed_photo AFTER DELETE ON listing_photos
        FOR EACH ROW EXECUTE FUNCTION queue_photo_cleanup()""")


def downgrade() -> None:
    op.execute("DROP TRIGGER changed_uploads ON drafts")
    op.execute("DROP FUNCTION discard_photos()")
    op.drop_table("listing_photos")
    op.execute("DROP FUNCTION queue_photo_cleanup()")
    op.drop_table("photo_cleanup")
