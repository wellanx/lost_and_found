"""версионированные эмбеддинги выделенных областей предметов на фото каталога (задача 4.17)."""

from alembic import op

revision = "023"
down_revision = "022"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE photo_embeddings
        ADD COLUMN regions_detector_version text NOT NULL DEFAULT '',
        ADD COLUMN regions_digest text NOT NULL DEFAULT ''
    """)
    op.execute("""
        CREATE TABLE photo_region_embeddings (
            object_key text NOT NULL REFERENCES listing_photos(object_key) ON DELETE CASCADE,
            region_idx smallint NOT NULL CHECK (region_idx >= 1 AND region_idx <= 4),
            model_version text NOT NULL,
            detector_version text NOT NULL,
            photo_digest text NOT NULL,
            vector real[] NOT NULL,
            indexed_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (object_key, region_idx)
        )
    """)
    op.execute("""
        CREATE INDEX photo_region_embeddings_ver_idx
        ON photo_region_embeddings (model_version, detector_version)
    """)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS photo_region_embeddings_ver_idx")
    op.execute("DROP TABLE IF EXISTS photo_region_embeddings")
    op.execute("""
        ALTER TABLE photo_embeddings
        DROP COLUMN IF EXISTS regions_digest,
        DROP COLUMN IF EXISTS regions_detector_version
    """)
