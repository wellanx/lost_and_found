"""привязка блокировки собеседника к конкретному объявлению (user_blocks.listing_id)."""

from alembic import op

revision = "019"
down_revision = "018"


def upgrade() -> None:
    op.execute("DELETE FROM user_blocks")
    op.execute("ALTER TABLE user_blocks DROP CONSTRAINT user_blocks_pkey")
    op.execute(
        "ALTER TABLE user_blocks ADD COLUMN listing_id bigint NOT NULL "
        "REFERENCES listings ON DELETE CASCADE"
    )
    op.execute("ALTER TABLE user_blocks ADD PRIMARY KEY (blocker_id, blocked_id, listing_id)")
    op.execute(
        "CREATE INDEX user_blocks_listing_pair ON user_blocks (listing_id, blocker_id, blocked_id)"
    )


def downgrade() -> None:
    op.drop_index("user_blocks_listing_pair", table_name="user_blocks")
    op.execute("ALTER TABLE user_blocks DROP CONSTRAINT user_blocks_pkey")
    op.execute("DELETE FROM user_blocks")
    op.drop_column("user_blocks", "listing_id")
    op.execute("ALTER TABLE user_blocks ADD PRIMARY KEY (blocker_id, blocked_id)")
