"""дата описи, если известна, хранится отдельно от даты находки."""

from alembic import op

revision = "011"
down_revision = "010"


def upgrade() -> None:
    op.execute("ALTER TABLE listings ADD COLUMN inventoried_on date")


def downgrade() -> None:
    op.drop_column("listings", "inventoried_on")
