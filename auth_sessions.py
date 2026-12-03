import os
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path


class AuthenticationUnavailable(RuntimeError):
    pass


@contextmanager
def database(path):
    path = Path(path)
    if not path.exists():
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
    with closing(sqlite3.connect(path, timeout=5)) as connection, connection:
        connection.row_factory = sqlite3.Row
        connection.execute("""
            CREATE TABLE IF NOT EXISTS browser_sessions (
                id TEXT PRIMARY KEY,
                access_token TEXT,
                refresh_token TEXT,
                expires_at INTEGER NOT NULL,
                pro_expires_at INTEGER NOT NULL,
                renewal_owner TEXT,
                renewal_until REAL NOT NULL DEFAULT 0
            )
        """)
        connection.execute("CREATE INDEX IF NOT EXISTS browser_session_expiry ON browser_sessions (expires_at)")
        yield connection


def create(path, access_token, refresh_token, *, expires_at, pro_expires_at, session_id=None):
    session_id = session_id or secrets.token_urlsafe(32)
    with database(path) as connection:
        connection.execute("DELETE FROM browser_sessions WHERE expires_at <= ?", (time.time(),))
        connection.execute("""
            INSERT INTO browser_sessions (id, access_token, refresh_token, expires_at, pro_expires_at)
            VALUES (?, ?, ?, ?, ?) ON CONFLICT (id) DO NOTHING
        """, (session_id, access_token, refresh_token, expires_at, pro_expires_at))
    return session_id


def get(path, session_id):
    if not session_id:
        return None
    with database(path) as connection:
        return connection.execute("""
            SELECT * FROM browser_sessions
            WHERE id = ? AND expires_at > ? AND access_token IS NOT NULL
        """, (session_id, time.time())).fetchone()


def revoke(path, session_id):
    if not session_id:
        return
    # Keep a tombstone so a valid cookie from before the migration cannot recreate the session.
    with database(path) as connection:
        connection.execute("""
            UPDATE browser_sessions SET access_token = NULL, refresh_token = NULL, renewal_owner = NULL
            WHERE id = ?
        """, (session_id,))


def renew(path, previous, refresh):
    session_id = previous["id"]
    owner = secrets.token_urlsafe(16)
    deadline = time.monotonic() + 3
    while True:
        latest = get(path, session_id)
        if latest is None or any(latest[key] != previous[key] for key in ("access_token", "refresh_token")):
            return latest
        now = time.time()
        if latest["renewal_until"] <= now:
            with database(path) as connection:
                claimed = connection.execute("""
                    UPDATE browser_sessions SET renewal_owner = ?, renewal_until = ?
                    WHERE id = ? AND access_token = ? AND refresh_token = ?
                        AND renewal_until <= ? AND expires_at > ?
                """, (owner, now + 30, session_id, previous["access_token"],
                      previous["refresh_token"], now, now)).rowcount
            if claimed:
                break
        if time.monotonic() >= deadline:
            raise AuthenticationUnavailable("Session renewal is already in progress.")
        time.sleep(0.05)

    try:
        # Release the SQLite transaction before going over the network.
        pair = refresh(latest["refresh_token"])
        access_token, refresh_token = pair if pair else (None, None)
        with database(path) as connection:
            connection.execute("""
                UPDATE browser_sessions SET access_token = ?, refresh_token = ?
                WHERE id = ? AND renewal_owner = ? AND expires_at > ?
            """, (access_token, refresh_token, session_id, owner, time.time()))
    finally:
        with database(path) as connection:
            connection.execute("""
                UPDATE browser_sessions SET renewal_owner = NULL, renewal_until = 0
                WHERE id = ? AND renewal_owner = ?
            """, (session_id, owner))
    return get(path, session_id)
