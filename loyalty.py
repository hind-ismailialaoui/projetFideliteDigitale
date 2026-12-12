import hashlib
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from card_design import DEFAULT_BACKGROUND, DEFAULT_STAMP_COLOR

QR_PREFIX = "sogra:loyalty:"
PROGRAM_CODE_PATTERN = r"[A-Za-z0-9_-]{24}"
MEMBER_QR_PREFIX = "sogra:member:"
REWARD_QR_PREFIX = "sogra:reward:"
DEMO_QR = QR_PREFIX + "demo"
DEFAULT_STAMP_GOAL = 10
MAX_STAMP_GOAL = 20
DEMO_CARD = {"id": "demo", "name": "SOGRA Demo", "wallet_url": None, "stamps": 0,
             "stamp_goal": DEFAULT_STAMP_GOAL, "reward": "A free coffee"}
DESIGN_FIELDS = "design.background, design.stamp_color, design.logo_version, design.banner_version"
CARD_DESIGN_FIELDS = ", ".join(
    f"CASE WHEN card.archived_at IS NULL THEN design.{field} ELSE archived_design.{field} END AS {field}"
    for field in ("background", "stamp_color", "logo_version", "banner_version")
)
CARD_FIELDS = f"""card.id, card.archived_at, prize.code AS reward_code, program.code AS program_code,
    {CARD_DESIGN_FIELDS},
    coalesce(prize.card_name, program.name) AS name,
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
        archived_at TEXT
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
)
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
                reward TEXT NOT NULL DEFAULT ''
            );
            {CARDS_SCHEMA};
            CREATE TABLE IF NOT EXISTS merchant_programs (
                owner_user_id TEXT PRIMARY KEY,
                program_slug TEXT NOT NULL UNIQUE REFERENCES loyalty_programs (slug)
            );
            CREATE TABLE IF NOT EXISTS customer_accounts (user_id TEXT PRIMARY KEY);
            {STAMPS_SCHEMA};
        """ + MERCHANT_ESTABLISHMENTS_SCHEMA + CARD_DESIGNS_SCHEMA + GOOGLE_WALLET_SCHEMA)
        if "reward" not in {row["name"] for row in connection.execute("PRAGMA table_info(loyalty_programs)")}:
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
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(merchant_establishments)")}
        if "registry_details" not in columns:
            migrate_merchant_establishments(connection)
        if "archived_at" not in {row["name"] for row in connection.execute("PRAGMA table_info(loyalty_cards)")}:
            migrate_card_cycles(connection)
        if "stamped_at" not in {row["name"] for row in connection.execute("PRAGMA table_info(loyalty_stamps)")}:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                if "stamped_at" not in {row["name"] for row in connection.execute("PRAGMA table_info(loyalty_stamps)")}:
                    connection.execute("ALTER TABLE loyalty_stamps ADD COLUMN stamped_at TEXT")
        connection.execute(REWARDS_SCHEMA)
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


def merchant_program(path, owner_user_id):
    with database(path) as connection:
        row = connection.execute(f"""
            SELECT program.name, program.code, program.stamp_goal, program.reward, {DESIGN_FIELDS}
            FROM merchant_programs AS merchant
            JOIN loyalty_programs AS program ON program.slug = merchant.program_slug
            LEFT JOIN loyalty_card_designs AS design ON design.program_slug = program.slug
            WHERE merchant.owner_user_id = ?
        """, (owner_user_id,)).fetchone()
        return dict(row) if row else None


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


def save_merchant_program(path, owner_user_id, name, stamp_goal, reward, *, design=None, images=None):
    with database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            "SELECT program_slug FROM merchant_programs WHERE owner_user_id = ?", (owner_user_id,),
        ).fetchone()
        if existing is None:
            slug = "pro-" + uuid4().hex
            connection.execute(
                "INSERT INTO loyalty_programs (slug, name, code, stamp_goal, reward) VALUES (?, ?, ?, ?, ?)",
                (slug, name, secrets.token_urlsafe(18), stamp_goal, reward),
            )
            connection.execute(
                "INSERT INTO merchant_programs (owner_user_id, program_slug) VALUES (?, ?)",
                (owner_user_id, slug),
            )
        else:
            slug = existing["program_slug"]
            connection.execute("""
                UPDATE loyalty_programs SET name = ?, stamp_goal = ?, reward = ? WHERE slug = ?
            """, (name, stamp_goal, reward, slug))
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
    # Legacy cards and a lowered target can both qualify without a new scan.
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
        row = connection.execute(
            "SELECT name, code, stamp_goal, reward FROM loyalty_programs WHERE code = ?", (code,),
        ).fetchone()
        return dict(row) if row else None


def enroll(path, user_id, payload):
    if not re.fullmatch(re.escape(QR_PREFIX) + PROGRAM_CODE_PATTERN, payload):
        return None
    with database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        program = connection.execute(
            "SELECT slug FROM loyalty_programs WHERE code = ?",
            (payload[len(QR_PREFIX):],),
        ).fetchone()
        if program is None:
            return None
        added = connection.execute("""
            INSERT INTO loyalty_cards (id, user_id, program_slug) VALUES (?, ?, ?)
            ON CONFLICT (user_id, program_slug) WHERE archived_at IS NULL DO NOTHING
        """, (uuid4().hex, user_id, program["slug"])).rowcount == 1
        card = connection.execute(f"""
            SELECT {CARD_FIELDS}
            {CARD_TABLES}
            WHERE card.user_id = ? AND card.program_slug = ? AND card.archived_at IS NULL
        """, (user_id, program["slug"])).fetchone()
    return {**card, "added": added}


def stamp_member_card(path, merchant_id, payload, scan_id):
    if not re.fullmatch(re.escape(MEMBER_QR_PREFIX) + r"[0-9a-f]{32}", payload):
        return None
    with database(path) as connection:
        # Serialize writes so simultaneous scans cannot exceed the program's goal.
        connection.execute("BEGIN IMMEDIATE")
        card = connection.execute(f"""
            SELECT {CARD_FIELDS}
            {CARD_TABLES}
            JOIN merchant_programs AS merchant ON merchant.program_slug = card.program_slug
            WHERE merchant.owner_user_id = ? AND card.id = ? AND card.archived_at IS NULL
        """, (merchant_id, payload[len(MEMBER_QR_PREFIX):])).fetchone()
        if card is None:
            return None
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
        card = connection.execute("""
            SELECT card.id, card.user_id, card.program_slug, card.archived_at, prize.reward
            FROM loyalty_rewards AS prize
            JOIN loyalty_cards AS card ON card.id = prize.card_id
            JOIN merchant_programs AS merchant ON merchant.program_slug = card.program_slug
            WHERE merchant.owner_user_id = ? AND prize.code = ?
        """, (merchant_id, payload[len(REWARD_QR_PREFIX):])).fetchone()
        if card is None:
            return None
        if card["archived_at"]:
            return {"reward": card["reward"], "redeemed": False, "recorded_at": card["archived_at"],
                    "card_id": card["id"]}
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        connection.execute("UPDATE loyalty_cards SET archived_at = ? WHERE id = ?", (now, card["id"]))
        snapshot_card_designs(connection, card["id"])
        connection.execute("""
            INSERT INTO loyalty_cards (id, user_id, program_slug) VALUES (?, ?, ?)
        """, (uuid4().hex, card["user_id"], card["program_slug"]))
        queue_google_wallet_card(connection, card["id"])
        return {"reward": card["reward"], "redeemed": True, "recorded_at": now, "card_id": card["id"]}


def cards_for(path, user_id):
    with database(path) as connection:
        return [dict(row) for row in connection.execute(f"""
            SELECT {CARD_FIELDS}
            {CARD_TABLES}
            WHERE card.user_id = ?
            ORDER BY card.archived_at DESC, name COLLATE NOCASE, card.id
        """, (user_id,))]


def owned_card(path, user_id, card_id):
    with database(path) as connection:
        row = connection.execute(f"""
            SELECT {CARD_FIELDS}
            {CARD_TABLES}
            WHERE card.user_id = ? AND card.id = ?
        """, (user_id, card_id)).fetchone()
        return dict(row) if row else None


def replacement_card(path, user_id, archived_id):
    with database(path) as connection:
        row = connection.execute(f"""
            SELECT {CARD_FIELDS}
            {CARD_TABLES}
            JOIN loyalty_cards AS previous ON previous.program_slug = card.program_slug
                AND previous.user_id = card.user_id
            WHERE card.user_id = ? AND previous.id = ? AND card.archived_at IS NULL
        """, (user_id, archived_id)).fetchone()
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


def pending_google_wallet_cards(path, limit):
    with database(path) as connection:
        return [row["id"] for row in connection.execute("""
            SELECT card.id
            FROM google_wallet_passes AS wallet
            JOIN loyalty_cards AS card USING (user_id, program_slug)
            WHERE card.archived_at IS NULL AND wallet.synced_revision < wallet.revision AND wallet.sync_until <= ?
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
            WHERE source.id = ? AND card.archived_at IS NULL AND wallet.synced_revision < wallet.revision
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
            SELECT prize.reward, card.archived_at AS recorded_at
            FROM merchant_programs AS merchant
            JOIN loyalty_cards AS card ON card.program_slug = merchant.program_slug
            JOIN loyalty_rewards AS prize ON prize.card_id = card.id
            WHERE merchant.owner_user_id = ? AND card.archived_at >= ? AND card.archived_at < ?
            ORDER BY card.archived_at DESC, card.id
        """, (merchant_id, start, end))]


def stamp_activity(path, merchant_id, start, end):
    with database(path) as connection:
        return [dict(row) for row in connection.execute("""
            WITH program_cards AS (
                SELECT card.id, card.user_id
                FROM merchant_programs AS merchant
                JOIN loyalty_cards AS card ON card.program_slug = merchant.program_slug
                WHERE merchant.owner_user_id = ?
            ), activity AS (
                SELECT card.user_id, stamp.stamped_at
                FROM program_cards AS card JOIN loyalty_stamps AS stamp ON stamp.card_id = card.id
                WHERE stamp.stamped_at >= ? AND stamp.stamped_at < ?
            ), first_activity AS (
                SELECT card.user_id, min(stamp.stamped_at) AS first_stamp
                FROM program_cards AS card JOIN loyalty_stamps AS stamp ON stamp.card_id = card.id
                WHERE card.user_id IN (SELECT user_id FROM activity)
                GROUP BY card.user_id
            )
            SELECT activity.user_id, activity.stamped_at, first_activity.first_stamp
            FROM activity JOIN first_activity USING (user_id)
            ORDER BY activity.stamped_at DESC, activity.user_id
        """, (merchant_id, start, end))]
