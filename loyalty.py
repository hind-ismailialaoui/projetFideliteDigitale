import json
import re
import secrets
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4


QR_PREFIX = "sogra:loyalty:"
DEMO_QR = QR_PREFIX + "demo"
DEFAULT_STAMP_GOAL = 10
MAX_STAMP_GOAL = 20
DEMO_CARD = {"id": "demo", "name": "SOGRA Demo", "wallet_url": None,
             "stamp_goal": DEFAULT_STAMP_GOAL, "reward": "A free coffee"}
MERCHANT_ESTABLISHMENTS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS merchant_establishments (
        owner_user_id TEXT PRIMARY KEY,
        siret TEXT NOT NULL,
        contact_email TEXT,
        registry_details TEXT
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
                reward TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS loyalty_cards (
                id TEXT PRIMARY KEY, user_id TEXT NOT NULL,
                program_slug TEXT NOT NULL REFERENCES loyalty_programs (slug),
                UNIQUE (user_id, program_slug)
            );
            CREATE TABLE IF NOT EXISTS merchant_programs (
                owner_user_id TEXT PRIMARY KEY,
                program_slug TEXT NOT NULL UNIQUE REFERENCES loyalty_programs (slug)
            );
        """ + MERCHANT_ESTABLISHMENTS_SCHEMA)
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
        with connection:
            yield connection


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
        program = connection.execute(
            "SELECT code FROM loyalty_programs WHERE slug = ?", (slug,),
        ).fetchone()
    return QR_PREFIX + program["code"]


def merchant_program(path, owner_user_id):
    with database(path) as connection:
        row = connection.execute("""
            SELECT program.name, program.code, program.stamp_goal, program.reward
            FROM merchant_programs AS merchant
            JOIN loyalty_programs AS program ON program.slug = merchant.program_slug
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


def save_merchant_profile(path, owner_user_id, email, establishment):
    with database(path) as connection:
        connection.execute("""
            INSERT INTO merchant_establishments (owner_user_id, siret, contact_email, registry_details)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (owner_user_id) DO UPDATE SET
                contact_email = excluded.contact_email, registry_details = excluded.registry_details
            WHERE merchant_establishments.siret = excluded.siret AND merchant_establishments.contact_email IS NULL
        """, (owner_user_id, establishment["siret"], email, json.dumps(establishment, ensure_ascii=False)))


def save_merchant_program(path, owner_user_id, name, stamp_goal, reward):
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
            connection.execute("""
                UPDATE loyalty_programs SET name = ?, stamp_goal = ?, reward = ? WHERE slug = ?
            """, (name, stamp_goal, reward, existing["program_slug"]))


def enroll(path, user_id, payload):
    if not re.fullmatch(re.escape(QR_PREFIX) + r"[A-Za-z0-9_-]{24}", payload):
        return None
    with database(path) as connection:
        program = connection.execute(
            "SELECT slug, name, stamp_goal, reward FROM loyalty_programs WHERE code = ?",
            (payload[len(QR_PREFIX):],),
        ).fetchone()
        if program is None:
            return None
        added = connection.execute("""
            INSERT INTO loyalty_cards (id, user_id, program_slug) VALUES (?, ?, ?)
            ON CONFLICT (user_id, program_slug) DO NOTHING
        """, (uuid4().hex, user_id, program["slug"])).rowcount == 1
        card = connection.execute(
            "SELECT id FROM loyalty_cards WHERE user_id = ? AND program_slug = ?",
            (user_id, program["slug"]),
        ).fetchone()
    return {"id": card["id"], "name": program["name"], "stamp_goal": program["stamp_goal"],
            "reward": program["reward"], "added": added}


def cards_for(path, user_id):
    with database(path) as connection:
        return [dict(row) for row in connection.execute("""
            SELECT card.id, program.name, program.stamp_goal, program.reward
            FROM loyalty_cards AS card JOIN loyalty_programs AS program ON program.slug = card.program_slug
            WHERE card.user_id = ? ORDER BY program.name COLLATE NOCASE, card.id
        """, (user_id,))]


def owned_card(path, user_id, card_id):
    with database(path) as connection:
        row = connection.execute("""
            SELECT card.id, program.name, program.stamp_goal, program.reward
            FROM loyalty_cards AS card JOIN loyalty_programs AS program ON program.slug = card.program_slug
            WHERE card.user_id = ? AND card.id = ?
        """, (user_id, card_id)).fetchone()
        return dict(row) if row else None
