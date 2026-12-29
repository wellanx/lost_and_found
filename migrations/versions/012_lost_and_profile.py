"""пропажи, закладки, личные настройки и расширенные статусы объявлений."""

from alembic import op

revision = "012"
down_revision = "011"

OLD_STEPS = """'describe','storage','preview','intent','caption','category','campus','kind',
    'attributes','tech','size','color','brand','material','pair','connector','room',
    'correct','title','founddate','replace','fixcategory','fixkind','fixplace','fixstorage'"""
NEW_STEPS = """'lost_search','lost_places','lost_note','lost_confirm'"""


def upgrade() -> None:
    op.execute("ALTER TABLE user_accounts ADD COLUMN chat_id text NOT NULL DEFAULT ''")
    op.execute("""ALTER TABLE drafts
        ADD COLUMN kind text NOT NULL DEFAULT 'found' CHECK (kind IN ('found','lost')),
        ADD COLUMN private_note text NOT NULL DEFAULT '' CHECK (length(private_note) <= 300)""")
    op.execute(f"""ALTER TABLE drafts DROP CONSTRAINT supported_step,
        ADD CONSTRAINT supported_step CHECK(stage IN ({OLD_STEPS},{NEW_STEPS}))""")
    op.execute("""ALTER TABLE listings
        ADD COLUMN kind text NOT NULL DEFAULT 'found' CHECK (kind IN ('found','lost')),
        ADD COLUMN private_note text NOT NULL DEFAULT '' CHECK (length(private_note) <= 300),
        ADD COLUMN resolution text NOT NULL DEFAULT '',
        ADD COLUMN refreshed_at timestamptz NOT NULL DEFAULT now(),
        ADD COLUMN staff_confirmed boolean NOT NULL DEFAULT false,
        ADD COLUMN needs_check boolean NOT NULL DEFAULT false,
        ADD COLUMN merged_into_id bigint REFERENCES listings(id)""")
    op.execute("ALTER TABLE listings ALTER COLUMN storage DROP NOT NULL")
    op.execute("""ALTER TABLE listings
        DROP CONSTRAINT listings_storage_check,
        ADD CONSTRAINT listings_storage_kind CHECK (
            (kind='found' AND storage IN ('finder','desk','here'))
            OR (kind='lost' AND storage IS NULL)
        )""")
    op.execute("""ALTER TABLE listings
        DROP CONSTRAINT listings_status_check,
        ADD CONSTRAINT listings_status_check CHECK (
            status IN ('active','agreed','pending_confirm','returned','archived','hidden','deleted')
        )""")
    op.execute("CREATE INDEX active_by_kind ON listings (kind, id DESC) WHERE status='active'")
    op.execute("""CREATE TABLE favorites (
        account_id bigint NOT NULL REFERENCES user_accounts ON DELETE CASCADE,
        listing_id bigint NOT NULL REFERENCES listings ON DELETE CASCADE,
        created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (account_id, listing_id)
    )""")
    op.execute("""CREATE TABLE account_settings (
        account_id bigint PRIMARY KEY REFERENCES user_accounts ON DELETE CASCADE,
        preferred_campus text NOT NULL DEFAULT '' CHECK (preferred_campus IN ('','dukat','ct','hotel')),
        notify_matches text NOT NULL DEFAULT 'immediate' CHECK (notify_matches IN ('immediate','daily','off')),
        notify_claims boolean NOT NULL DEFAULT true,
        notify_meetings boolean NOT NULL DEFAULT true,
        notify_reminders boolean NOT NULL DEFAULT true,
        quiet_start smallint CHECK (quiet_start IS NULL OR quiet_start BETWEEN 0 AND 23),
        quiet_end smallint CHECK (quiet_end IS NULL OR quiet_end BETWEEN 0 AND 23)
    )""")


def downgrade() -> None:
    op.execute("""UPDATE user_accounts SET step='home', actions='[]'
        WHERE step LIKE 'lost:%' OR step LIKE 'mine:%' OR step LIKE 'settings:%'""")
    op.drop_table("account_settings")
    op.drop_table("favorites")
    op.drop_index("active_by_kind", table_name="listings")
    op.execute("DELETE FROM outbox WHERE listing_id IN (SELECT id FROM listings WHERE kind='lost')")
    op.execute(
        "DELETE FROM listing_history WHERE listing_id IN (SELECT id FROM listings WHERE kind='lost')"
    )
    op.execute("DELETE FROM listings WHERE kind='lost'")
    op.execute("DELETE FROM drafts WHERE kind='lost'")
    op.execute("UPDATE listings SET status='archived' WHERE status NOT IN ('active','archived')")
    op.execute("""ALTER TABLE listings
        DROP CONSTRAINT listings_status_check,
        ADD CONSTRAINT listings_status_check CHECK (status IN ('active','archived'))""")
    op.execute("""ALTER TABLE listings
        DROP CONSTRAINT listings_storage_kind,
        ALTER COLUMN storage SET NOT NULL,
        ADD CONSTRAINT listings_storage_check CHECK (storage IN ('finder','desk','here'))""")
    for col in (
        "merged_into_id",
        "needs_check",
        "staff_confirmed",
        "refreshed_at",
        "resolution",
        "private_note",
        "kind",
    ):
        op.drop_column("listings", col)
    op.execute(f"""UPDATE drafts SET stage=CASE WHEN storage IS NULL THEN 'storage' ELSE 'preview' END
        WHERE stage IN ({NEW_STEPS})""")
    op.execute(f"""ALTER TABLE drafts DROP CONSTRAINT supported_step,
        ADD CONSTRAINT supported_step CHECK(stage IN ({OLD_STEPS}))""")
    op.drop_column("drafts", "private_note")
    op.drop_column("drafts", "kind")
    op.drop_column("user_accounts", "chat_id")
