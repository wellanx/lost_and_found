"""версионированный индекс плотных патчей и csls-векторов для визуального поиска v3_dense (задача 4.25)."""

from alembic import op

revision = "024"
down_revision = "023"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE photo_dense_indexes (
            object_key text PRIMARY KEY REFERENCES listing_photos(object_key) ON DELETE CASCADE,
            model_version text NOT NULL,
            siglip_model_version text NOT NULL,
            index_version text NOT NULL,
            photo_digest text NOT NULL,
            patch_count smallint NOT NULL CHECK (patch_count > 0),
            patch_dim smallint NOT NULL CHECK (patch_dim > 0),
            patches_i8 bytea NOT NULL,
            scales_f16 bytea NOT NULL,
            hub_f16 bytea NOT NULL,
            weights_f16 bytea NOT NULL,
            sig_full bytea NOT NULL,
            sig_full_hub real NOT NULL,
            sig_fg bytea,
            sig_fg_hub real,
            indexed_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        CREATE INDEX photo_dense_indexes_ver_idx
        ON photo_dense_indexes (model_version, siglip_model_version, index_version)
    """)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS photo_dense_indexes_ver_idx")
    op.execute("DROP TABLE IF EXISTS photo_dense_indexes")
