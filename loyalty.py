import hashlib
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from card_design import DEFAULT_BACKGROUND, DEFAULT_STAMP_COLOR

QR_PREFIX = "sogra:loyalty:"
PROGRAM_CODE_PATTERN = r"[A-Za-z0-9_-]{24}"
MEMBER_QR_PREFIX = "sogra:member:"
REWARD_QR_PREFIX = "sogra:reward:"
DEMO_QR = QR_PREFIX + "demo"
DEFAULT_STAMP_GOAL = 10
MAX_STAMP_GOAL = 20
SHOP_TIMEZONE = ZoneInfo("Europe/Paris")
STAMPS_CLOSED = "coalesce(program.stamp_ends_on < :today, 0)"
REWARDS_CLOSED = "coalesce(program.reward_ends_on < :today, 0)"
ENROLLMENT_CLOSED = f"(program.enrollment_closed OR coalesce(program.signup_ends_on < :today, 0) OR {STAMPS_CLOSED})"
OFFER_STATUS_FIELDS = f"{ENROLLMENT_CLOSED} AS enrollment_closed, {STAMPS_CLOSED} AS stamps_closed, {REWARDS_CLOSED} AS rewards_closed"
DEADLINE_FIELDS = "program.signup_ends_on, program.stamp_ends_on, program.reward_ends_on"
OFFER_DATE_KEYS = ("signup_ends_on", "stamp_ends_on", "reward_ends_on")
OFFER_TERMS_LOCKED = "EXISTS (SELECT 1 FROM loyalty_cards AS card WHERE card.program_slug = program.slug)"
OFFER_TERMS_LOCKED_MESSAGE = "A customer has joined this offer. Create a new card to change the stamp goal or reward."
DEMO_CARD = {"id": "demo", "name": "SOGRA Demo", "wallet_url": None, "stamps": 0,
             "stamp_goal": DEFAULT_STAMP_GOAL, "reward": "A free coffee"}
DESIGN_FIELDS = "design.background, design.stamp_color, design.logo_version, design.banner_version"
CARD_DESIGN_FIELDS = ", ".join(
    f"CASE WHEN card.archived_at IS NULL THEN design.{field} ELSE archived_design.{field} END AS {field}"
    for field in ("background", "stamp_color", "logo_version", "banner_version")
)
CARD_FIELDS = f"""card.id, card.archived_at, card.archive_reason, prize.code AS reward_code, program.code AS program_code,
    {DEADLINE_FIELDS}, program.relaunched_from IS NOT NULL AS relaunched,
    {CARD_DESIGN_FIELDS},
    coalesce(prize.card_name, card.archived_name, program.name) AS name,
    coalesce(prize.stamp_goal, program.stamp_goal) AS stamp_goal,
    coalesce(prize.reward, program.reward) AS reward,
    coalesce(prize.stamp_goal, min(program.stamp_goal, (
        SELECT count(*) FROM loyalty_stamps AS stamp WHERE stamp.card_id = card.id
    ))) AS stamps"""
CARD_TABLES = """
    FROM loyalty_cards AS card
    JOIN loyalty_programs AS program ON program.slug = card.program_slug
    LEFT JOIN loyalty_rewards AS prize ON prize.card_id = card.id
    LEFT JOIN loyalty_card_designs AS design ON design.program_slug = program.slug
    LEFT JOIN archived_card_designs AS archived_design ON archived_design.card_id = card.id
"""
CARDS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS loyalty_cards (
        id TEXT PRIMARY KEY, user_id TEXT NOT NULL,
        program_slug TEXT NOT NULL REFERENCES loyalty_programs (slug),
        archived_at TEXT, archive_reason TEXT, archived_name TEXT
    )
"""
STAMPS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS loyalty_stamps (
        card_id TEXT NOT NULL REFERENCES loyalty_cards (id),
        scan_id TEXT NOT NULL,
        stamped_at TEXT,
        PRIMARY KEY (card_id, scan_id)
    )
"""
REWARDS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS loyalty_rewards (
        card_id TEXT PRIMARY KEY REFERENCES loyalty_cards (id),
        code TEXT NOT NULL UNIQUE,
        card_name TEXT NOT NULL,
        reward TEXT NOT NULL,
        stamp_goal INTEGER NOT NULL,
        earned_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))
    )
"""
CARD_INDEXES = (
    """CREATE UNIQUE INDEX IF NOT EXISTS one_active_card_per_program
       ON loyalty_cards (user_id, program_slug) WHERE archived_at IS NULL""",
    """CREATE INDEX IF NOT EXISTS archived_cards_by_program
       ON loyalty_cards (program_slug, archived_at) WHERE archived_at IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS loyalty_cards_by_program ON loyalty_cards (program_slug, user_id)""",
)
MERCHANT_PROGRAMS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS merchant_programs (
        owner_user_id TEXT NOT NULL,
        program_slug TEXT PRIMARY KEY NOT NULL REFERENCES loyalty_programs (slug),
        shop_qr INTEGER NOT NULL DEFAULT 0 CHECK (shop_qr IN (0, 1))
    );
"""
MERCHANT_ESTABLISHMENTS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS merchant_establishments (
        owner_user_id TEXT PRIMARY KEY,
        siret TEXT NOT NULL,
        contact_email TEXT,
        registry_details TEXT
    );
"""


class AccountTypeMismatch(ValueError):
    def __init__(self, account_type):
        if account_type == "pro":
            message = "This email belongs to a Pro account. Use a different email for your customer account."
        else:
            message = "This email belongs to a customer account. Use a different email for your Pro account."
        super().__init__(message)


class OfferDeadlineError(ValueError):
    def __init__(self, field, message):
        super().__init__(message)
        self.field = field


class OfferClosedError(ValueError):
    pass


CARD_DESIGNS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS loyalty_card_designs (
        program_slug TEXT PRIMARY KEY REFERENCES loyalty_programs (slug),
        background TEXT NOT NULL, stamp_color TEXT NOT NULL,
        logo BLOB, logo_version TEXT, banner BLOB, banner_version TEXT
    );
"""

GOOGLE_WALLET_SCHEMA = """
    CREATE TABLE IF NOT EXISTS google_wallet_passes (
        user_id TEXT NOT NULL,
        program_slug TEXT NOT NULL REFERENCES loyalty_programs (slug),
        revision INTEGER NOT NULL DEFAULT 1,
        synced_revision INTEGER NOT NULL DEFAULT 0,
        sync_until REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, program_slug)
    );
    CREATE INDEX IF NOT EXISTS google_wallet_passes_by_program ON google_wallet_passes (program_slug);
"""

OFFER_NOTICES_SCHEMA = """
    CREATE TABLE IF NOT EXISTS offer_notices (
        user_id TEXT NOT NULL,
        program_slug TEXT NOT NULL REFERENCES loyalty_programs (slug) ON DELETE CASCADE,
        kind TEXT NOT NULL,
        schedule TEXT NOT NULL,
        locked_until REAL NOT NULL DEFAULT 0,
        completed_at TEXT,
        PRIMARY KEY (user_id, program_slug, kind, schedule)
    );
"""


@contextmanager
def database(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=30)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(f"""
            CREATE TABLE IF NOT EXISTS loyalty_programs (
                slug TEXT PRIMARY KEY, name TEXT NOT NULL, code TEXT NOT NULL UNIQUE,
                stamp_goal INTEGER NOT NULL DEFAULT {DEFAULT_STAMP_GOAL} CHECK (stamp_goal BETWEEN 1 AND {MAX_STAMP_GOAL}),
                reward TEXT NOT NULL DEFAULT '', enrollment_closed INTEGER NOT NULL DEFAULT 0,
                signup_ends_on TEXT, stamp_ends_on TEXT, reward_ends_on TEXT,
                relaunched_from TEXT REFERENCES loyalty_programs (slug)
            );
            {CARDS_SCHEMA};
            {MERCHANT_PROGRAMS_SCHEMA}
            CREATE TABLE IF NOT EXISTS customer_accounts (user_id TEXT PRIMARY KEY);
            {STAMPS_SCHEMA};
        """ + MERCHANT_ESTABLISHMENTS_SCHEMA + CARD_DESIGNS_SCHEMA + GOOGLE_WALLET_SCHEMA)
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(loyalty_programs)")}
        if not {"stamp_goal", "reward", "enrollment_closed", "relaunched_from", *OFFER_DATE_KEYS}.issubset(columns):
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                columns = {row["name"] for row in connection.execute("PRAGMA table_info(loyalty_programs)")}
                if "stamp_goal" not in columns:
                    connection.execute(f"""
                        ALTER TABLE loyalty_programs ADD COLUMN stamp_goal INTEGER NOT NULL DEFAULT {DEFAULT_STAMP_GOAL}
                        CHECK (stamp_goal BETWEEN 1 AND {MAX_STAMP_GOAL})
                    """)
                if "reward" not in columns:
                    connection.execute("ALTER TABLE loyalty_programs ADD COLUMN reward TEXT NOT NULL DEFAULT ''")
                if "enrollment_closed" not in columns:
                    connection.execute("ALTER TABLE loyalty_programs ADD COLUMN enrollment_closed INTEGER NOT NULL DEFAULT 0")
                for field in OFFER_DATE_KEYS:
                    if field not in columns:
                        connection.execute(f"ALTER TABLE loyalty_programs ADD COLUMN {field} TEXT")
                if "relaunched_from" not in columns:
                    connection.execute("ALTER TABLE loyalty_programs ADD COLUMN relaunched_from TEXT REFERENCES loyalty_programs (slug)")
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(merchant_establishments)")}
        if "registry_details" not in columns:
            migrate_merchant_establishments(connection)
        if "shop_qr" not in {row["name"] for row in connection.execute("PRAGMA table_info(merchant_programs)")}:
            migrate_merchant_programs(connection)
        connection.execute("CREATE INDEX IF NOT EXISTS merchant_programs_by_owner ON merchant_programs (owner_user_id)")
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS one_shop_qr_per_merchant ON merchant_programs (owner_user_id) WHERE shop_qr = 1
        """)
        card_columns = {row["name"] for row in connection.execute("PRAGMA table_info(loyalty_cards)")}
        if "archived_at" not in card_columns:
            migrate_card_cycles(connection)
        if not {"archive_reason", "archived_name"}.issubset(card_columns):
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                card_columns = {row["name"] for row in connection.execute("PRAGMA table_info(loyalty_cards)")}
                for field in ("archive_reason", "archived_name"):
                    if field not in card_columns:
                        connection.execute(f"ALTER TABLE loyalty_cards ADD COLUMN {field} TEXT")
        if "stamped_at" not in {row["name"] for row in connection.execute("PRAGMA table_info(loyalty_stamps)")}:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                if "stamped_at" not in {row["name"] for row in connection.execute("PRAGMA table_info(loyalty_stamps)")}:
                    connection.execute("ALTER TABLE loyalty_stamps ADD COLUMN stamped_at TEXT")
        connection.execute(REWARDS_SCHEMA)
        connection.execute(OFFER_NOTICES_SCHEMA)
        for index in CARD_INDEXES:
            connection.execute(index)
        if not archive_designs_initialized(connection):
            migrate_archive_designs(connection)
        with connection:
            yield connection


def archive_designs_initialized(connection):
    return connection.execute("""
        SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'archived_card_designs'
    """).fetchone() is not None


def migrate_archive_designs(connection):
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        if archive_designs_initialized(connection):
            return
        connection.execute("""
            CREATE TABLE archived_card_artwork (version TEXT PRIMARY KEY, image BLOB NOT NULL)
        """)
        connection.execute("""
            CREATE TABLE archived_card_designs (
                card_id TEXT PRIMARY KEY REFERENCES loyalty_cards (id) ON DELETE CASCADE,
                background TEXT NOT NULL, stamp_color TEXT NOT NULL,
                logo_version TEXT REFERENCES archived_card_artwork (version),
                banner_version TEXT REFERENCES archived_card_artwork (version)
            )
        """)
        snapshot_card_designs(connection)


def snapshot_card_designs(connection, card_id=None):
    selection = "card.id = ?" if card_id else "card.archived_at IS NOT NULL"
    params = (card_id,) if card_id else ()
    for kind in ("logo", "banner"):
        connection.execute(f"""
            INSERT OR IGNORE INTO archived_card_artwork (version, image)
            SELECT design.{kind}_version, design.{kind}
            FROM loyalty_card_designs AS design
            WHERE design.{kind}_version IS NOT NULL AND design.program_slug IN (
                SELECT card.program_slug FROM loyalty_cards AS card WHERE {selection}
            )
        """, params)
    connection.execute(f"""
        INSERT INTO archived_card_designs (card_id, background, stamp_color, logo_version, banner_version)
        SELECT card.id, coalesce(design.background, ?), coalesce(design.stamp_color, ?),
               design.logo_version, design.banner_version
        FROM loyalty_cards AS card
        LEFT JOIN loyalty_card_designs AS design ON design.program_slug = card.program_slug
        WHERE {selection}
    """, (DEFAULT_BACKGROUND, DEFAULT_STAMP_COLOR, *params))


def archive_ended_cards(connection, today, *, user_id=None, card_id=None, merchant_id=None, program_slug=None):
    filters = {"card.user_id": user_id, "card.id": card_id, "program.slug": program_slug,
               "merchant.owner_user_id": merchant_id}
    constraints = [f"AND {field} = ?" for field, value in filters.items() if value is not None]
    params = (today, *(value for value in filters.values() if value is not None))
    candidates = f"""
        SELECT card.id, program.name,
               CASE WHEN prize.card_id IS NULL THEN program.stamp_ends_on ELSE program.reward_ends_on END AS deadline
        FROM loyalty_cards AS card JOIN loyalty_programs AS program ON program.slug = card.program_slug
        LEFT JOIN loyalty_rewards AS prize ON prize.card_id = card.id
        LEFT JOIN merchant_programs AS merchant ON merchant.program_slug = program.slug
        WHERE card.archived_at IS NULL
          AND deadline < ?
          {" ".join(constraints)}
    """
    if not connection.in_transaction:
        if not connection.execute(candidates + " LIMIT 1", params).fetchone():
            return 0
        connection.execute("BEGIN IMMEDIATE")
    expired = connection.execute(candidates, params).fetchall()
    for card in expired:
        end = date.fromisoformat(card["deadline"]) + timedelta(days=1)
        archived_at = datetime.combine(end, datetime.min.time(), SHOP_TIMEZONE).astimezone(timezone.utc)
        connection.execute("""
            UPDATE loyalty_cards SET archived_at = ?, archive_reason = 'expired', archived_name = ? WHERE id = ?
        """, (archived_at.isoformat(timespec="seconds"), card["name"], card["id"]))
        snapshot_card_designs(connection, card["id"])
        queue_google_wallet_card(connection, card["id"])
    return len(expired)


def archive_expired_cards(path):
    with database(path) as connection:
        return archive_ended_cards(connection, shop_today())


def migrate_card_cycles(connection):
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        if "archived_at" in {row["name"] for row in connection.execute("PRAGMA table_info(loyalty_cards)")}:
            return
        # Preserve card IDs and every recorded stamp while replacing the old unique constraint.
        connection.execute("ALTER TABLE loyalty_stamps RENAME TO old_loyalty_stamps")
        connection.execute("ALTER TABLE loyalty_cards RENAME TO old_loyalty_cards")
        connection.execute(CARDS_SCHEMA)
        connection.execute(STAMPS_SCHEMA)
        connection.execute(REWARDS_SCHEMA)
        for index in CARD_INDEXES:
            connection.execute(index)
        connection.execute("""
            INSERT INTO loyalty_cards (id, user_id, program_slug)
            SELECT id, user_id, program_slug FROM old_loyalty_cards
        """)
        connection.execute("""
            INSERT INTO loyalty_stamps (card_id, scan_id)
            SELECT card_id, scan_id FROM old_loyalty_stamps
        """)
        grant_earned_rewards(connection)
        connection.execute("DROP TABLE old_loyalty_stamps")
        connection.execute("DROP TABLE old_loyalty_cards")


def migrate_merchant_establishments(connection):
    # Existing SIRETs used to require a program. Store them before QR creation now.
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        if not connection.execute("PRAGMA foreign_key_list(merchant_establishments)").fetchone():
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(merchant_establishments)")}
            if "contact_email" not in columns:
                connection.execute("ALTER TABLE merchant_establishments ADD COLUMN contact_email TEXT")
            if "registry_details" not in columns:
                connection.execute("ALTER TABLE merchant_establishments ADD COLUMN registry_details TEXT")
            return
        connection.execute("ALTER TABLE merchant_establishments RENAME TO legacy_merchant_establishments")
        connection.execute(MERCHANT_ESTABLISHMENTS_SCHEMA)
        connection.execute("""
            INSERT INTO merchant_establishments (owner_user_id, siret)
            SELECT owner_user_id, siret FROM legacy_merchant_establishments
        """)
        connection.execute("DROP TABLE legacy_merchant_establishments")


def migrate_merchant_programs(connection):
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        if "shop_qr" in {row["name"] for row in connection.execute("PRAGMA table_info(merchant_programs)")}:
            return
        connection.execute("ALTER TABLE merchant_programs RENAME TO single_merchant_programs")
        connection.execute(MERCHANT_PROGRAMS_SCHEMA)
        connection.execute("""
            INSERT INTO merchant_programs (owner_user_id, program_slug, shop_qr)
            SELECT owner_user_id, program_slug, 1 FROM single_merchant_programs
        """)
        connection.execute("DROP TABLE single_merchant_programs")


def program_qr(path, slug, name):
    with database(path) as connection:
        connection.execute("""
            INSERT INTO loyalty_programs (slug, name, code) VALUES (?, ?, ?)
            ON CONFLICT (slug) DO UPDATE SET name = excluded.name
        """, (slug, name, secrets.token_urlsafe(18)))
        connection.execute("UPDATE google_wallet_passes SET revision = revision + 1 WHERE program_slug = ?", (slug,))
        program = connection.execute(
            "SELECT code FROM loyalty_programs WHERE slug = ?", (slug,),
        ).fetchone()
    return QR_PREFIX + program["code"]


def shop_today():
    return datetime.now(SHOP_TIMEZONE).date().isoformat()


def validate_offer_dates(dates, existing, today):
    for field in OFFER_DATE_KEYS:
        value = dates[field]
        if value:
            try:
                parsed = date.fromisoformat(value)
                if parsed.isoformat() != value or not 2000 <= parsed.year < 9999:
                    raise ValueError
            except ValueError:
                raise OfferDeadlineError(field, "Choose a valid date.") from None
        if field == "signup_ends_on":
            continue
        previous = existing[field] if existing else None
        if previous == value:
            continue
        if previous and previous < today:
            raise OfferDeadlineError(field, "This deadline has passed. Create a new card for a new offer.")
        if value and value < today:
            raise OfferDeadlineError(field, "Choose today or a later date.")
    signup, stamps, reward = (dates[field] for field in OFFER_DATE_KEYS)
    if stamps and not reward:
        raise OfferDeadlineError("reward_ends_on", "Choose a last day to claim earned rewards.")
    if reward and not stamps:
        raise OfferDeadlineError("stamp_ends_on", "Choose a last day to collect stamps first.")
    if stamps and reward <= stamps:
        raise OfferDeadlineError("reward_ends_on", "Allow time to claim rewards after the last day to collect stamps.")
    if signup and stamps and signup > stamps:
        raise OfferDeadlineError("signup_ends_on", "Sign-ups must end by the last day to collect stamps.")


def merchant_program(path, owner_user_id, code=None):
    with database(path) as connection:
        row = connection.execute(f"""
            SELECT program.name, program.code, program.stamp_goal, program.reward, {DEADLINE_FIELDS},
                   {DESIGN_FIELDS}, {OFFER_TERMS_LOCKED} AS terms_locked, {OFFER_STATUS_FIELDS}
            FROM merchant_programs AS merchant
            JOIN loyalty_programs AS program ON program.slug = merchant.program_slug
            LEFT JOIN loyalty_card_designs AS design ON design.program_slug = program.slug
            WHERE merchant.owner_user_id = :owner AND (program.code = :code OR (:code IS NULL AND merchant.shop_qr = 1))
        """, {"owner": owner_user_id, "code": code, "today": shop_today()}).fetchone()
        return dict(row) if row else None


def merchant_offers(path, owner_user_id):
    with database(path) as connection:
        return [dict(row) for row in connection.execute(f"""
            SELECT program.name, program.code, program.stamp_goal, program.reward, {DEADLINE_FIELDS},
                   {OFFER_STATUS_FIELDS},
                   {DESIGN_FIELDS}
            FROM merchant_programs AS merchant JOIN loyalty_programs AS program ON program.slug = merchant.program_slug
            LEFT JOIN loyalty_card_designs AS design ON design.program_slug = program.slug
            WHERE merchant.owner_user_id = :owner
            ORDER BY enrollment_closed, program.name COLLATE NOCASE, program.code
        """, {"owner": owner_user_id, "today": shop_today()})]


def merchant_profile(path, owner_user_id):
    with database(path) as connection:
        row = connection.execute(
            "SELECT siret, contact_email, registry_details FROM merchant_establishments WHERE owner_user_id = ?",
            (owner_user_id,),
        ).fetchone()
    if row is None:
        return None
    return {"siret": row["siret"], "email": row["contact_email"],
            "establishment": json.loads(row["registry_details"]) if row["registry_details"] else None}


def _account_type(connection, user_id):
    return connection.execute("""
        SELECT CASE
            WHEN EXISTS (SELECT 1 FROM merchant_establishments WHERE owner_user_id = :user_id)
              OR EXISTS (SELECT 1 FROM merchant_programs WHERE owner_user_id = :user_id) THEN 'pro'
            WHEN EXISTS (SELECT 1 FROM customer_accounts WHERE user_id = :user_id)
              OR EXISTS (SELECT 1 FROM loyalty_cards WHERE user_id = :user_id) THEN 'customer'
        END
    """, {"user_id": user_id}).fetchone()[0]


def account_type(path, user_id):
    with database(path) as connection:
        return _account_type(connection, user_id)


def register_customer(path, user_id):
    with database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if _account_type(connection, user_id) == "pro":
            raise AccountTypeMismatch("pro")
        connection.execute("INSERT OR IGNORE INTO customer_accounts (user_id) VALUES (?)", (user_id,))


def save_merchant_profile(path, owner_user_id, email, establishment):
    with database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if _account_type(connection, owner_user_id) == "customer":
            raise AccountTypeMismatch("customer")
        connection.execute("""
            INSERT INTO merchant_establishments (owner_user_id, siret, contact_email, registry_details)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (owner_user_id) DO UPDATE SET
                contact_email = excluded.contact_email, registry_details = excluded.registry_details
            WHERE merchant_establishments.siret = excluded.siret AND merchant_establishments.contact_email IS NULL
        """, (owner_user_id, establishment["siret"], email, json.dumps(establishment, ensure_ascii=False)))


def update_merchant_email(path, owner_user_id, previous_email, confirmed_email):
    with database(path) as connection:
        connection.execute("""
            UPDATE merchant_establishments SET contact_email = ?
            WHERE owner_user_id = ? AND contact_email = ?
        """, (confirmed_email, owner_user_id, previous_email))


def save_merchant_program(path, owner_user_id, name, stamp_goal, reward, *, design=None, images=None,
                          code=None, new=False, copy_code=None, signup_ends_on=None, stamp_ends_on=None, reward_ends_on=None):
    with database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        today = shop_today()
        source = None
        if copy_code:
            source = connection.execute(f"""
                SELECT program.slug FROM merchant_programs AS merchant JOIN loyalty_programs AS program ON program.slug = merchant.program_slug
                WHERE merchant.owner_user_id = :owner AND program.code = :code AND {ENROLLMENT_CLOSED}
            """, {"owner": owner_user_id, "code": copy_code, "today": today}).fetchone()
            if source is None or code is not None:
                return None
        existing = None if new or source else connection.execute(f"""
            SELECT program.slug, program.code, program.stamp_goal, program.reward, {DEADLINE_FIELDS},
                   {OFFER_TERMS_LOCKED} AS terms_locked, {ENROLLMENT_CLOSED} AS enrollment_closed
            FROM merchant_programs AS merchant JOIN loyalty_programs AS program ON program.slug = merchant.program_slug
            WHERE merchant.owner_user_id = :owner AND (program.code = :code OR (:code IS NULL AND merchant.shop_qr = 1))
        """, {"owner": owner_user_id, "code": code, "today": today}).fetchone()
        if existing and existing["enrollment_closed"]:
            raise OfferClosedError("This card is closed. Reactivate it to prepare a new offer.")
        dates = dict(zip(OFFER_DATE_KEYS, (signup_ends_on, stamp_ends_on, reward_ends_on)))
        validate_offer_dates(dates, existing, today)
        if existing is None:
            if code is not None:
                return None
            slug = "pro-" + uuid4().hex
            code = secrets.token_urlsafe(18)
            connection.execute(
                """INSERT INTO loyalty_programs (slug, name, code, stamp_goal, reward, signup_ends_on,
                   stamp_ends_on, reward_ends_on, relaunched_from) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (slug, name, code, stamp_goal, reward, *dates.values(), source["slug"] if source else None),
            )
            connection.execute("""
                INSERT INTO merchant_programs (owner_user_id, program_slug, shop_qr)
                VALUES (:owner, :slug, NOT EXISTS (SELECT 1 FROM merchant_programs WHERE owner_user_id = :owner))
            """, {"owner": owner_user_id, "slug": slug})
            if source:
                connection.execute("""
                    INSERT INTO loyalty_card_designs (program_slug, background, stamp_color, logo, logo_version, banner, banner_version)
                    SELECT ?, background, stamp_color, logo, logo_version, banner, banner_version
                    FROM loyalty_card_designs WHERE program_slug = ?
                """, (slug, source["slug"]))
        else:
            slug, code = existing["slug"], existing["code"]
            if existing["terms_locked"] and (stamp_goal, reward) != (existing["stamp_goal"], existing["reward"]):
                raise ValueError(OFFER_TERMS_LOCKED_MESSAGE)
            archive_ended_cards(connection, today, program_slug=slug)
            connection.execute("""
                UPDATE loyalty_programs SET name = ?, stamp_goal = ?, reward = ?,
                    signup_ends_on = ?, stamp_ends_on = ?, reward_ends_on = ? WHERE slug = ?
            """, (name, stamp_goal, reward, *dates.values(), slug))
            grant_earned_rewards(connection, slug)
        if design or images:
            connection.execute("""
                INSERT INTO loyalty_card_designs (program_slug, background, stamp_color)
                VALUES (?, ?, ?)
                ON CONFLICT (program_slug) DO UPDATE SET
                    background = coalesce(?, background), stamp_color = coalesce(?, stamp_color)
            """, (slug, (design or {}).get("background", DEFAULT_BACKGROUND),
                  (design or {}).get("stamp_color", DEFAULT_STAMP_COLOR),
                  (design or {}).get("background"), (design or {}).get("stamp_color")))
            for kind in ("logo", "banner"):
                if images and kind in images:
                    image = images[kind]
                    version = hashlib.sha256(image).hexdigest()[:20] if image else None
                    connection.execute(f"""
                        UPDATE loyalty_card_designs SET {kind} = ?, {kind}_version = ? WHERE program_slug = ?
                    """, (image, version, slug))
        connection.execute("UPDATE google_wallet_passes SET revision = revision + 1 WHERE program_slug = ?", (slug,))
        return code


def close_offer(path, owner_user_id, code):
    with database(path) as connection:
        return connection.execute("""
            UPDATE loyalty_programs SET enrollment_closed = 1
            WHERE code = ? AND slug IN (SELECT program_slug FROM merchant_programs WHERE owner_user_id = ?)
        """, (code, owner_user_id)).rowcount == 1


def program_artwork(path, code):
    with database(path) as connection:
        row = connection.execute("""
            SELECT design.logo, design.logo_version, design.banner, design.banner_version
            FROM loyalty_card_designs AS design
            JOIN loyalty_programs AS program ON program.slug = design.program_slug
            WHERE program.code = ?
        """, (code,)).fetchone()
    return dict(row) if row else {}


def archived_card_artwork(path, user_id, card_id, kind, version):
    with database(path) as connection:
        row = connection.execute("""
            SELECT artwork.image
            FROM loyalty_cards AS card
            JOIN archived_card_designs AS design ON design.card_id = card.id
            JOIN archived_card_artwork AS artwork ON artwork.version = CASE ?
                WHEN 'logo' THEN design.logo_version WHEN 'banner' THEN design.banner_version END
            WHERE card.user_id = ? AND card.id = ? AND card.archived_at IS NOT NULL AND artwork.version = ?
        """, (kind, user_id, card_id, version)).fetchone()
    return row["image"] if row else None


def grant_earned_rewards(connection, program_slug=None):
    # Legacy cards that reached the target may still need a reward record.
    # A completed card keeps the reward promised at the time it qualified.
    connection.execute("""
        INSERT INTO loyalty_rewards (card_id, code, card_name, reward, stamp_goal)
        SELECT card.id, lower(hex(randomblob(16))), program.name, program.reward, program.stamp_goal
        FROM loyalty_cards AS card JOIN loyalty_programs AS program ON program.slug = card.program_slug
        WHERE card.archived_at IS NULL AND (? IS NULL OR card.program_slug = ?)
          AND NOT EXISTS (SELECT 1 FROM loyalty_rewards WHERE card_id = card.id)
          AND (SELECT count(*) FROM loyalty_stamps WHERE card_id = card.id) >= program.stamp_goal
    """, (program_slug, program_slug))


def public_program(path, code):
    if not re.fullmatch(PROGRAM_CODE_PATTERN, code):
        return None
    with database(path) as connection:
        row = connection.execute(f"""
            SELECT program.name, program.code, program.stamp_goal, program.reward, {DEADLINE_FIELDS},
                   {ENROLLMENT_CLOSED} AS enrollment_closed, program.relaunched_from IS NOT NULL AS relaunched,
                   merchant.program_slug IS NOT NULL AS merchant_offer
            FROM loyalty_programs AS program
            LEFT JOIN merchant_programs AS merchant ON merchant.program_slug = program.slug
            WHERE program.code = :code
        """, {"code": code, "today": shop_today()}).fetchone()
        return dict(row) if row else None


def counter_shop(path, code, user_id=None):
    if not re.fullmatch(PROGRAM_CODE_PATTERN, code):
        return None
    with database(path) as connection:
        shop = connection.execute("""
            SELECT owner.owner_user_id, program.name, establishment.registry_details
            FROM loyalty_programs AS program
            JOIN merchant_programs AS owner ON owner.program_slug = program.slug
            LEFT JOIN merchant_establishments AS establishment USING (owner_user_id)
            WHERE program.code = ? AND owner.shop_qr = 1
        """, (code,)).fetchone()
        if shop is None:
            return None
        today = shop_today()
        if user_id:
            archive_ended_cards(connection, today, user_id=user_id, merchant_id=shop["owner_user_id"])
        offers = connection.execute(f"""
            SELECT program.name, program.code, program.stamp_goal, program.reward, {DEADLINE_FIELDS},
                   {ENROLLMENT_CLOSED} AS enrollment_closed, {STAMPS_CLOSED} AS stamps_closed,
                   program.relaunched_from IS NOT NULL AS relaunched,
                   {DESIGN_FIELDS}, member.id IS NOT NULL AS enrolled
            FROM merchant_programs AS owner JOIN loyalty_programs AS program ON program.slug = owner.program_slug
            LEFT JOIN loyalty_card_designs AS design ON design.program_slug = program.slug
            LEFT JOIN loyalty_cards AS member ON member.program_slug = program.slug
                AND member.user_id = :user AND member.archived_at IS NULL
            WHERE owner.owner_user_id = :owner AND (NOT {ENROLLMENT_CLOSED} OR member.id IS NOT NULL)
            ORDER BY enrollment_closed, program.name COLLATE NOCASE, program.code
        """, {"user": user_id, "owner": shop["owner_user_id"], "today": today}).fetchall()
        details = json.loads(shop["registry_details"] or "{}")
        return {"name": details.get("trade_name") or details.get("name") or shop["name"],
                "offers": [dict(row) for row in offers]}


def has_active_card(path, user_id, code):
    with database(path) as connection:
        archive_ended_cards(connection, shop_today(), user_id=user_id)
        return connection.execute("""
            SELECT 1 FROM loyalty_cards AS card JOIN loyalty_programs AS program ON program.slug = card.program_slug
            WHERE card.user_id = ? AND program.code = ? AND card.archived_at IS NULL
        """, (user_id, code)).fetchone() is not None


def enroll(path, user_id, payload):
    if not re.fullmatch(re.escape(QR_PREFIX) + PROGRAM_CODE_PATTERN, payload):
        return None
    with database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        today = shop_today()
        program = connection.execute(f"""
            SELECT slug, {ENROLLMENT_CLOSED} AS enrollment_closed FROM loyalty_programs AS program WHERE code = :code
        """, {"code": payload[len(QR_PREFIX):], "today": today}).fetchone()
        if program is None:
            return None
        archive_ended_cards(connection, today, user_id=user_id, program_slug=program["slug"])
        added = not program["enrollment_closed"] and connection.execute("""
            INSERT INTO loyalty_cards (id, user_id, program_slug) VALUES (?, ?, ?)
            ON CONFLICT (user_id, program_slug) WHERE archived_at IS NULL DO NOTHING
        """, (uuid4().hex, user_id, program["slug"])).rowcount == 1
        card = connection.execute(f"""
            SELECT {CARD_FIELDS}
            {CARD_TABLES}
            WHERE card.user_id = ? AND card.program_slug = ? AND card.archived_at IS NULL
        """, (user_id, program["slug"])).fetchone()
        if added:
            queue_google_wallet_card(connection, card["id"])
    return {**card, "added": added, "enrollment_closed": program["enrollment_closed"]} if card else None


def stamp_member_card(path, merchant_id, payload, scan_id):
    if not re.fullmatch(re.escape(MEMBER_QR_PREFIX) + r"[0-9a-f]{32}", payload):
        return None
    with database(path) as connection:
        # Serialize writes so simultaneous scans cannot exceed the program's goal.
        connection.execute("BEGIN IMMEDIATE")
        card_id = payload[len(MEMBER_QR_PREFIX):]
        archive_ended_cards(connection, shop_today(), merchant_id=merchant_id, card_id=card_id)
        card = connection.execute(f"""
            SELECT {CARD_FIELDS}
            {CARD_TABLES}
            JOIN merchant_programs AS merchant ON merchant.program_slug = card.program_slug
            WHERE merchant.owner_user_id = ? AND card.id = ? AND (card.archived_at IS NULL OR card.archive_reason = 'expired')
        """, (merchant_id, card_id)).fetchone()
        if card is None:
            return None
        if card["archive_reason"] == "expired":
            return {"id": card["id"], "expired": True}
        added = card["stamps"] < card["stamp_goal"] and connection.execute("""
            INSERT INTO loyalty_stamps (card_id, scan_id, stamped_at) VALUES (?, ?, ?)
            ON CONFLICT (card_id, scan_id) DO NOTHING
        """, (card["id"], scan_id, datetime.now(timezone.utc).isoformat(timespec="seconds"))).rowcount == 1
        stamps = card["stamps"] + int(added)
        if added and stamps == card["stamp_goal"]:
            connection.execute("""
                INSERT INTO loyalty_rewards (card_id, code, card_name, reward, stamp_goal)
                VALUES (?, ?, ?, ?, ?)
            """, (card["id"], secrets.token_hex(16), card["name"], card["reward"], card["stamp_goal"]))
        if added:
            queue_google_wallet_card(connection, card["id"])
        return {**card, "stamps": stamps, "added": added}


def redeem_reward(path, merchant_id, payload):
    if not re.fullmatch(re.escape(REWARD_QR_PREFIX) + r"[0-9a-f]{32}", payload):
        return None
    with database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        today = shop_today()
        card = connection.execute(f"""
            SELECT card.id, card.user_id, card.program_slug, card.archived_at, card.archive_reason, prize.reward, prize.card_name,
                   {ENROLLMENT_CLOSED} AS enrollment_closed, {REWARDS_CLOSED} AS rewards_closed
            FROM loyalty_rewards AS prize
            JOIN loyalty_cards AS card ON card.id = prize.card_id
            JOIN merchant_programs AS merchant ON merchant.program_slug = card.program_slug
            JOIN loyalty_programs AS program ON program.slug = card.program_slug
            WHERE merchant.owner_user_id = :owner AND prize.code = :code
        """, {"owner": merchant_id, "code": payload[len(REWARD_QR_PREFIX):], "today": today}).fetchone()
        if card is None:
            return None
        result = {"reward": card["reward"], "card_name": card["card_name"], "card_id": card["id"]}
        if card["archive_reason"] == "expired":
            return {**result, "expired": True}
        if card["archived_at"]:
            return {**result, "redeemed": False, "recorded_at": card["archived_at"]}
        if card["rewards_closed"]:
            archive_ended_cards(connection, today, card_id=card["id"])
            return {**result, "expired": True}
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        connection.execute("UPDATE loyalty_cards SET archived_at = ?, archive_reason = 'redeemed' WHERE id = ?",
                           (now, card["id"]))
        snapshot_card_designs(connection, card["id"])
        if not card["enrollment_closed"]:
            connection.execute("""
                INSERT INTO loyalty_cards (id, user_id, program_slug) VALUES (?, ?, ?)
            """, (uuid4().hex, card["user_id"], card["program_slug"]))
        queue_google_wallet_card(connection, card["id"])
        return {**result, "redeemed": True, "recorded_at": now}


def cards_for(path, user_id):
    with database(path) as connection:
        today = shop_today()
        archive_ended_cards(connection, today, user_id=user_id)
        return [dict(row) for row in connection.execute(f"""
            SELECT {CARD_FIELDS}, {ENROLLMENT_CLOSED} AS enrollment_closed
            {CARD_TABLES}
            WHERE card.user_id = :user
            ORDER BY card.archived_at DESC, name COLLATE NOCASE, card.id
        """, {"user": user_id, "today": today})]


def owned_card(path, user_id, card_id):
    with database(path) as connection:
        today = shop_today()
        archive_ended_cards(connection, today, user_id=user_id)
        row = connection.execute(f"""
            SELECT {CARD_FIELDS}, {ENROLLMENT_CLOSED} AS enrollment_closed
            {CARD_TABLES}
            WHERE card.user_id = :user AND card.id = :card
        """, {"user": user_id, "card": card_id, "today": today}).fetchone()
        return dict(row) if row else None


def replacement_card(path, user_id, archived_id):
    with database(path) as connection:
        row = connection.execute(f"""
            SELECT {CARD_FIELDS}, {ENROLLMENT_CLOSED} AS enrollment_closed
            {CARD_TABLES}
            JOIN loyalty_cards AS previous ON previous.program_slug = card.program_slug
                AND previous.user_id = card.user_id
            WHERE card.user_id = :user AND previous.id = :archived AND card.archived_at IS NULL
        """, {"user": user_id, "archived": archived_id, "today": shop_today()}).fetchone()
        return dict(row) if row else None


def queue_google_wallet_card(connection, card_id):
    connection.execute("""
        UPDATE google_wallet_passes SET revision = revision + 1
        WHERE (user_id, program_slug) = (SELECT user_id, program_slug FROM loyalty_cards WHERE id = ?)
    """, (card_id,))


def track_google_wallet_card(path, user_id, card_id):
    # Keep one installed pass per membership, including after a reward starts a fresh cycle.
    with database(path) as connection:
        return connection.execute("""
            INSERT INTO google_wallet_passes (user_id, program_slug)
            SELECT user_id, program_slug FROM loyalty_cards
            WHERE id = ? AND user_id = ? AND archived_at IS NULL
            ON CONFLICT (user_id, program_slug) DO UPDATE SET revision = revision + 1
        """, (card_id, user_id)).rowcount == 1


LATEST_WALLET_CARD = """
    SELECT latest.id FROM loyalty_cards AS latest
    WHERE latest.user_id = wallet.user_id AND latest.program_slug = wallet.program_slug
    ORDER BY latest.archived_at IS NULL DESC, latest.archived_at DESC, latest.id LIMIT 1
"""


def pending_google_wallet_cards(path, limit):
    with database(path) as connection:
        return [row["id"] for row in connection.execute(f"""
            SELECT card.id
            FROM google_wallet_passes AS wallet
            JOIN loyalty_cards AS card ON card.id = ({LATEST_WALLET_CARD})
            WHERE wallet.synced_revision < wallet.revision AND wallet.sync_until <= ?
            ORDER BY wallet.sync_until, card.id LIMIT ?
        """, (time.time(), limit))]


def claim_google_wallet_card(path, card_id):
    with database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        now = time.time()
        card = connection.execute(f"""
            SELECT {CARD_FIELDS}, card.user_id, card.program_slug, program.name AS program_name, wallet.revision
            {CARD_TABLES}
            JOIN google_wallet_passes AS wallet ON wallet.user_id = card.user_id AND wallet.program_slug = card.program_slug
            JOIN loyalty_cards AS source ON source.user_id = card.user_id AND source.program_slug = card.program_slug
            WHERE source.id = ? AND card.id = ({LATEST_WALLET_CARD}) AND wallet.synced_revision < wallet.revision
                AND wallet.sync_until <= ?
        """, (card_id, now)).fetchone()
        if card is None:
            return None
        sync_until = now + 60
        connection.execute("""
            UPDATE google_wallet_passes SET sync_until = ? WHERE user_id = ? AND program_slug = ?
        """, (sync_until, card["user_id"], card["program_slug"]))
        return {**card, "sync_until": sync_until}


def finish_google_wallet_sync(path, card, *, synced):
    with database(path) as connection:
        connection.execute("""
            UPDATE google_wallet_passes SET synced_revision = coalesce(?, synced_revision), sync_until = ?
            WHERE user_id = ? AND program_slug = ? AND sync_until = ?
        """, (card["revision"] if synced else None, time.time(),
              card["user_id"], card["program_slug"], card["sync_until"]))


def rewards_given(path, merchant_id, start, end):
    with database(path) as connection:
        return [dict(row) for row in connection.execute("""
            SELECT program.code AS program_code, prize.card_name, prize.reward, card.archived_at AS recorded_at
            FROM merchant_programs AS merchant
            JOIN loyalty_programs AS program ON program.slug = merchant.program_slug
            JOIN loyalty_cards AS card ON card.program_slug = merchant.program_slug
            JOIN loyalty_rewards AS prize ON prize.card_id = card.id
            WHERE merchant.owner_user_id = ? AND card.archived_at >= ? AND card.archived_at < ?
              AND coalesce(card.archive_reason, 'redeemed') = 'redeemed'
            ORDER BY card.archived_at DESC, card.id
        """, (merchant_id, start, end))]


def stamp_activity(path, merchant_id, start, end):
    with database(path) as connection:
        return [dict(row) for row in connection.execute("""
            WITH program_cards AS (
                SELECT card.id, card.user_id, program.code AS program_code, program.name AS card_name
                FROM merchant_programs AS merchant
                JOIN loyalty_programs AS program ON program.slug = merchant.program_slug
                JOIN loyalty_cards AS card ON card.program_slug = merchant.program_slug
                WHERE merchant.owner_user_id = ?
            ), activity AS (
                SELECT card.user_id, card.program_code, card.card_name, stamp.stamped_at
                FROM program_cards AS card JOIN loyalty_stamps AS stamp ON stamp.card_id = card.id
                WHERE stamp.stamped_at >= ? AND stamp.stamped_at < ?
            ), first_activity AS (
                SELECT card.user_id, min(stamp.stamped_at) AS first_stamp
                FROM program_cards AS card JOIN loyalty_stamps AS stamp ON stamp.card_id = card.id
                WHERE card.user_id IN (SELECT user_id FROM activity)
                GROUP BY card.user_id
            )
            SELECT activity.user_id, activity.program_code, activity.card_name, activity.stamped_at, first_activity.first_stamp
            FROM activity JOIN first_activity USING (user_id)
            ORDER BY activity.stamped_at DESC, activity.user_id
        """, (merchant_id, start, end))]


def offer_balances(path, merchant_id, today):
    with database(path) as connection:
        archive_ended_cards(connection, today, merchant_id=merchant_id)
        rows = connection.execute(f"""
            WITH shop_cards AS (
                SELECT card.* FROM loyalty_cards AS card
                JOIN merchant_programs AS merchant ON merchant.program_slug = card.program_slug
                WHERE merchant.owner_user_id = :owner
            ), shop_total AS (
                SELECT count(DISTINCT user_id) AS shop_members FROM shop_cards
            ), memberships AS (
                SELECT card.program_slug, count(DISTINCT card.user_id) AS joined,
                       count(DISTINCT card.user_id) FILTER (WHERE card.archived_at IS NULL) AS holders,
                       count(*) FILTER (WHERE card.archived_at IS NULL AND prize.card_id IS NOT NULL) AS unclaimed,
                       count(*) FILTER (WHERE card.archived_at IS NULL AND prize.card_id IS NULL
                           AND EXISTS (SELECT 1 FROM loyalty_stamps AS stamp WHERE stamp.card_id = card.id)) AS in_progress,
                       max(card.archived_at) FILTER (WHERE prize.card_id IS NOT NULL
                           AND coalesce(card.archive_reason, 'redeemed') = 'redeemed') AS last_reward
                FROM shop_cards AS card LEFT JOIN loyalty_rewards AS prize ON prize.card_id = card.id
                GROUP BY card.program_slug
            ), latest_stamps AS (
                SELECT card.program_slug, max(stamp.stamped_at) AS last_stamp
                FROM shop_cards AS card JOIN loyalty_stamps AS stamp ON stamp.card_id = card.id
                GROUP BY card.program_slug
            )
            SELECT program.code, program.name, {DEADLINE_FIELDS}, {ENROLLMENT_CLOSED} AS enrollment_closed,
                   {STAMPS_CLOSED} AS stamps_closed, {REWARDS_CLOSED} AS rewards_closed,
                   shop_total.shop_members, coalesce(memberships.joined, 0) AS joined,
                   coalesce(memberships.holders, 0) AS holders, coalesce(memberships.unclaimed, 0) AS unclaimed,
                   coalesce(memberships.in_progress, 0) AS in_progress,
                   max(coalesce(latest_stamps.last_stamp, ''), coalesce(memberships.last_reward, '')) AS last_visit
            FROM merchant_programs AS merchant JOIN loyalty_programs AS program ON program.slug = merchant.program_slug
            CROSS JOIN shop_total
            LEFT JOIN memberships ON memberships.program_slug = program.slug
            LEFT JOIN latest_stamps ON latest_stamps.program_slug = program.slug
            WHERE merchant.owner_user_id = :owner
            ORDER BY rewards_closed, stamps_closed, enrollment_closed, holders DESC, program.name COLLATE NOCASE
        """, {"owner": merchant_id, "today": today})
        return [dict(row) for row in rows]


NOTICE_CANDIDATES = """
    SELECT card.user_id, program.slug AS program_slug, program.name, establishment.registry_details,
           program.stamp_ends_on, program.reward_ends_on,
           program.stamp_ends_on || '/' || program.reward_ends_on AS schedule,
           CASE WHEN prize.card_id IS NULL THEN 'stamp' ELSE 'reward' END AS kind,
           CASE WHEN prize.card_id IS NULL THEN program.stamp_ends_on ELSE program.reward_ends_on END AS deadline
    FROM loyalty_cards AS card JOIN loyalty_programs AS program ON program.slug = card.program_slug
    JOIN merchant_programs AS merchant ON merchant.program_slug = program.slug
    LEFT JOIN merchant_establishments AS establishment USING (owner_user_id)
    LEFT JOIN loyalty_rewards AS prize ON prize.card_id = card.id
    WHERE card.archived_at IS NULL AND program.stamp_ends_on IS NOT NULL AND program.reward_ends_on IS NOT NULL
"""


def claim_offer_notice(path):
    today = shop_today()
    through = (date.fromisoformat(today) + timedelta(days=7)).isoformat()
    with database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        now = time.time()
        notice = connection.execute(f"""
            WITH candidates AS ({NOTICE_CANDIDATES})
            SELECT candidate.* FROM candidates AS candidate
            LEFT JOIN offer_notices AS notice USING (user_id, program_slug, kind, schedule)
            WHERE candidate.deadline BETWEEN ? AND ? AND notice.completed_at IS NULL
              AND coalesce(notice.locked_until, 0) <= ?
            ORDER BY candidate.deadline, candidate.program_slug, candidate.user_id LIMIT 1
        """, (today, through, now)).fetchone()
        if notice is None:
            return None
        lease = now + 600
        notice = {**notice, "locked_until": lease}
        connection.execute("""
            INSERT INTO offer_notices (user_id, program_slug, kind, schedule, locked_until)
            VALUES (:user_id, :program_slug, :kind, :schedule, :locked_until)
            ON CONFLICT (user_id, program_slug, kind, schedule) DO UPDATE SET locked_until = excluded.locked_until
        """, notice)
        return notice


def offer_notice_is_current(path, notice):
    with database(path) as connection:
        return connection.execute(f"""
            WITH candidates AS ({NOTICE_CANDIDATES})
            SELECT 1 FROM candidates WHERE user_id = :user_id AND program_slug = :program_slug
              AND kind = :kind AND schedule = :schedule AND deadline >= :today
        """, {**notice, "today": shop_today()}).fetchone() is not None


def finish_offer_notice(path, notice):
    with database(path) as connection:
        connection.execute("""
            UPDATE offer_notices SET completed_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
            WHERE user_id = :user_id AND program_slug = :program_slug AND kind = :kind AND schedule = :schedule
              AND locked_until = :locked_until
        """, notice)
