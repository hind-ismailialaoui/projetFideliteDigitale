import os
from datetime import datetime, timezone

from postgrest.exceptions import APIError
from supabase import ClientOptions, create_client


def table():
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SECRET_KEY")
    if not url or not key:
        raise RuntimeError("Recovery email verification is temporarily unavailable.")
    # Never reuse a user-authenticated client for this privileged table.
    return create_client(url, key, options=ClientOptions(
        auto_refresh_token=False, persist_session=False)).table("verified_recovery_emails")


def owner(email):
    try:
        rows = table().select("user_id").eq("email", email).limit(1).execute().data
        return rows[0]["user_id"] if rows else None
    except Exception:
        raise RuntimeError("Recovery email verification is temporarily unavailable.") from None


def is_verified(user_id, email):
    return owner(email) == user_id


def save(user_id, email, verified_at=None):
    timestamp = verified_at if verified_at is not None else datetime.now(timezone.utc).timestamp()
    try:
        table().upsert({
            "user_id": user_id, "email": email,
            "verified_at": datetime.fromtimestamp(timestamp, timezone.utc).isoformat(),
        }, on_conflict="user_id").execute()
        return True
    except APIError as exc:
        if exc.code == "23505":
            return False
        raise RuntimeError("Unable to save email confirmation. Please try again.") from None
    except Exception:
        raise RuntimeError("Unable to save email confirmation. Please try again.") from None


def remove(user_id):
    try:
        table().delete().eq("user_id", user_id).execute()
    except Exception:
        raise RuntimeError("Unable to remove email confirmation. Please try again.") from None
