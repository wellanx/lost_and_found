"""дата находки и исправление отдельного поля черновика."""

from alembic import op

revision = "008"
down_revision = "007"

OLD = """'describe','storage','preview','intent','caption','category','campus','kind',
    'attributes','tech','size','color','brand','material','pair','connector','room'"""
NEW = """'correct','title','founddate','replace','fixcategory','fixkind','fixplace','fixstorage'"""


def steps(values: str) -> None:
    op.execute(f"""ALTER TABLE drafts DROP CONSTRAINT supported_step,
        ADD CONSTRAINT supported_step CHECK(stage IN ({values}))""")


def upgrade() -> None:
    steps(f"{OLD},{NEW}")
    op.execute("ALTER TABLE listings ADD COLUMN found_on date")
    op.execute("ALTER TABLE drafts ADD COLUMN found_on date")
    # у старых записей дата неизвестна, подставлять день миграции нельзя
    op.execute("""ALTER TABLE drafts ALTER COLUMN found_on
        SET DEFAULT (now() AT TIME ZONE 'Europe/Moscow')::date""")


def downgrade() -> None:
    op.execute(f"""UPDATE drafts SET stage=CASE WHEN storage IS NULL THEN 'storage' ELSE 'preview' END,
        storage_flow='{{}}',version=version+1 WHERE stage IN ({NEW})""")
    steps(OLD)
    for table in ("drafts", "listings"):
        op.drop_column(table, "found_on")
