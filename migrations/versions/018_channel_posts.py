"""кросспостинг новых объявлений (находок и поисков) в каналы time и telegram."""

from alembic import op

revision = "018"
down_revision = "017"


def upgrade() -> None:
    op.execute("""CREATE TABLE channel_posts (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        listing_id bigint NOT NULL REFERENCES listings ON DELETE CASCADE,
        platform text NOT NULL CHECK (platform IN ('time','telegram')),
        target text NOT NULL,
        status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','sent','failed','cancelled')),
        external_post_id text NOT NULL DEFAULT '',
        attempts integer NOT NULL DEFAULT 0,
        max_attempts integer NOT NULL DEFAULT 5,
        next_attempt_at timestamptz NOT NULL DEFAULT now(),
        last_error text NOT NULL DEFAULT '',
        created_at timestamptz NOT NULL DEFAULT now(),
        sent_at timestamptz,
        UNIQUE (listing_id, platform)
    )""")
    op.execute(
        "CREATE INDEX channel_posts_due ON channel_posts (next_attempt_at, id) "
        "WHERE status = 'pending'"
    )


def downgrade() -> None:
    op.drop_index("channel_posts_due", table_name="channel_posts")
    op.drop_table("channel_posts")
