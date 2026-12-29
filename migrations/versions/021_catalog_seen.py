"""учёт просмотренных находок в каталоге отдельно для каждого аккаунта (задача 4.12)."""

from alembic import op

revision = "021"
down_revision = "020"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE catalog_seen_state (
            account_id bigint PRIMARY KEY REFERENCES user_accounts(id) ON DELETE CASCADE,
            baseline_at timestamptz NOT NULL,
            baseline_max_id bigint NOT NULL DEFAULT 0,
            updated_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        CREATE TABLE catalog_seen_items (
            account_id bigint NOT NULL REFERENCES user_accounts(id) ON DELETE CASCADE,
            listing_id bigint NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
            seen_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (account_id, listing_id)
        )
    """)
    op.execute("""
        CREATE INDEX listings_active_found_pub_idx
        ON listings (published_at, id)
        WHERE status = 'active' AND kind = 'found'
    """)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS listings_active_found_pub_idx")
    op.execute("DROP TABLE IF EXISTS catalog_seen_items")
    op.execute("DROP TABLE IF EXISTS catalog_seen_state")
