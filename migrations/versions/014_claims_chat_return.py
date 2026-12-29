"""отклики, проверка владельца, прокси-чат, встречи, блокировки и возврат."""

from alembic import op

revision = "014"
down_revision = "013"


def upgrade() -> None:
    op.execute(
        "ALTER TABLE user_accounts ADD COLUMN pending_reply jsonb NOT NULL DEFAULT '{}' "
        "CHECK (jsonb_typeof(pending_reply)='object')"
    )
    op.execute("""CREATE TABLE claims (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        listing_id bigint NOT NULL REFERENCES listings ON DELETE CASCADE,
        linked_listing_id bigint REFERENCES listings ON DELETE SET NULL,
        claimant_id bigint NOT NULL REFERENCES user_accounts ON DELETE CASCADE,
        owner_id bigint NOT NULL REFERENCES user_accounts ON DELETE CASCADE,
        direction text NOT NULL CHECK (direction IN ('owner_claims_found','finder_offers_lost')),
        offer_mode text NOT NULL DEFAULT '' CHECK (offer_mode IN ('','linked','private','here','desk')),
        answer_text text NOT NULL CHECK (length(answer_text) BETWEEN 1 AND 500),
        clarify_question text NOT NULL DEFAULT '' CHECK (length(clarify_question) <= 300),
        clarify_answer text NOT NULL DEFAULT '' CHECK (length(clarify_answer) <= 500),
        status text NOT NULL DEFAULT 'pending' CHECK (status IN (
            'pending','clarify','approved','rejected','withdrawn','cancelled','returned','disputed'
        )),
        return_requested_by bigint REFERENCES user_accounts ON DELETE SET NULL,
        return_requested_at timestamptz,
        version integer NOT NULL DEFAULT 1,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now()
    )""")
    op.execute("CREATE INDEX claims_listing ON claims (listing_id, id DESC)")
    op.execute("CREATE INDEX claims_claimant ON claims (claimant_id, id DESC)")
    op.execute("CREATE INDEX claims_owner ON claims (owner_id, id DESC)")
    op.execute(
        "CREATE UNIQUE INDEX one_active_agreement_per_listing ON claims (listing_id) "
        "WHERE status = 'approved'"
    )
    op.execute(
        "CREATE UNIQUE INDEX one_open_claim_per_pair ON claims (listing_id, claimant_id) "
        "WHERE status IN ('pending','clarify','approved')"
    )
    op.execute("""CREATE TABLE claim_waitlist (
        listing_id bigint NOT NULL REFERENCES listings ON DELETE CASCADE,
        account_id bigint NOT NULL REFERENCES user_accounts ON DELETE CASCADE,
        created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (listing_id, account_id)
    )""")
    op.execute("""CREATE TABLE conversations (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        claim_id bigint NOT NULL UNIQUE REFERENCES claims ON DELETE CASCADE,
        listing_id bigint NOT NULL REFERENCES listings ON DELETE CASCADE,
        finder_id bigint NOT NULL REFERENCES user_accounts ON DELETE CASCADE,
        owner_id bigint NOT NULL REFERENCES user_accounts ON DELETE CASCADE,
        status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed','blocked')),
        blocked_by bigint REFERENCES user_accounts ON DELETE SET NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        closed_at timestamptz
    )""")
    op.execute("""CREATE TABLE messages (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        conversation_id bigint NOT NULL REFERENCES conversations ON DELETE CASCADE,
        sender_id bigint NOT NULL REFERENCES user_accounts ON DELETE CASCADE,
        recipient_id bigint NOT NULL REFERENCES user_accounts ON DELETE CASCADE,
        body text NOT NULL CHECK (length(body) BETWEEN 1 AND 1000),
        delivery_status text NOT NULL DEFAULT 'pending'
            CHECK (delivery_status IN ('pending','sent','failed','cancelled')),
        created_at timestamptz NOT NULL DEFAULT now(),
        read_at timestamptz
    )""")
    op.execute("CREATE INDEX messages_conv ON messages (conversation_id, id DESC)")
    op.execute("""CREATE TABLE meetings (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        conversation_id bigint NOT NULL REFERENCES conversations ON DELETE CASCADE,
        proposer_id bigint NOT NULL REFERENCES user_accounts ON DELETE CASCADE,
        place text NOT NULL CHECK (length(place) BETWEEN 2 AND 120),
        meeting_at timestamptz NOT NULL,
        status text NOT NULL DEFAULT 'proposed'
            CHECK (status IN ('proposed','accepted','rescheduled','cancelled','expired')),
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now()
    )""")
    op.execute("""CREATE TABLE user_blocks (
        blocker_id bigint NOT NULL REFERENCES user_accounts ON DELETE CASCADE,
        blocked_id bigint NOT NULL REFERENCES user_accounts ON DELETE CASCADE,
        created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (blocker_id, blocked_id)
    )""")
    op.execute("""CREATE TABLE listing_signals (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        listing_id bigint NOT NULL REFERENCES listings ON DELETE CASCADE,
        sender_id bigint NOT NULL REFERENCES user_accounts ON DELETE CASCADE,
        kind text NOT NULL CHECK (kind IN ('picked_up','not_there','moved_to')),
        note text NOT NULL DEFAULT '' CHECK (length(note) <= 200),
        created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (listing_id, sender_id, kind)
    )""")


def downgrade() -> None:
    op.drop_table("listing_signals")
    op.drop_table("user_blocks")
    op.drop_table("meetings")
    op.drop_index("messages_conv", table_name="messages")
    op.drop_table("messages")
    op.drop_table("conversations")
    op.drop_table("claim_waitlist")
    op.drop_index("one_open_claim_per_pair", table_name="claims")
    op.drop_index("one_active_agreement_per_listing", table_name="claims")
    op.drop_index("claims_owner", table_name="claims")
    op.drop_index("claims_claimant", table_name="claims")
    op.drop_index("claims_listing", table_name="claims")
    op.drop_table("claims")
    op.drop_column("user_accounts", "pending_reply")
