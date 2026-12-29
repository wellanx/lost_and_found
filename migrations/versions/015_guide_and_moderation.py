"""справочник точек цу, роли, очередь жалоб, журнал модерации и разбор дублей."""

from alembic import op

revision = "015"
down_revision = "014"


def upgrade() -> None:
    op.execute(
        "ALTER TABLE users ADD COLUMN role text NOT NULL DEFAULT 'user' "
        "CHECK (role IN ('user','staff','moderator','admin'))"
    )
    op.execute("""CREATE TABLE storage_points (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        code text NOT NULL UNIQUE,
        campus text NOT NULL CHECK (campus IN ('dukat','ct','hotel','other')),
        title text NOT NULL,
        purpose text NOT NULL CHECK (purpose IN ('intake','storage','pickup','info')),
        categories text[] NOT NULL DEFAULT '{}',
        landmark text NOT NULL,
        hours text NOT NULL DEFAULT '',
        source text NOT NULL,
        verified_at date NOT NULL,
        active boolean NOT NULL DEFAULT true,
        confirmed_for_pilot boolean NOT NULL DEFAULT false,
        updated_at timestamptz NOT NULL DEFAULT now()
    )""")
    op.execute("""INSERT INTO storage_points
        (code, campus, title, purpose, categories, landmark, hours, source, verified_at, active, confirmed_for_pilot)
        VALUES
        ('dukat_coat', 'dukat', 'студенческая гардеробная (коробки из реестра)', 'pickup',
         ARRAY['shoes','clothes','bags','bottles','other'],
         'ул. гашека, 7/1, 1 этаж справа от лифтов', '',
         'инструкция над реестром цу и хендбук дуката', date '2026-12-25', true, false),
        ('dukat_reception', 'dukat', 'ресепшен дуката (ценности и документы)', 'intake',
         ARRAY['docs','keys','tech'],
         'ул. гашека, 7/1, стойка ресепшена (действующую стойку уточни в «маяке»)', '',
         'инструкция над реестром цу', date '2026-12-25', true, true),
        ('dukat_4f', 'dukat', 'комната потеряшек 4F (архивная точка)', 'storage',
         ARRAY['shoes','clothes','bags','bottles','other'],
         '4 этаж башни F, дверь слева от ресепшена (статус на февраль не подтверждён)', '',
         'хендбук и сообщения time до декабря 2026', date '2026-12-25', false, false),
        ('dukat_gym', 'dukat', 'администратор спортзала дуката', 'info',
         ARRAY['shoes','clothes','bags','bottles','other'],
         'спортзал дуката (после закрытия — проверь реестр и уточни в «маяке»; полотенца не хранятся)', '',
         'правила спортзала цу', date '2026-12-25', true, false),
        ('dukat_library', 'dukat', 'библиотека дуката (F301)', 'info',
         ARRAY['other'],
         'тихий зал F301, подоконник за мониторами (список книг l.cu.ru/booktime); по занятым местам — библиотекарь или library@cu.ru', '',
         'объявление библиотеки от 15.12.2026 и faq', date '2026-12-25', true, false),
        ('ct_reception', 'ct', 'ресепшен центрального телеграфа', 'intake',
         ARRAY['shoes','clothes','tech','docs','keys','bags','bottles','other'],
         'ул. тверская, 7, 1 этаж у каждого входа (укажи номер входа)', '',
         'хендбук цт и примеры возвратов в time', date '2026-12-25', true, true),
        ('hotel_reception', 'hotel', 'ресепшен кампус-отеля', 'pickup',
         ARRAY['shoes','clothes','tech','docs','keys','bags','bottles','other'],
         'прачечная — контейнеры у машин; общие зоны — сбор по понедельникам в багажное отделение, забрать через ресепшен за 7 дней со сбора; ключи и карты доступа — администрация', '',
         'кодекс кампус-отелей и объявление в time', date '2026-12-25', true, true)
    """)
    op.execute("""CREATE TABLE listing_movements (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        listing_id bigint NOT NULL REFERENCES listings ON DELETE CASCADE,
        point_code text REFERENCES storage_points(code),
        actor_id bigint NOT NULL REFERENCES user_accounts ON DELETE CASCADE,
        note text NOT NULL DEFAULT '',
        moved_at timestamptz NOT NULL DEFAULT now()
    )""")
    op.execute("""CREATE TABLE reports (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        reporter_id bigint NOT NULL REFERENCES user_accounts ON DELETE CASCADE,
        target_type text NOT NULL CHECK (target_type IN ('listing','message','claim','conversation','user')),
        listing_id bigint REFERENCES listings ON DELETE SET NULL,
        conversation_id bigint REFERENCES conversations ON DELETE SET NULL,
        message_id bigint REFERENCES messages ON DELETE SET NULL,
        claim_id bigint REFERENCES claims ON DELETE SET NULL,
        target_account_id bigint REFERENCES user_accounts ON DELETE SET NULL,
        reason text NOT NULL CHECK (reason IN ('spam','personal_data','fake','wrong_place','fraud','abuse','dispute')),
        details text NOT NULL DEFAULT '' CHECK (length(details) <= 300),
        status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','resolved','dismissed')),
        created_at timestamptz NOT NULL DEFAULT now(),
        resolved_at timestamptz
    )""")
    op.execute("CREATE INDEX reports_open ON reports (id) WHERE status='open'")
    op.execute("""CREATE TABLE moderation_log (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        report_id bigint REFERENCES reports ON DELETE SET NULL,
        moderator_id bigint NOT NULL REFERENCES user_accounts ON DELETE CASCADE,
        action text NOT NULL CHECK (action IN (
            'hide_listing','restore_listing','hide_photo','request_fix',
            'block_user','unblock_user','dismiss','merge_duplicate',
            'keep_separate','update_point','set_role'
        )),
        target_id bigint,
        note text NOT NULL DEFAULT '',
        created_at timestamptz NOT NULL DEFAULT now()
    )""")
    op.execute("""CREATE TABLE duplicate_candidates (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        primary_id bigint NOT NULL REFERENCES listings ON DELETE CASCADE,
        duplicate_id bigint NOT NULL REFERENCES listings ON DELETE CASCADE,
        status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','merged','separate')),
        created_at timestamptz NOT NULL DEFAULT now(),
        resolved_at timestamptz,
        CHECK (primary_id <> duplicate_id),
        UNIQUE (primary_id, duplicate_id)
    )""")


def downgrade() -> None:
    op.drop_table("duplicate_candidates")
    op.drop_table("moderation_log")
    op.drop_index("reports_open", table_name="reports")
    op.drop_table("reports")
    op.drop_table("listing_movements")
    op.drop_table("storage_points")
    op.drop_column("users", "role")
