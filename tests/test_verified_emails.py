import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from postgrest.exceptions import APIError

import email_verification
import verified_emails
from migrate_verified_emails import migrate
from verified_email_fake import install_store


class VerifiedEmailStoreTests(unittest.TestCase):
    @patch('verified_emails.table')
    def test_lookup_uses_the_protected_table_and_exact_email(self, table):
        query = table.return_value
        query.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = [{'user_id': 'user'}]
        self.assertTrue(verified_emails.is_verified('user', 'recovery@example.com'))
        self.assertFalse(verified_emails.is_verified('other', 'recovery@example.com'))
        query.select.assert_called_with('user_id')
        query.select.return_value.eq.assert_called_with('email', 'recovery@example.com')

    @patch('verified_emails.table')
    def test_save_preserves_date_and_rejects_duplicate_owner(self, table):
        self.assertTrue(verified_emails.save('user', 'recovery@example.com', 0))
        table.return_value.upsert.assert_called_once_with({
            'user_id': 'user', 'email': 'recovery@example.com',
            'verified_at': '1970-01-01T00:00:00+00:00'}, on_conflict='user_id')
        table.return_value.upsert.return_value.execute.side_effect = APIError({
            'message': 'duplicate', 'code': '23505', 'hint': None, 'details': None})
        self.assertFalse(verified_emails.save('other', 'recovery@example.com'))

    @patch('verified_emails.table', side_effect=Exception('private error'))
    def test_failure_is_closed_and_never_leaks_provider_details(self, table):
        for function, args in [(verified_emails.owner, ('recovery@example.com',)),
                               (verified_emails.save, ('user', 'recovery@example.com')),
                               (verified_emails.remove, ('user',))]:
            with self.assertRaises(RuntimeError) as caught:
                function(*args)
            self.assertNotIn('private error', str(caught.exception))

    @patch('verified_emails.create_client')
    def test_only_server_secret_key_is_used(self, create):
        with patch.dict('os.environ', SUPABASE_URL='https://example.supabase.co',
                        SUPABASE_SECRET_KEY='server-secret', SUPABASE_PUBLISHABLE_KEY='public-key'):
            verified_emails.table()
        self.assertEqual(create.call_args.args, ('https://example.supabase.co', 'server-secret'))
        create.return_value.table.assert_called_once_with('verified_recovery_emails')


class MigrationTests(unittest.TestCase):
    def setUp(self):
        install_store(self)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = str(Path(temporary.name) / 'emails.sqlite3')
        with email_verification.database(self.path) as connection:
            connection.execute('CREATE TABLE verified_emails (user_id TEXT PRIMARY KEY, email TEXT, verified_at INTEGER)')
            connection.execute('INSERT INTO verified_emails VALUES (?, ?, ?)', ('user', 'recovery@example.com', 100))
        self.admin = Mock()
        self.admin.get_user_by_id.return_value = SimpleNamespace(user=SimpleNamespace(
            user_metadata={'recovery_email': 'recovery@example.com'}))
        patcher = patch('account_recovery.admin_client', return_value=self.admin)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_transfer_keeps_confirmation_and_is_idempotent(self):
        self.assertEqual(migrate(self.path), {'transferred': 1, 'skipped': 0})
        verified_emails.save.assert_called_with('user', 'recovery@example.com', 100)
        self.assertTrue(verified_emails.is_verified('user', 'recovery@example.com'))
        self.assertEqual(migrate(self.path), {'transferred': 0, 'skipped': 0})

    def test_stale_email_is_not_imported(self):
        self.admin.get_user_by_id.return_value.user.user_metadata = {'recovery_email': 'changed@example.com'}
        self.assertEqual(migrate(self.path), {'transferred': 0, 'skipped': 1})
        verified_emails.save.assert_not_called()

    def test_remote_failure_retains_local_proof(self):
        verified_emails.save.side_effect = RuntimeError('offline')
        with self.assertRaises(RuntimeError):
            migrate(self.path)
        with email_verification.database(self.path) as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM verified_emails').fetchone()[0], 1)


if __name__ == '__main__':
    unittest.main()
