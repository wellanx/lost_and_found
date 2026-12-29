"""условия поиска относятся к аккаунту, публичные карточки их не содержат."""

from alembic import op

revision = "010"
down_revision = "009"


def upgrade() -> None:
    op.execute("""ALTER TABLE catalog_views ADD COLUMN filters jsonb NOT NULL DEFAULT '{}'
        CHECK(jsonb_typeof(filters)='object')""")


def downgrade() -> None:
    op.execute("""UPDATE user_accounts SET step='home', actions='[]'
                   WHERE step LIKE 'filters:%' OR step LIKE 'browse:%'""")
    op.drop_column("catalog_views", "filters")
