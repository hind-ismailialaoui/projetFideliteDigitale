import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import account_recovery as recovery
import email_verification
import verified_emails
from verified_email_fake import install_store

twilio_request = recovery.twilio

class RecoveryTests(unittest.TestCase):
    SECRET = "test-recovery-secret"
    EMAIL = "recovery@example.com"

    def setUp(self):
        install_store(self)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = str(Path(temporary.name) / 'emails.sqlite3')
        self.user = SimpleNamespace(id='original-user', phone='33612345678', user_metadata={
            'display_name': 'Alex', 'recovery_email': 'recovery@example.com'})
        verified_emails.save(self.user.id, 'recovery@example.com')
        self.admin = Mock()
        self.admin.get_user_by_id.return_value = SimpleNamespace(user=self.user)
        self.admin.update_user_by_id.return_value = SimpleNamespace(user=SimpleNamespace(
            id=self.user.id, phone='33761234567'))
        for target, kwargs in [
            ('account_recovery.admin_client', {'return_value': self.admin}),
            ('account_recovery.configured', {'return_value': True}),
            ('account_recovery.send_email', {}),
            ('account_recovery.twilio', {}),
        ]:
            patcher = patch(target, **kwargs)
            mock = patcher.start()
            self.addCleanup(patcher.stop)
            if target.endswith('send_email'):
                self.sender = mock
            if target.endswith('twilio'):
                self.twilio = mock
        self.twilio.side_effect = lambda resource, data: {
            'status': 'pending' if resource == 'Verifications' else 'approved',
            'sid': 'VE-test', 'to': '+33761234567'}

    def start_recovery(self, email=EMAIL):
        return recovery.start(self.path, self.SECRET, email, '127.0.0.1')

    def email_step(self):
        token = self.start_recovery()
        code = self.sender.call_args.args[1]
        self.assertTrue(recovery.verify_email(self.path, self.SECRET, token, code))
        return token

    def sms_step(self):
        token = self.email_step()
        recovery.send_sms(self.path, token, '+33761234567')
        self.assertIsNotNone(recovery.get_request(self.path, token, 'sms'))
        return token

    def test_full_flow_preserves_user_and_consumes_request(self):
        token = self.sms_step()
        self.assertTrue(recovery.finish(self.path, token, '123456'))
        self.admin.update_user_by_id.assert_called_once_with(
            'original-user', {'phone': '+33761234567', 'phone_confirm': True})
        self.assertFalse(recovery.finish(self.path, token, '123456'))
        self.assertIsNotNone(recovery.revoked_at(self.path, self.user.id))

    def test_unknown_email_is_never_sent(self):
        token = self.start_recovery('unknown@example.com')
        self.sender.assert_not_called()
        self.admin.get_user_by_id.assert_not_called()
        self.assertFalse(recovery.verify_email(self.path, self.SECRET, token, '123456'))
        self.assertIsNone(recovery.get_request(self.path, token, 'phone'))
        self.admin.update_user_by_id.assert_not_called()

    def test_email_attempt_limit_blocks_later_use_of_correct_code(self):
        token = self.start_recovery()
        code = self.sender.call_args.args[1]
        wrong = '000000' if code != '000000' else '111111'
        for _ in range(5):
            self.assertFalse(recovery.verify_email(self.path, self.SECRET, token, wrong))
        self.assertFalse(recovery.verify_email(self.path, self.SECRET, token, code))
        self.twilio.assert_not_called()

    def test_expiry_and_removed_confirmation_block_recovery(self):
        token = self.email_step()
        with email_verification.database(self.path) as connection:
            connection.execute('UPDATE recovery_requests SET expires = 0')
        self.assertIsNone(recovery.get_request(self.path, token, 'phone'))
        with self.assertRaises(ValueError):
            recovery.send_sms(self.path, token, '+33761234567')
        self.twilio.assert_not_called()
        with email_verification.database(self.path) as connection:
            connection.execute('UPDATE recovery_requests SET expires = ?', (int(time.time()) + 600,))
        email_verification.invalidate(self.path, self.user.id)
        self.assertIsNone(recovery.get_request(self.path, token, 'phone'))

    def test_changed_remote_email_and_duplicate_phone_never_reassign_account(self):
        token = self.sms_step()
        self.user.user_metadata['recovery_email'] = 'other@example.com'
        self.assertFalse(recovery.finish(self.path, token, '123456'))
        self.admin.update_user_by_id.assert_not_called()
        self.user.user_metadata['recovery_email'] = 'recovery@example.com'
        self.admin.update_user_by_id.side_effect = Exception('phone already registered')
        self.assertFalse(recovery.finish(self.path, token, '123456'))
        self.assertIsNone(recovery.get_request(self.path, token, 'sms'))

    def test_send_rate_limits_and_sms_attempt_limit(self):
        token = self.sms_step()
        with self.assertRaises(ValueError):
            self.start_recovery()
        with self.assertRaises(ValueError):
            recovery.send_sms(self.path, token, '+33761234567')
        self.twilio.side_effect = None
        self.twilio.return_value = {'status': 'pending', 'sid': 'VE-test', 'to': '+33761234567'}
        for _ in range(5):
            self.assertFalse(recovery.finish(self.path, token, '123456'))
        count = self.twilio.call_count
        self.assertFalse(recovery.finish(self.path, token, '123456'))
        self.assertEqual(self.twilio.call_count, count)
        self.admin.update_user_by_id.assert_not_called()

    def test_sms_must_match_number_and_verification_sid(self):
        token = self.sms_step()
        self.twilio.side_effect = None
        for result in [dict(status='approved', to='+33612345678', sid='VE-test'),
                       dict(status='approved', to='+33761234567', sid='VE-other')]:
            self.twilio.return_value = result
            self.assertFalse(recovery.finish(self.path, token, '123456'))
        self.admin.update_user_by_id.assert_not_called()

    def test_codes_are_hashed_and_email_proof_cannot_be_replayed(self):
        token = self.email_step()
        code = self.sender.call_args.args[1]
        self.assertFalse(recovery.verify_email(self.path, self.SECRET, token, code))
        with email_verification.database(self.path) as connection:
            row = connection.execute('SELECT * FROM recovery_requests').fetchone()
            self.assertNotEqual(row['token'], token)
            self.assertIsNone(row['digest'])
        self.assertIsNone(recovery.get_request(self.path, 'wrong-token', 'phone'))

    def test_failed_email_and_sms_delivery_never_advance_stage(self):
        self.sender.side_effect = RuntimeError('delivery failed')
        with self.assertRaises(RuntimeError):
            self.start_recovery()
        with email_verification.database(self.path) as connection:
            self.assertIsNone(connection.execute('SELECT digest FROM recovery_requests').fetchone()['digest'])
            connection.execute('DELETE FROM recovery_limits')
        self.sender.side_effect = None
        token = self.email_step()
        self.twilio.side_effect = RuntimeError('delivery failed')
        with self.assertRaises(RuntimeError):
            recovery.send_sms(self.path, token, '+33761234567')
        self.assertIsNone(recovery.get_request(self.path, token, 'sms'))
        self.admin.update_user_by_id.assert_not_called()

    def test_invalid_sms_format_counts_without_calling_provider(self):
        token = self.sms_step()
        self.twilio.reset_mock()
        for _ in range(5):
            self.assertFalse(recovery.finish(self.path, token, 'not-a-code'))
        self.assertFalse(recovery.finish(self.path, token, '123456'))
        self.twilio.assert_not_called()
        self.admin.update_user_by_id.assert_not_called()

    def test_twilio_http_payload(self):
        with patch.dict('os.environ', TWILIO_ACCOUNT_SID='AC-test', TWILIO_AUTH_TOKEN='secret',
                        TWILIO_VERIFY_SERVICE_SID='VA-test'), patch('httpx.post') as post:
            post.return_value.json.return_value = {'status': 'pending'}
            self.assertEqual(twilio_request('Verifications', {'To': '+33761234567', 'Channel': 'sms'}),
                             {'status': 'pending'})
            self.assertEqual(post.call_args.args[0],
                             'https://verify.twilio.com/v2/Services/VA-test/Verifications')
            self.assertEqual(post.call_args.kwargs['auth'], ('AC-test', 'secret'))
            self.assertEqual(post.call_args.kwargs['data']['To'], '+33761234567')


if __name__ == '__main__':
    unittest.main()
