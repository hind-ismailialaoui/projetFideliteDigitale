import sqlite3
from pathlib import Path

import account_recovery
import verified_emails


def migrate(path):
    file = Path(path)
    if not file.exists():
        return {"transferred": 0, "skipped": 0}
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    counts = {"transferred": 0, "skipped": 0}
    try:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'verified_emails'").fetchone():
            return counts
        rows = connection.execute("SELECT * FROM verified_emails").fetchall()
        admin = account_recovery.admin_client()
        for row in rows:
            user = admin.get_user_by_id(row["user_id"]).user
            if not user or (user.user_metadata or {}).get("recovery_email") != row["email"]:
                counts["skipped"] += 1
                continue
            owner = verified_emails.owner(row["email"])
            if owner and owner != row["user_id"]:
                counts["skipped"] += 1
                continue
            if not owner and not verified_emails.save(row["user_id"], row["email"], row["verified_at"]):
                counts["skipped"] += 1
                continue
            if not verified_emails.is_verified(row["user_id"], row["email"]):
                raise RuntimeError("Unable to confirm transfer. Local proof has been kept.")
            # Remove only after checking the remote copy; never reimport stale proof later.
            with connection:
                connection.execute("DELETE FROM verified_emails WHERE user_id = ? AND email = ? AND verified_at = ?",
                                   (row["user_id"], row["email"], row["verified_at"]))
            counts["transferred"] += 1
        return counts
    finally:
        connection.close()


if __name__ == "__main__":
    from app import app
    try:
        print(migrate(app.config["EMAIL_VERIFICATION_DB"]))
    except Exception:
        raise SystemExit("Transfer failed. Check configuration and connectivity; untransferred local proof is kept.") from None
