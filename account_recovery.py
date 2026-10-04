import hashlib
import hmac
import os
import re
import secrets
import time

import httpx
from supabase import ClientOptions, create_client

from email_verification import code_digest, database, send_email
import verified_emails


def admin_client():
    key = os.environ.get("SUPABASE_SECRET_KEY")
    url = os.environ.get("SUPABASE_URL")
    if not key or not url:
        raise RuntimeError("Account recovery is not configured yet.")
    return create_client(url, key, options=ClientOptions(
        auto_refresh_token=False, persist_session=False)).auth.admin


def configured():
    return all(os.environ.get(key) for key in (
        "SUPABASE_URL", "SUPABASE_SECRET_KEY", "TWILIO_ACCOUNT_SID",
        "TWILIO_AUTH_TOKEN", "TWILIO_VERIFY_SERVICE_SID", "SENDGRID_API_KEY", "EMAIL_FROM"))


def setup(connection):
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS recovery_requests (
            token TEXT PRIMARY KEY, user_id TEXT, email TEXT NOT NULL,
            digest TEXT, salt TEXT NOT NULL, expires INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, stage TEXT NOT NULL,
            phone TEXT, verification_sid TEXT, sends INTEGER NOT NULL DEFAULT 0,
            sent_at INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS recovery_limits (
            bucket TEXT PRIMARY KEY, started INTEGER NOT NULL,
            count INTEGER NOT NULL, last_sent INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS recovery_revocations (
            user_id TEXT PRIMARY KEY, revoked_at INTEGER NOT NULL
        );
    """)


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def current_owner(connection, row):
    if not row or not row["user_id"]:
        return False
    # Recheck the trusted association at each step, including after email removal.
    return verified_emails.is_verified(row["user_id"], row["email"])


def start(path, secret, email, address):
    now = int(time.time())
    token, salt = secrets.token_urlsafe(32), secrets.token_hex(16)
    code = f"{secrets.randbelow(1000000):06d}"
    with database(path) as connection:
        setup(connection)
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DELETE FROM recovery_limits WHERE started <= ?", (now - 3600,))
        # Limit anonymous requests by both email and source, without storing IP addresses.
        for kind, value, maximum in (("email", email.casefold(), 5), ("ip", address, 20)):
            bucket = hmac.new(secret.encode(), (kind + value).encode(), hashlib.sha256).hexdigest()
            previous = connection.execute("SELECT * FROM recovery_limits WHERE bucket = ?", (bucket,)).fetchone()
            count = previous["count"] if previous and now - previous["started"] < 3600 else 0
            if count >= maximum or (kind == "email" and previous and now - previous["last_sent"] < 60):
                raise ValueError("Too many requests. Please try again later.")
            connection.execute("INSERT OR REPLACE INTO recovery_limits VALUES (?, ?, ?, ?)",
                               (bucket, previous["started"] if count else now, count + 1, now))
        user_id = verified_emails.owner(email)
        connection.execute("DELETE FROM recovery_requests WHERE expires <= ?", (now,))
        connection.execute("INSERT INTO recovery_requests (token, user_id, email, salt, expires, stage) VALUES (?, ?, ?, ?, ?, 'email')",
                           (token_hash(token), user_id, email, salt, now + 600))
    # Unknown/unverified addresses follow the same public path, but receive no email.
    if user_id:
        user = admin_client().get_user_by_id(user_id).user
        if user and (user.user_metadata or {}).get("recovery_email") == email:
            send_email(email, code, purpose="recovery")
            with database(path) as connection:
                connection.execute("UPDATE recovery_requests SET digest = ? WHERE token = ?",
                                   (code_digest(secret, user_id, email, salt, code), token_hash(token)))
    return token


def get_request(path, token, stage):
    with database(path) as connection:
        setup(connection)
        row = connection.execute("SELECT * FROM recovery_requests WHERE token = ?", (token_hash(token),)).fetchone()
        if not row or row["expires"] <= int(time.time()) or row["stage"] != stage or not current_owner(connection, row):
            return None
        return dict(row)


def verify_email(path, secret, token, code):
    now = int(time.time())
    with database(path) as connection:
        setup(connection)
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT * FROM recovery_requests WHERE token = ?", (token_hash(token),)).fetchone()
        if not row or row["stage"] != "email" or row["expires"] <= now or row["attempts"] >= 5:
            return False
        connection.execute("UPDATE recovery_requests SET attempts = attempts + 1 WHERE token = ?", (row["token"],))
        if not row["digest"] or not current_owner(connection, row):
            return False
        if not hmac.compare_digest(row["digest"], code_digest(secret, row["user_id"], row["email"], row["salt"], code)):
            return False
        connection.execute("UPDATE recovery_requests SET stage = 'phone', digest = NULL, attempts = 0, expires = ? WHERE token = ?",
                           (now + 600, row["token"]))
        return True


def twilio(resource, data):
    service = os.environ.get("TWILIO_VERIFY_SERVICE_SID", "")
    if not service.startswith("VA"):
        raise RuntimeError("Account recovery is not configured yet.")
    try:
        response = httpx.post(
            "https://verify.twilio.com/v2/Services/" + service + "/" + resource,
            auth=(os.environ.get("TWILIO_ACCOUNT_SID", ""), os.environ.get("TWILIO_AUTH_TOKEN", "")),
            data=data, timeout=20)
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError):
        raise RuntimeError("Unable to verify your phone. Please request a new code.") from None


def send_sms(path, token, phone):
    now = int(time.time())
    with database(path) as connection:
        setup(connection)
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT * FROM recovery_requests WHERE token = ?", (token_hash(token),)).fetchone()
        if not row or row["stage"] not in ("phone", "sms") or row["expires"] <= now or not current_owner(connection, row):
            raise ValueError("Recovery expired. Please start again.")
        if row["sends"] >= 3 or (row["sent_at"] and now - row["sent_at"] < 60):
            raise ValueError("Too many SMS requests. Please wait or start again later.")
        connection.execute("UPDATE recovery_requests SET stage = 'phone', phone = ?, verification_sid = NULL, sends = sends + 1, sent_at = ? WHERE token = ?",
                           (phone, now, row["token"]))
    result = twilio("Verifications", {"To": phone, "Channel": "sms"})
    if result.get("status") != "pending" or not result.get("sid", "").startswith("VE"):
        raise RuntimeError("Unable to send an SMS. Please try again later.")
    with database(path) as connection:
        connection.execute("UPDATE recovery_requests SET stage = 'sms', verification_sid = ? WHERE token = ? AND phone = ? AND sent_at = ? AND stage = 'phone'",
                           (result["sid"], token_hash(token), phone, now))


def finish(path, token, code):
    now = int(time.time())
    with database(path) as connection:
        setup(connection)
        # Serialize completion so concurrent requests cannot reuse an approved SMS.
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT * FROM recovery_requests WHERE token = ?", (token_hash(token),)).fetchone()
        if not row or row["stage"] != "sms" or row["expires"] <= now or row["attempts"] >= 5 or not current_owner(connection, row):
            return False
        connection.execute("UPDATE recovery_requests SET attempts = attempts + 1 WHERE token = ?", (row["token"],))
        if not re.fullmatch(r"[0-9]{6}", code):
            return False
        try:
            result = twilio("VerificationCheck", {"VerificationSid": row["verification_sid"], "Code": code})
            if result.get("status") != "approved" or result.get("to") != row["phone"] or result.get("sid") != row["verification_sid"]:
                return False
            admin = admin_client()
            user = admin.get_user_by_id(row["user_id"]).user
            if not user or (user.user_metadata or {}).get("recovery_email") != row["email"]:
                return False
            # Keep the original user ID and metadata; never create or merge accounts here.
            updated = admin.update_user_by_id(row["user_id"], {"phone": row["phone"], "phone_confirm": True}).user
            if not updated or updated.id != row["user_id"] or updated.phone.lstrip("+") != row["phone"].lstrip("+"):
                raise RuntimeError("Unable to update your phone number.")
        except Exception:
            # Persist consumed attempts even if a provider fails; do not expose account conflicts.
            connection.execute("UPDATE recovery_requests SET stage = 'failed' WHERE token = ?", (row["token"],))
            return False
        connection.execute("UPDATE recovery_requests SET stage = 'used', digest = NULL WHERE user_id = ?", (row["user_id"],))
        connection.execute("INSERT OR REPLACE INTO recovery_revocations VALUES (?, ?)", (row["user_id"], int(time.time())))
        return True


def revoked_at(path, user_id):
    with database(path) as connection:
        setup(connection)
        row = connection.execute("SELECT revoked_at FROM recovery_revocations WHERE user_id = ?", (user_id,)).fetchone()
        return row["revoked_at"] if row else None
