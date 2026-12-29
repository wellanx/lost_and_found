"""сохранение handle для взаимного перехода в лс и согласий в чате."""

from alembic import op

revision = "017"
down_revision = "016"


def upgrade() -> None:
    op.execute(
        "ALTER TABLE user_accounts ADD COLUMN handle text NOT NULL DEFAULT '' "
        "CHECK (length(handle) <= 80)"
    )
    op.execute(
        "ALTER TABLE conversations ADD COLUMN finder_dm_contact text NOT NULL DEFAULT '' "
        "CHECK (length(finder_dm_contact) <= 200)"
    )
    op.execute(
        "ALTER TABLE conversations ADD COLUMN owner_dm_contact text NOT NULL DEFAULT '' "
        "CHECK (length(owner_dm_contact) <= 200)"
    )
    op.execute("ALTER TABLE conversations ADD COLUMN dm_shared boolean NOT NULL DEFAULT false")


def downgrade() -> None:
    op.drop_column("conversations", "dm_shared")
    op.drop_column("conversations", "owner_dm_contact")
    op.drop_column("conversations", "finder_dm_contact")
    op.drop_column("user_accounts", "handle")
