"""операционные флаги остановки и журнал пульса процессов для мониторинга."""

from alembic import op

revision = "016"
down_revision = "015"


def upgrade() -> None:
    op.execute("""CREATE TABLE system_flags (
        key text PRIMARY KEY CHECK (key IN ('pause_publications','pause_notifications')),
        enabled boolean NOT NULL DEFAULT false,
        reason text NOT NULL DEFAULT '',
        updated_at timestamptz NOT NULL DEFAULT now()
    )""")
    op.execute("""INSERT INTO system_flags(key, enabled) VALUES
        ('pause_publications', false),
        ('pause_notifications', false)
    """)
    op.execute("""CREATE TABLE bot_heartbeats (
        service text PRIMARY KEY CHECK (service IN ('telegram','time','worker','api')),
        status text NOT NULL DEFAULT 'ok' CHECK (status IN ('ok','degraded','error')),
        last_seen_at timestamptz NOT NULL DEFAULT now(),
        last_error text NOT NULL DEFAULT ''
    )""")


def downgrade() -> None:
    op.drop_table("bot_heartbeats")
    op.drop_table("system_flags")
