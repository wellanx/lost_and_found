"""отслеживание доставленных карточек и номера порции при выдаче поиска."""

from alembic import op

revision = "020"
down_revision = "019"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE catalog_views
        ADD COLUMN delivered_ids bigint[] NOT NULL DEFAULT '{}',
        ADD COLUMN batch_seq integer NOT NULL DEFAULT 0
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE catalog_views
        DROP COLUMN batch_seq,
        DROP COLUMN delivered_ids
    """)
