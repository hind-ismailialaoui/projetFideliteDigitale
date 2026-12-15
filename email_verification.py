import hashlib
import hmac
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import verified_emails


@contextmanager
def database(path):
    # SQLite holds short-lived challenges, not the trusted email confirmation.
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS email_codes (
                user_id TEXT PRIMARY KEY, email TEXT NOT NULL, digest TEXT,
                salt TEXT, expires INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0, sent_at INTEGER NOT NULL,
                window_start INTEGER NOT NULL, send_count INTEGER NOT NULL
            );
        """)
        with connection:
            yield connection
    finally:
        connection.close()


def code_digest(secret, user_id, email, salt, code):
    payload = "\0".join([user_id, email, salt, code]).encode()
    return hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


def send_email(email, code, purpose="verification"):
    kind = "account recovery" if purpose == "recovery" else "verification"
    subject = "Recover your SOGRA account" if purpose == "recovery" else "Verify your SOGRA recovery email"
    body = (f"Your SOGRA {kind} code is: {code}"
            "\n\nThis code expires in 10 minutes. Do not share it."
            "\nIf you did not request this code, ignore this email.")
    send_message(email, subject, body)


def send_message(email, subject, body):
    key = os.environ.get("SENDGRID_API_KEY")
    sender = os.environ.get("EMAIL_FROM")
    if not key or not sender:
        raise RuntimeError("Email verification is not available yet.")
    try:
        response = httpx.post("https://api.sendgrid.com/v3/mail/send", headers={
            "Authorization": "Bearer " + key,
        }, json={
            "personalizations": [{"to": [{"email": email}]}],
            "from": {"email": sender, "name": "SOGRA"},
            "subject": subject,
            "content": [{"type": "text/plain", "value": body}],
            "tracking_settings": {
                "click_tracking": {"enable": False, "enable_text": False},
                "open_tracking": {"enable": False},
            },
        }, timeout=20)
        if response.status_code != 202:
            raise RuntimeError("Unable to send the email. Please try again later.")
    except httpx.HTTPError:
        raise RuntimeError("Unable to send the email. Please try again later.") from None


def is_verified(path, user_id, email):
    return verified_emails.is_verified(user_id, email)


def invalidate(path, user_id):
    verified_emails.remove(user_id)
    with database(path) as connection:
        # Keep send counters so changing an email cannot bypass rate limits.
        connection.execute("UPDATE email_codes SET digest = NULL, expires = 0 WHERE user_id = ?", (user_id,))


def send_code(path, secret, user_id, email):
    now = int(time.time())
    code = f"{secrets.randbelow(1000000):06d}"
    salt = secrets.token_hex(16)
    digest = code_digest(secret, user_id, email, salt, code)
    with database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        previous = connection.execute("SELECT * FROM email_codes WHERE user_id = ?", (user_id,)).fetchone()
        if previous and now - previous["sent_at"] < 60:
            raise ValueError("Wait one minute before requesting another code.")
        count = previous["send_count"] if previous and now - previous["window_start"] < 3600 else 0
        start = previous["window_start"] if count else now
        if count >= 5:
            raise ValueError("Too many emails requested. Please try again in an hour.")
        connection.execute("""
            INSERT OR REPLACE INTO email_codes
            (user_id, email, digest, salt, expires, attempts, sent_at, window_start, send_count)
            VALUES (?, ?, NULL, ?, 0, 0, ?, ?, ?)
        """, (user_id, email, salt, now, start, count + 1))
    # Do not activate the code unless the email provider accepted the message.
    send_email(email, code)
    with database(path) as connection:
        connection.execute("UPDATE email_codes SET digest = ?, expires = ? WHERE user_id = ? AND salt = ?",
                           (digest, now + 600, user_id, salt))


def verify_code(path, secret, user_id, email, code):
    now = int(time.time())
    with database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT * FROM email_codes WHERE user_id = ?", (user_id,)).fetchone()
        if not row or row["email"] != email or not row["digest"] or row["expires"] <= now or row["attempts"] >= 5:
            return False
        connection.execute("UPDATE email_codes SET attempts = attempts + 1 WHERE user_id = ?", (user_id,))
        if not hmac.compare_digest(row["digest"], code_digest(secret, user_id, email, row["salt"], code)):
            return False
        # Supabase's unique email constraint prevents confirming it for two accounts.
        if not verified_emails.save(user_id, email, now):
            return False
        connection.execute("UPDATE email_codes SET digest = NULL, expires = 0 WHERE user_id = ?", (user_id,))
        return True
