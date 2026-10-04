from unittest.mock import patch


def install_store(test):
    rows = {}

    def save(user_id, email, verified_at=None):
        if any(owner != user_id and value == email for owner, value in rows.items()):
            return False
        rows[user_id] = email
        return True

    functions = {
        'owner': lambda email: next((user for user, value in rows.items() if value == email), None),
        'is_verified': lambda user_id, email: rows.get(user_id) == email,
        'save': save,
        'remove': lambda user_id: rows.pop(user_id, None),
    }
    for name, function in functions.items():
        patcher = patch('verified_emails.' + name, side_effect=function)
        patcher.start()
        test.addCleanup(patcher.stop)
    return rows
