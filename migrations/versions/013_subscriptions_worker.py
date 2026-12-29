"""подписки, совпадения, журнал доставки уведомлений и напоминания."""

from alembic import op

revision = "013"
down_revision = "012"


def upgrade() -> None:
    op.execute("""ALTER TABLE outbox
        ADD COLUMN processed_at timestamptz,
        ADD COLUMN attempts integer NOT NULL DEFAULT 0,
        ADD COLUMN next_attempt_at timestamptz NOT NULL DEFAULT now(),
        ADD COLUMN last_error text NOT NULL DEFAULT ''""")
    op.execute(
        "CREATE INDEX outbox_pending ON outbox (next_attempt_at, id) WHERE processed_at IS NULL"
    )
    op.execute("""CREATE TABLE subscriptions (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        account_id bigint NOT NULL REFERENCES user_accounts ON DELETE CASCADE,
        listing_id bigint REFERENCES listings ON DELETE SET NULL,
        filters jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(filters)='object'),
        loss_date date,
        duration_days integer NOT NULL DEFAULT 14 CHECK (duration_days IN (3, 7, 14, 30)),
        status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','expired','deleted')),
        expires_at timestamptz NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now()
    )""")
    op.execute(
        "CREATE INDEX subscriptions_active ON subscriptions (account_id, id DESC) "
        "WHERE status IN ('active','paused')"
    )
    op.execute("""CREATE TABLE matches (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        account_id bigint NOT NULL REFERENCES user_accounts ON DELETE CASCADE,
        source_listing_id bigint NOT NULL REFERENCES listings ON DELETE CASCADE,
        target_listing_id bigint REFERENCES listings ON DELETE SET NULL,
        subscription_id bigint REFERENCES subscriptions ON DELETE SET NULL,
        reason text NOT NULL,
        state text NOT NULL DEFAULT 'new' CHECK (state IN ('new','notified','dismissed')),
        created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (account_id, source_listing_id)
    )""")
    op.execute("""CREATE TABLE notifications (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        account_id bigint NOT NULL REFERENCES user_accounts ON DELETE CASCADE,
        platform text NOT NULL CHECK (platform IN ('time','telegram')),
        chat_id text NOT NULL,
        kind text NOT NULL CHECK (kind IN (
            'match','digest','claim','message','meeting','reminder','storage_change','return','moderation'
        )),
        dedup_key text NOT NULL UNIQUE,
        listing_id bigint REFERENCES listings ON DELETE SET NULL,
        subscription_id bigint REFERENCES subscriptions ON DELETE SET NULL,
        conversation_id bigint,
        payload jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(payload)='object'),
        status text NOT NULL DEFAULT 'pending' CHECK (status IN (
            'pending','sent','unknown','failed','cancelled','deferred'
        )),
        attempts integer NOT NULL DEFAULT 0,
        max_attempts integer NOT NULL DEFAULT 5,
        next_attempt_at timestamptz NOT NULL DEFAULT now(),
        last_error text NOT NULL DEFAULT '',
        error_kind text NOT NULL DEFAULT '' CHECK (error_kind IN ('','transient','permanent','unknown')),
        created_at timestamptz NOT NULL DEFAULT now(),
        sent_at timestamptz
    )""")
    op.execute(
        "CREATE INDEX notifications_due ON notifications (next_attempt_at, id) "
        "WHERE status IN ('pending','deferred')"
    )
    op.execute("""CREATE TABLE reminders_sent (
        entity_type text NOT NULL CHECK (entity_type IN ('draft','listing','meeting')),
        entity_id bigint NOT NULL,
        reminder_kind text NOT NULL,
        sent_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (entity_type, entity_id, reminder_kind)
    )""")


def downgrade() -> None:
    op.drop_table("reminders_sent")
    op.drop_index("notifications_due", table_name="notifications")
    op.drop_table("notifications")
    op.drop_table("matches")
    op.drop_index("subscriptions_active", table_name="subscriptions")
    op.drop_table("subscriptions")
    op.drop_index("outbox_pending", table_name="outbox")
    for col in ("last_error", "next_attempt_at", "attempts", "processed_at"):
        op.drop_column("outbox", col)
