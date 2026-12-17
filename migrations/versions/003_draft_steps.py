"""возврат к незавершённым находкам."""

from alembic import op

revision = "003"
down_revision = "002"


def upgrade() -> None:
    op.execute("""ALTER TABLE drafts
        ADD COLUMN stage text NOT NULL DEFAULT 'storage'
            CHECK(stage IN ('describe','storage','preview')),
        ADD COLUMN updated_at timestamptz NOT NULL DEFAULT now()""")
    op.execute("UPDATE drafts SET stage='preview' WHERE storage IS NOT NULL")
    op.execute("CREATE INDEX drafts_recent ON drafts(author_id,updated_at DESC,id DESC)")


def downgrade() -> None:
    op.drop_index("drafts_recent", table_name="drafts")
    op.execute("ALTER TABLE drafts DROP COLUMN stage, DROP COLUMN updated_at")
