import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import email_verification as verification
from app import app
from verified_email_fake import install_store


class EmailVerificationTests(unittest.TestCase):
    def setUp(self):
        install_store(self)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = str(Path(temporary.name) / 'emails.sqlite3')
        app.config.update(TESTING=True, EMAIL_VERIFICATION_DB=self.path)

    def send(self):
        with patch('email_verification.send_email') as sender:
            verification.send_code(self.path, app.secret_key, 'user', 'recovery@example.com')
            return sender.call_args.args[1]

    def test_code_is_private_single_use_and_persistent(self):
        code = self.send()
        with verification.database(self.path) as connection:
            row = connection.execute('SELECT * FROM email_codes').fetchone()
            self.assertNotEqual(row['digest'], code)
        self.assertFalse(verification.verify_code(self.path, app.secret_key, 'other', 'recovery@example.com', code))
        self.assertFalse(verification.verify_code(self.path, app.secret_key, 'user', 'different@example.com', code))
        self.assertTrue(verification.verify_code(self.path, app.secret_key, 'user', 'recovery@example.com', code))
        self.assertTrue(verification.is_verified(self.path, 'user', 'recovery@example.com'))
        self.assertFalse(verification.verify_code(self.path, app.secret_key, 'user', 'recovery@example.com', code))
        verification.invalidate(self.path, 'user')
        self.assertFalse(verification.is_verified(self.path, 'user', 'recovery@example.com'))

    def test_attempt_limit_expiry_and_resend_cooldown(self):
        code = self.send()
        wrong = '000000' if code != '000000' else '111111'
        for _ in range(5):
            self.assertFalse(verification.verify_code(self.path, app.secret_key, 'user', 'recovery@example.com', wrong))
        self.assertFalse(verification.verify_code(self.path, app.secret_key, 'user', 'recovery@example.com', code))
        with self.assertRaises(ValueError):
            self.send()
        with verification.database(self.path) as connection:
            connection.execute('UPDATE email_codes SET sent_at = sent_at - 61')
        code = self.send()
        with verification.database(self.path) as connection:
            connection.execute('UPDATE email_codes SET expires = 0')
        self.assertFalse(verification.verify_code(self.path, app.secret_key, 'user', 'recovery@example.com', code))

    def test_failed_delivery_does_not_activate_code(self):
        with patch('email_verification.send_email', side_effect=RuntimeError('failed')):
            with self.assertRaises(RuntimeError):
                verification.send_code(self.path, app.secret_key, 'user', 'recovery@example.com')
        with verification.database(self.path) as connection:
            self.assertIsNone(connection.execute('SELECT digest FROM email_codes').fetchone()['digest'])

    @patch('email_verification.httpx.post')
    def test_sendgrid_payload_and_failure(self, post):
        with patch.dict('os.environ', SENDGRID_API_KEY='test-key', EMAIL_FROM='sender@example.com'):
            post.return_value.status_code = 202
            verification.send_email('recovery@example.com', '123456')
            payload = post.call_args.kwargs['json']
            self.assertEqual(payload['from']['email'], 'sender@example.com')
            self.assertIn('123456', payload['content'][0]['value'])
            post.return_value.status_code = 403
            with self.assertRaises(RuntimeError):
                verification.send_email('recovery@example.com', '123456')

    @patch('app.auth_client')
    @patch('email_verification.send_email')
    def test_account_verification_flow(self, sender, auth):
        auth.return_value.get_user.return_value = SimpleNamespace(user=SimpleNamespace(
            id='user', phone='33612345678', user_metadata={
                'display_name': 'Alex', 'recovery_email': 'recovery@example.com',
            }))
        client = app.test_client()
        client.get('/login')
        with client.session_transaction() as session:
            session['access_token'] = 'token'
            csrf = session['csrf_token']
        result = client.post('/account/email-verification/send', data={'csrf_token': csrf})
        self.assertEqual(result.location, '/account/email-verification')
        self.assertIn(b'Verification code', client.get(result.location).data)
        code = sender.call_args.args[1]
        result = client.post('/account/email-verification', data={'csrf_token': csrf, 'code': code})
        self.assertEqual(result.location, '/account')
        self.assertIn(b'Recovery email verified', client.get('/account').data)
        self.assertEqual(client.get('/account/email-verification').location, '/account')
        auth.return_value.update_user.assert_not_called()


if __name__ == '__main__':
    unittest.main()
