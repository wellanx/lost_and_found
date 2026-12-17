"""личные ссылки на вложения и объединение сообщений альбома."""

from alembic import op

revision = "004"
down_revision = "003"


def upgrade() -> None:
    op.execute("""ALTER TABLE drafts
        DROP CONSTRAINT drafts_stage_check,
        ADD COLUMN uploads text[] NOT NULL DEFAULT '{}',
        ADD CONSTRAINT supported_step CHECK(stage IN ('describe','storage','preview','intent','caption'))""")
    op.execute("""CREATE TABLE draft_albums(
        author_id bigint NOT NULL REFERENCES user_accounts,
        album text NOT NULL,
        draft_id bigint REFERENCES drafts ON DELETE SET NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY(author_id,album)
    )""")


def downgrade() -> None:
    op.drop_table("draft_albums")
    op.execute("UPDATE drafts SET stage='describe' WHERE stage IN ('intent','caption')")
    op.execute("""ALTER TABLE drafts
        DROP CONSTRAINT supported_step,
        DROP COLUMN uploads,
        ADD CONSTRAINT drafts_stage_check CHECK(stage IN ('describe','storage','preview'))""")
