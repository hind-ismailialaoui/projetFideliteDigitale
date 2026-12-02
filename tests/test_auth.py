import unittest
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from supabase_auth.errors import AuthApiError

from app import app, normalized_phone
from verified_email_fake import install_store
import verified_emails


class AuthTests(unittest.TestCase):
    def setUp(self):
        install_store(self)
        sender = patch('email_verification.send_email')
        self.email_sender = sender.start()
        self.addCleanup(sender.stop)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        config = patch.dict(app.config, {
            'EMAIL_VERIFICATION_DB': str(Path(temporary.name) / 'emails.sqlite3'),
            'LOYALTY_DB': str(Path(temporary.name) / 'loyalty.sqlite3'),
            'TESTING': True,
        })
        config.start()
        self.addCleanup(config.stop)
        directory = patch('app.french_cities', return_value={
            '75056': {'code': '75056', 'nom': 'Paris', 'codesPostaux': ['75001']},
            '69123': {'code': '69123', 'nom': 'Lyon', 'codesPostaux': ['69001']},
        })
        directory.start()
        self.addCleanup(directory.stop)
        self.client = app.test_client()
        self.client.get('/login')
        with self.client.session_transaction() as session:
            self.csrf = session['csrf_token']

    def post(self, path, **data):
        return self.client.post(path, data={'csrf_token': self.csrf, **data})

    @patch('app.auth_client')
    def test_login_does_not_create_user(self, auth):
        result = self.post('/login', phone='+33 6 12 34 56 78')
        self.assertEqual(result.location, '/verify-code')
        auth.return_value.sign_in_with_otp.assert_called_once_with({
            'phone': '+33612345678', 'options': {'should_create_user': False},
        })

    @patch('app.auth_client')
    def test_unknown_login_offers_register_and_preserves_country_and_phone(self, auth):
        auth.return_value.sign_in_with_otp.side_effect = AuthApiError('Signups not allowed for otp', 422, 'otp_disabled')
        result = self.post('/login', phone='079 123 45 67', country='CH')
        self.assertEqual(result.status_code, 400)
        self.assertIn(b'No account found with this number.', result.data)
        self.assertIn(b'href="/register">Register', result.data)
        register = self.client.get('/register')
        self.assertIn(b'value="079 123 45 67"', register.data)
        self.assertIn(b'value="CH" selected', register.data)
        self.assertNotIn(b'079 123 45 67', self.client.get('/register').data)
        with self.client.session_transaction() as session:
            self.assertNotIn('pending_phone', session)

    @patch('app.auth_client')
    def test_provider_failure_is_not_reported_as_unknown_account(self, auth):
        auth.return_value.sign_in_with_otp.side_effect = AuthApiError('private provider details', 500, 'sms_send_failed')
        result = self.post('/login', phone='0612345678')
        self.assertEqual(result.status_code, 502)
        self.assertNotIn(b'No account found', result.data)
        self.assertNotIn(b'private provider details', result.data)
        result = self.post('/register', phone='0612345678', city_code='75056')
        self.assertEqual(result.status_code, 502)

    @patch('app.auth_client')
    def test_login_attempt_limit_is_shared_across_browser_sessions(self, auth):
        auth.return_value.sign_in_with_otp.side_effect = AuthApiError('Signups not allowed for otp', 422, 'otp_disabled')
        for _ in range(5):
            self.assertEqual(self.post('/login', phone='0612345678').status_code, 400)
        other = app.test_client()
        other.get('/login')
        with other.session_transaction() as session:
            csrf = session['csrf_token']
        self.assertEqual(other.post('/login', data={'csrf_token': csrf, 'phone': '0612345678'}).status_code, 429)
        self.assertEqual(auth.return_value.sign_in_with_otp.call_count, 5)

    @patch('app.auth_client')
    def test_register_only_stores_requested_data(self, auth):
        result = self.post('/register', phone='06 12 34 56 78', country='FR', city_code='75056',
                           recovery_email='recovery@example.com')
        self.assertEqual(result.location, '/verify-code')
        auth.return_value.sign_in_with_otp.assert_called_once_with({
            'phone': '+33612345678', 'options': {'should_create_user': True,
            'data': {'city': 'Paris', 'city_code': '75056', 'recovery_email': 'recovery@example.com'}},
        })

    @patch('app.auth_client')
    def test_email_is_optional(self, auth):
        self.assertEqual(self.post('/register', phone='+33612345678', city_code='75056').status_code, 302)
        data = auth.return_value.sign_in_with_otp.call_args.args[0]
        self.assertNotIn('recovery_email', data['options']['data'])

    @patch('app.auth_client')
    def test_invalid_registration_does_not_send_sms(self, auth):
        for data in [dict(phone='123', city_code='75056'),
                     dict(phone='+33612345678', city_code=''),
                     dict(phone='+33612345678', city_code='99999'),
                     dict(phone='+33612345678', city_code='75056', recovery_email='bad')]:
            self.assertEqual(self.post('/register', **data).status_code, 400)
        auth.assert_not_called()

    def test_national_phone_matches_international_phone(self):
        self.assertEqual(normalized_phone('06 12 34 56 78', 'FR'), '+33612345678')
        self.assertEqual(normalized_phone('+33 6 12 34 56 78', 'FR'), '+33612345678')
        self.assertEqual(normalized_phone('079 123 45 67', 'CH'), '+41791234567')
        with self.assertRaises(ValueError):
            normalized_phone('+41791234567', 'FR')
        with self.assertRaises(ValueError):
            normalized_phone('0612345678', 'XX')

    @patch('app.auth_client')
    def test_city_is_canonical_not_free_text(self, auth):
        result = self.post('/register', phone='0612345678', country='FR',
                           city_code='75056', city='pArIs')
        self.assertEqual(result.status_code, 302)
        self.assertEqual(auth.return_value.sign_in_with_otp.call_args.args[0]['options']['data'],
                         {'city': 'Paris', 'city_code': '75056'})

    def test_city_search(self):
        self.assertEqual(self.client.get('/api/cities?q=pa').json[0]['code'], '75056')
        self.assertEqual(self.client.get('/api/cities?q=690').json[0]['name'], 'Lyon')
        self.assertEqual(self.client.get('/api/cities?q=unknown').json, [])
        self.assertEqual(self.client.get('/api/cities?q=p').json, [])

    @patch('app.french_cities', side_effect=RuntimeError('City selection is temporarily unavailable.'))
    @patch('app.auth_client')
    def test_city_service_failure_does_not_send_sms(self, auth, cities):
        result = self.post('/register', phone='0612345678', city_code='75056')
        self.assertEqual(result.status_code, 503)
        auth.assert_not_called()

    @patch('app.auth_client')
    def test_code_verification_protects_home(self, auth):
        self.assertEqual(self.client.get('/home').location, '/login')
        self.post('/login', phone='+33612345678')
        auth.return_value.verify_otp.side_effect = Exception('expired')
        self.assertEqual(self.post('/verify-code', code='123456').status_code, 400)
        self.assertEqual(self.client.get('/home').location, '/login')
        auth.return_value.verify_otp.side_effect = None
        auth.return_value.verify_otp.return_value = SimpleNamespace(
            session=SimpleNamespace(access_token='verified-token', refresh_token='refresh-token'),
            user=SimpleNamespace(id='user', user_metadata={'display_name': 'Alex'}),
        )
        self.assertEqual(self.post('/verify-code', code='123456').location, '/home')
        auth.return_value.get_user.return_value = SimpleNamespace(
            user=SimpleNamespace(id='user', user_metadata={'display_name': 'Alex'}))
        self.assertEqual(self.client.get('/home').status_code, 200)
        auth.return_value.get_user.assert_called_once_with('verified-token')

    @patch('app.auth_client')
    def test_home_preview_is_development_only(self, auth):
        with patch.dict(app.config, DEBUG=False):
            self.assertEqual(self.client.get('/preview/home').status_code, 404)
        with patch.dict(app.config, DEBUG=True):
            result = self.client.get('/preview/home')
            self.assertEqual(result.status_code, 200)
            self.assertIn(b'Welcome, Alex', result.data)
            self.assertEqual(self.client.get('/home').location, '/login')
        auth.assert_not_called()
        with self.client.session_transaction() as session:
            self.assertNotIn('access_token', session)

    @patch('app.auth_client')
    def test_user_without_name_must_choose_one(self, auth):
        user = SimpleNamespace(id='user', user_metadata={'city': 'Paris', 'city_code': '75056'})
        auth.return_value.verify_otp.return_value = SimpleNamespace(
            session=SimpleNamespace(access_token='verified-token', refresh_token='refresh-token'),
            user=user,
        )
        self.post('/login', phone='0612345678')
        self.assertEqual(self.post('/verify-code', code='123456').location, '/choose-name')
        auth.return_value.get_user.return_value = SimpleNamespace(user=user)
        self.client.get('/choose-name')
        with self.client.session_transaction() as session:
            self.csrf = session['csrf_token']
        auth.return_value.get_user.return_value = SimpleNamespace(user=user)
        self.assertEqual(self.client.get('/home').location, '/choose-name')
        self.assertEqual(self.client.get('/choose-name').status_code, 200)
        for name in ['', ' ', 'x' * 41, 'Alex\x00']:
            self.assertEqual(self.post('/choose-name', display_name=name).status_code, 400)
        auth.return_value.update_user.assert_not_called()
        auth.return_value.update_user.side_effect = Exception('unavailable')
        self.assertEqual(self.post('/choose-name', display_name='Alex').status_code, 502)
        auth.return_value.update_user.side_effect = None
        named = SimpleNamespace(id='user', user_metadata={**user.user_metadata, 'display_name': 'Alex'})
        auth.return_value.update_user.return_value = SimpleNamespace(user=named)
        self.assertEqual(self.post('/choose-name', display_name='  Alex  ').location, '/home')
        auth.return_value.set_session.assert_called_with('verified-token', 'refresh-token')
        auth.return_value.update_user.assert_called_with({'data': {'display_name': 'Alex'}})
        auth.return_value.get_user.return_value = SimpleNamespace(user=named)
        self.assertIn(b'Welcome, Alex', self.client.get('/home').data)
        self.assertEqual(self.client.get('/choose-name').location, '/home')

    def test_name_page_requires_login_and_preview_requires_debug(self):
        self.assertEqual(self.client.get('/choose-name').location, '/login')
        self.assertEqual(self.post('/choose-name', display_name='Alex').location, '/login')
        with patch.dict(app.config, DEBUG=False):
            self.assertEqual(self.client.get('/preview/choose-name').status_code, 404)
        with patch.dict(app.config, DEBUG=True):
            self.assertEqual(self.client.get('/preview/choose-name').status_code, 200)

    @patch('app.auth_client')
    def test_account_updates_metadata_without_changing_phone(self, auth):
        user = SimpleNamespace(id='user', phone='33612345678', user_metadata={
            'display_name': 'Alex', 'city': 'Paris', 'city_code': '75056',
        })
        auth.return_value.get_user.return_value = SimpleNamespace(user=user)
        auth.return_value.update_user.return_value = SimpleNamespace(user=user)
        with self.client.session_transaction() as session:
            session['access_token'] = 'verified-token'
            session['refresh_token'] = 'refresh-token'
        result = self.client.get('/account')
        self.assertEqual(result.status_code, 200)
        self.assertIn(b'+33612345678', result.data)
        result = self.post('/account', display_name='Alex Morgan', city_code='69123',
                           city='LYON', recovery_email='recovery@example.com', phone='+41791234567')
        self.assertEqual(result.location, '/account/email-verification')
        auth.return_value.update_user.assert_called_once_with({'data': {
            'display_name': 'Alex Morgan', 'city': 'Lyon', 'city_code': '69123',
            'recovery_email': 'recovery@example.com',
        }})

    @patch('app.auth_client')
    def test_account_validation_and_save_failure(self, auth):
        auth.return_value.get_user.return_value = SimpleNamespace(user=SimpleNamespace(
            id='user', phone='33612345678', user_metadata={'display_name': 'Alex'}))
        with self.client.session_transaction() as session:
            session['access_token'] = 'verified-token'
            session['refresh_token'] = 'refresh-token'
        for values in [dict(display_name='', city_code='75056'),
                       dict(display_name='Alex', city_code='99999'),
                       dict(display_name='Alex', city_code='75056', recovery_email='bad')]:
            self.assertEqual(self.post('/account', **values).status_code, 400)
        auth.return_value.update_user.assert_not_called()
        auth.return_value.update_user.side_effect = Exception('failed')
        result = self.post('/account', display_name='Morgan', city_code='75056')
        self.assertEqual(result.status_code, 502)
        self.assertIn(b'Morgan', result.data)
        auth.return_value.update_user.assert_called_with({'data': {
            'display_name': 'Morgan', 'city': 'Paris', 'city_code': '75056', 'recovery_email': None,
        }})

    @patch('app.auth_client')
    def test_changed_email_is_verified_in_one_flow_and_old_proof_removed(self, auth):
        user = SimpleNamespace(id='user', phone='33612345678', user_metadata={
            'display_name': 'Alex', 'city': 'Paris', 'city_code': '75056',
            'recovery_email': 'old@example.com'})
        auth.return_value.get_user.return_value = SimpleNamespace(user=user)
        auth.return_value.update_user.return_value = SimpleNamespace(user=user)
        verified_emails.save('user', 'old@example.com')
        with self.client.session_transaction() as session:
            session['access_token'] = 'token'
            session['refresh_token'] = 'refresh'
        self.assertIn(b'id="email-verified"', self.client.get('/account').data)
        result = self.post('/account', display_name='Alex', city_code='75056', recovery_email='new@example.com')
        self.assertEqual(result.location, '/account/email-verification')
        self.email_sender.assert_called_once()
        self.assertEqual(self.email_sender.call_args.args[0], 'new@example.com')
        self.assertFalse(verified_emails.is_verified('user', 'old@example.com'))
        user.user_metadata['recovery_email'] = 'new@example.com'
        self.assertNotIn(b'id="email-verified"', self.client.get('/account').data)
        code = self.email_sender.call_args.args[1]
        self.assertEqual(self.post('/account/email-verification', code=code).location, '/account')
        self.assertIn(b'id="email-verified"', self.client.get('/account').data)

    @patch('app.auth_client')
    def test_unchanged_email_does_not_send_code_and_removed_email_clears_proof(self, auth):
        user = SimpleNamespace(id='user', phone='33612345678', user_metadata={
            'display_name': 'Alex', 'recovery_email': 'recovery@example.com'})
        auth.return_value.get_user.return_value = SimpleNamespace(user=user)
        auth.return_value.update_user.return_value = SimpleNamespace(user=user)
        verified_emails.save('user', 'recovery@example.com')
        with self.client.session_transaction() as session:
            session['access_token'] = 'token'
            session['refresh_token'] = 'refresh'
        self.assertEqual(self.post('/account', display_name='Alex', city_code='75056',
                                   recovery_email='recovery@example.com').location, '/home')
        self.assertTrue(verified_emails.is_verified('user', 'recovery@example.com'))
        self.assertEqual(self.post('/account', display_name='Alex', city_code='75056', recovery_email='').location, '/home')
        self.assertFalse(verified_emails.is_verified('user', 'recovery@example.com'))
        self.email_sender.assert_not_called()

    @patch('app.auth_client')
    def test_email_delivery_failure_keeps_user_on_verification_with_retry(self, auth):
        user = SimpleNamespace(id='user', phone='33612345678', user_metadata={'display_name': 'Alex'})
        auth.return_value.get_user.return_value = SimpleNamespace(user=user)
        auth.return_value.update_user.return_value = SimpleNamespace(user=user)
        with self.client.session_transaction() as session:
            session['access_token'] = 'token'
            session['refresh_token'] = 'refresh'
        self.email_sender.side_effect = RuntimeError('Unable to send the email. Please try again later.')
        result = self.post('/account', display_name='Alex', city_code='75056', recovery_email='new@example.com')
        self.assertEqual(result.status_code, 503)
        self.assertIn(b'Your account was saved.', result.data)
        self.assertIn(b'Resend code', result.data)

    def test_account_requires_auth_and_preview_is_development_only(self):
        self.assertEqual(self.client.get('/account').location, '/login')
        self.assertEqual(self.post('/account', display_name='Alex').location, '/login')
        with patch.dict(app.config, DEBUG=False):
            self.assertEqual(self.client.get('/preview/account').status_code, 404)
        with patch.dict(app.config, DEBUG=True):
            result = self.client.get('/preview/account')
            self.assertEqual(result.status_code, 200)
            self.assertIn(b'value="Alex"', result.data)
            self.assertIn(b'/preview/account', self.client.get('/preview/home').data)

    @patch('account_recovery.configured', return_value=False)
    def test_csrf_and_recovery_unavailable(self, configured):
        self.assertEqual(self.client.post('/login', data={'phone': '+33612345678'}).status_code, 400)
        self.assertEqual(self.client.get('/reset-password').status_code, 404)
        self.assertEqual(self.client.get('/account-recovery').status_code, 200)
        result = self.post('/account-recovery', recovery_email='recovery@example.com')
        self.assertEqual(result.status_code, 503)
        self.assertIn(b'not available yet', result.data)


if __name__ == '__main__':
    unittest.main()
