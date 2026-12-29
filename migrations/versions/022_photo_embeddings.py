"""эмбеддинги разрешённых фотографий находок для локального поиска по фото (задача 4.13)."""

from alembic import op

revision = "022"
down_revision = "021"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE photo_embeddings (
            object_key text PRIMARY KEY REFERENCES listing_photos(object_key) ON DELETE CASCADE,
            model_version text NOT NULL,
            photo_digest text NOT NULL,
            vector real[] NOT NULL,
            indexed_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        CREATE INDEX photo_embeddings_model_idx
        ON photo_embeddings (model_version)
    """)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS photo_embeddings_model_idx")
    op.execute("DROP TABLE IF EXISTS photo_embeddings")
