"""отдельное место хранения и незавершённый выбор автора."""

from alembic import op

revision = "006"
down_revision = "005"


def upgrade() -> None:
    for table in ("drafts", "listings"):
        op.execute(f"""ALTER TABLE {table}
            ADD COLUMN storage_info jsonb NOT NULL DEFAULT '{{}}'
                CHECK(jsonb_typeof(storage_info)='object'),
            ADD COLUMN storage_flow jsonb NOT NULL DEFAULT '{{}}'
                CHECK(jsonb_typeof(storage_flow)='object')""")
        # раньше единственной точкой передачи был ресепшен. время наблюдения неизвестно.
        op.execute(f"""UPDATE {table} SET storage_info=CASE storage
            WHEN 'desk' THEN jsonb_build_object('point','reception',
                'campus',coalesce(features->>'campus','skip'))
            WHEN 'here' THEN jsonb_build_object('detail',place)
            END WHERE storage IN ('desk','here')""")


def downgrade() -> None:
    for table in ("drafts", "listings"):
        op.drop_column(table, "storage_flow")
        op.drop_column(table, "storage_info")
