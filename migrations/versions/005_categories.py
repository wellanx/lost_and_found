"""поля находки и дополнительные шаги черновика."""

from alembic import op

revision = "005"
down_revision = "004"


def upgrade() -> None:
    for table in ("drafts", "listings"):
        op.execute(f"""ALTER TABLE {table} ADD COLUMN features jsonb NOT NULL DEFAULT '{{}}'
            CHECK(jsonb_typeof(features)='object')""")
    op.execute("""ALTER TABLE drafts DROP CONSTRAINT supported_step,
        ADD CONSTRAINT supported_step CHECK(stage IN (
            'describe','storage','preview','intent','caption','category','campus','kind',
            'attributes','tech','size','color','brand','material','pair','connector','room'
        ))""")


def downgrade() -> None:
    op.execute("""UPDATE drafts SET stage='describe'
        WHERE stage NOT IN ('describe','storage','preview','intent','caption')""")
    op.execute("""ALTER TABLE drafts DROP CONSTRAINT supported_step,
        ADD CONSTRAINT supported_step CHECK(stage IN ('describe','storage','preview','intent','caption'))""")
    for table in ("drafts", "listings"):
        op.drop_column(table, "features")
