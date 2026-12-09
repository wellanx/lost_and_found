"""аккаунты и повторы входящих событий."""

from alembic import op

revision = "001"
down_revision = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute("""CREATE TABLE users (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        blocked boolean NOT NULL DEFAULT false
    )""")
    op.execute("""CREATE TABLE user_accounts (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        user_id bigint NOT NULL REFERENCES users,
        platform text NOT NULL CHECK (platform IN ('time', 'telegram')),
        external_id text NOT NULL,
        actions jsonb NOT NULL DEFAULT '[]',
        step text NOT NULL DEFAULT 'home',
        UNIQUE(platform, external_id)
    )""")
    op.execute("""CREATE TABLE processed_events (
        account_id bigint NOT NULL REFERENCES user_accounts,
        event_id text NOT NULL,
        processed_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY(account_id, event_id)
    )""")


def downgrade() -> None:
    for name in ("processed_events", "user_accounts", "users"):
        op.drop_table(name)
