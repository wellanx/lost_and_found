"""вид каталога и порядок номеров при просмотре."""

from alembic import op

revision = "009"
down_revision = "008"


def upgrade() -> None:
    op.execute("""CREATE TABLE catalog_views (
        account_id bigint PRIMARY KEY REFERENCES user_accounts ON DELETE CASCADE,
        mode text NOT NULL DEFAULT 'cards' CHECK (mode IN ('cards','list')),
        token text NOT NULL,
        listing_ids bigint[] NOT NULL
    )""")


def downgrade() -> None:
    op.execute("""UPDATE user_accounts SET step='home', actions='[]' WHERE step LIKE 'browse:%'""")
    op.drop_table("catalog_views")
