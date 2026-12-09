"""общий каталог текстовых находок."""

from alembic import op

revision = "002"
down_revision = "001"


def upgrade() -> None:
    op.execute("""CREATE TABLE drafts (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        author_id bigint NOT NULL REFERENCES user_accounts,
        title text NOT NULL CHECK(length(title) BETWEEN 1 AND 100),
        place text NOT NULL,
        storage text CHECK(storage IN ('finder','desk','here')),
        version integer NOT NULL DEFAULT 1,
        UNIQUE (id, author_id)
    )""")
    op.execute("""CREATE TABLE listings (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        draft_id bigint UNIQUE NOT NULL,
        author_id bigint NOT NULL REFERENCES user_accounts,
        title text NOT NULL CHECK(length(title) BETWEEN 1 AND 100),
        place text NOT NULL,
        storage text NOT NULL CHECK(storage IN ('finder','desk','here')),
        status text NOT NULL DEFAULT 'active' CHECK(status IN ('active','archived')),
        version integer NOT NULL DEFAULT 1,
        published_at timestamptz NOT NULL DEFAULT now(),
        FOREIGN KEY (draft_id, author_id) REFERENCES drafts(id,author_id)
    )""")
    op.execute("CREATE INDEX recent_active ON listings (id DESC) WHERE status='active'")
    op.execute("CREATE INDEX by_author ON listings (author_id, id DESC)")
    op.execute("""CREATE TABLE listing_history (
        listing_id bigint NOT NULL REFERENCES listings,
        version integer NOT NULL,
        changed_at timestamptz NOT NULL DEFAULT now(),
        actor_id bigint NOT NULL REFERENCES user_accounts,
        snapshot jsonb NOT NULL,
        PRIMARY KEY(listing_id,version)
    )""")
    op.execute("""CREATE TABLE outbox (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        listing_id bigint NOT NULL,
        version integer NOT NULL,
        kind text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (listing_id, version, kind),
        FOREIGN KEY(listing_id, version) REFERENCES listing_history
    )""")


def downgrade() -> None:
    for name in ("outbox", "listing_history", "listings", "drafts"):
        op.drop_table(name)
