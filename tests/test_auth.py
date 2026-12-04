import base64
import hashlib
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

import httpx
from supabase_auth.errors import AuthApiError

from app import app, auth_session_path, request_email_link, request_pro_email_change
import auth_sessions
import loyalty


class AuthTests(unittest.TestCase):
    EMAIL = 'alex@example.org'
    CALLBACK = 'http://127.0.0.1:5001/auth/confirm'

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / 'loyalty.sqlite3'
        config = patch.dict(app.config, {
            'TESTING': True,
            'DEBUG': False,
            'AUTH_CALLBACK_URL': self.CALLBACK,
            'LOYALTY_DB': self.database,
            'EMAIL_VERIFICATION_DB': str(Path(temporary.name) / 'emails.sqlite3'),
        })
        config.start()
        self.addCleanup(config.stop)
        self.client = app.test_client()
        self.user = SimpleNamespace(
            id='customer', email=self.EMAIL, email_confirmed_at='2026-01-01', user_metadata={},
        )
        self.auth = self.start_patch('app.auth_client').return_value
        self.update_metadata = self.start_patch('app.update_customer_metadata')
        self.auth.get_user.return_value = SimpleNamespace(user=self.user)
        self.auth.exchange_code_for_session.return_value = SimpleNamespace(
            user=self.user, session=SimpleNamespace(access_token='access', refresh_token='refresh'),
        )
        self.send = self.start_patch('app.request_email_link')
        self.send.return_value = self.provider_response(200)

    def start_patch(self, target):
        patcher = patch(target)
        self.addCleanup(patcher.stop)
        return patcher.start()

    @staticmethod
    def provider_response(status, **body):
        return httpx.Response(status, json=body, request=httpx.Request('POST', 'https://auth.example.org/otp'))

    def post(self, path, client=None, **data):
        client = client or self.client
        with client.session_transaction() as session:
            token = session.setdefault('csrf_token', 'test-csrf-token')
        return client.post(path, data={'csrf_token': token, **data})

    def test_customer_forms_ask_only_for_email(self):
        for path in ('/register', '/login', '/pro/login'):
            form = self.client.get(path).data
            self.assertIn(b'name="email"', form)
            for field in ('phone', 'recovery_email', 'city', 'display_name', 'siret', 'password'):
                self.assertNotIn(f'name="{field}"'.encode(), form)
        self.assertEqual(self.client.get('/verify-code').status_code, 404)
        self.assertEqual(self.client.get('/account-recovery').status_code, 404)
        self.assertEqual(self.client.get('/choose-name').status_code, 404)

    def test_otp_request_sends_the_pkce_challenge_and_return_url(self):
        with patch('app.auth_settings', return_value=('https://project.supabase.co', 'test-key')):
            with patch('app.httpx.post') as post:
                request_email_link(self.EMAIL, register=True, verifier='verifier')
        challenge = base64.urlsafe_b64encode(hashlib.sha256(b'verifier').digest()).decode().rstrip('=')
        post.assert_called_once_with(
            'https://project.supabase.co/auth/v1/otp', headers={'apikey': 'test-key'},
            params={'redirect_to': self.CALLBACK},
            json={'email': self.EMAIL, 'create_user': True,
                  'code_challenge': challenge, 'code_challenge_method': 's256'}, timeout=10,
        )

    def test_pro_email_change_uses_authenticated_pkce_request_and_return_url(self):
        response = self.provider_response(200)
        with patch('app.auth_settings', return_value=('https://project.supabase.co', 'test-key')):
            with patch('app.auth_http') as client:
                client.return_value.put.return_value = response
                request_pro_email_change('access', self.EMAIL, 'verifier')
        challenge = base64.urlsafe_b64encode(hashlib.sha256(b'verifier').digest()).decode().rstrip('=')
        client.return_value.put.assert_called_once_with(
            'https://project.supabase.co/auth/v1/user',
            headers={'apikey': 'test-key', 'Authorization': 'Bearer access'},
            params={'redirect_to': self.CALLBACK},
            json={'email': self.EMAIL, 'code_challenge': challenge, 'code_challenge_method': 's256'},
        )

    def test_registration_collects_customer_profile_once_before_showing_cards(self):
        self.assertEqual(self.client.get('/home').location, '/login')
        response = self.post('/register', email='  Alex@EXAMPLE.org  ')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Check your email', response.data)
        self.assertIn(b'Open it in this browser', response.data)
        self.assertEqual(self.send.call_args.args, (self.EMAIL,))
        self.assertTrue(self.send.call_args.kwargs['register'])
        verifier = self.send.call_args.kwargs['verifier']
        self.assertEqual(self.client.get('/home').location, '/login')
        result = self.client.get('/auth/confirm?code=auth-code&next=https://example.com')
        self.assertEqual(result.location, '/home')
        self.assertEqual(result.headers['Referrer-Policy'], 'no-referrer')
        self.auth.exchange_code_for_session.assert_called_once_with({
            'auth_code': 'auth-code', 'code_verifier': verifier,
        })
        qr = loyalty.program_qr(self.database, 'bakery', 'My Card')
        self.assertEqual(self.client.get(result.location).location, '/account')
        setup = self.client.get('/account')
        self.assertIn(b'Preferred name', setup.data)
        self.assertIn(b'City of residence', setup.data)
        self.assertNotIn(b'Sign-in email', setup.data)
        self.assertEqual(self.post('/loyalty/scan', qr=qr).status_code, 403)
        self.assertEqual(self.post('/account', city_code='69123').status_code, 400)
        self.assertEqual(self.post('/account', display_name='Alex', city='Lyon').status_code, 400)
        self.update_metadata.assert_not_called()
        lyon = {'code': '69123', 'nom': 'Lyon', 'codesPostaux': ['69001']}
        with patch('app.french_cities', return_value={'69123': lyon}):
            self.assertEqual(self.post('/account', display_name=' Alex ', city_code='69123').location, '/home')
        expected = {'display_name': 'Alex', 'city': 'Lyon', 'city_code': '69123',
                    'customer_profile_completed': True}
        self.update_metadata.assert_called_once_with('access', expected)
        self.user.user_metadata = expected
        self.assertEqual(self.post('/logout').location, '/login')
        self.post('/login', email=self.EMAIL)
        self.assertEqual(self.client.get('/auth/confirm?code=login-code').location, '/home')
        home = self.client.get('/home')
        self.assertIn(b'<h1>Welcome, Alex</h1>', home.data)
        self.assertEqual(home.status_code, 200)
        self.assertEqual(self.post('/loyalty/scan', qr=qr).json['name'], 'My Card')
        self.assertEqual(self.client.get('/auth/confirm?code=login-code').status_code, 400)
        self.assertEqual(self.auth.exchange_code_for_session.call_count, 2)

    def test_shop_link_resumes_after_email_confirmation_and_profile_setup(self):
        raw_qr = loyalty.program_qr(self.database, 'bakery', 'My Card')
        code = raw_qr.removeprefix(loyalty.QR_PREFIX)
        path = f'/join/{code}'
        landing = self.client.get(path)
        self.assertIn(b'My Card', landing.data)
        self.assertIn(b'Send sign-in link', landing.data)
        self.assertEqual(self.client.get('/join/unknown').status_code, 404)
        self.assertFalse(loyalty.cards_for(self.database, self.user.id))
        sent = self.post(path, email=self.EMAIL)
        self.assertIn(b'Check your email', sent.data)
        self.assertTrue(self.send.call_args.kwargs['register'])
        confirm = self.client.get('/auth/confirm?code=auth-code')
        self.assertEqual(confirm.location, '/home')
        self.assertEqual(self.client.get('/home').location, '/account')
        self.assertFalse(loyalty.cards_for(self.database, self.user.id))
        with patch('app.french_cities', return_value={'69123': {'nom': 'Lyon'}}):
            self.assertEqual(self.post('/account', display_name='Alex', city_code='69123').location, '/home')
        self.user.user_metadata = {'customer_profile_completed': True}
        home = self.client.get('/home')
        cards = loyalty.cards_for(self.database, self.user.id)
        self.assertEqual(len(cards), 1)
        self.assertIn(f'data-initial-card="{cards[0]["id"]}"'.encode(), home.data)
        self.assertNotIn(b'data-initial-card', self.client.get('/home').data)
        result = self.client.get(path, follow_redirects=True)
        self.assertEqual(result.status_code, 200)
        self.assertIn(f'data-initial-card="{cards[0]["id"]}"'.encode(), result.data)
        self.assertNotIn(b'Add loyalty card', result.data)
        self.assertEqual(len(loyalty.cards_for(self.database, self.user.id)), 1)
        self.send.assert_called_once()

    def test_signed_in_shop_scan_opens_card_and_creates_it_only_once(self):
        self.user.user_metadata = {'customer_profile_completed': True}
        self.post('/login', email=self.EMAIL)
        self.assertEqual(self.client.get('/auth/confirm?code=login-code').location, '/home')
        self.send.reset_mock()
        qr = loyalty.program_qr(self.database, 'bakery', 'My Card')
        path = '/join/' + qr.removeprefix(loyalty.QR_PREFIX)

        self.client.head(path)
        self.client.get('/home')
        self.assertEqual(loyalty.cards_for(self.database, self.user.id), [])
        first = self.client.get(path, follow_redirects=True)
        cards = loyalty.cards_for(self.database, self.user.id)
        self.assertEqual(len(cards), 1)
        card_id = cards[0]['id']
        self.assertIn(f'data-initial-card="{card_id}"'.encode(), first.data)
        qr_url = self.client.get(f'/loyalty/cards/{UUID(card_id)}').json['qr_url']
        self.assertEqual(self.client.get(qr_url).mimetype, 'image/png')
        second = self.client.get(path, follow_redirects=True)
        self.assertIn(f'data-initial-card="{card_id}"'.encode(), second.data)
        self.assertEqual(loyalty.cards_for(self.database, self.user.id), cards)
        self.send.assert_not_called()

    def test_bad_confirmation_keeps_the_link_to_the_shop(self):
        path = '/join/' + loyalty.program_qr(self.database, 'bakery', 'My Card').removeprefix(loyalty.QR_PREFIX)
        self.post(path, email=self.EMAIL)
        response = self.client.get('/auth/confirm')
        self.assertEqual(response.status_code, 400)
        self.assertIn(f'href="{path}"'.encode(), response.data)

    def test_login_does_not_create_users_or_disclose_unknown_address(self):
        known = self.post('/login', email=self.EMAIL)
        self.assertFalse(self.send.call_args.kwargs['register'])
        self.send.return_value = self.provider_response(422, error_code='otp_disabled')
        unknown = self.post('/login', email=self.EMAIL)
        self.assertEqual(known.status_code, unknown.status_code)
        self.assertEqual(known.data, unknown.data)

    def test_bad_input_and_csrf_do_not_send_links(self):
        self.assertEqual(self.client.post('/register', data={'email': self.EMAIL}).status_code, 400)
        for email in ('', 'bad', self.EMAIL + 'a' * 255):
            self.assertEqual(self.post('/register', email=email).status_code, 400)
        self.send.assert_not_called()

    def test_email_errors_are_safe_and_preserve_the_last_working_link(self):
        self.post('/login', email=self.EMAIL)
        self.send.return_value = self.provider_response(500, msg='private upstream error')
        failed = self.post('/register', email='other@example.org')
        self.assertEqual(failed.status_code, 502)
        self.assertNotIn(b'private upstream error', failed.data)
        self.send.return_value = self.provider_response(429)
        self.assertEqual(self.post('/login', email=self.EMAIL).status_code, 429)
        self.assertEqual(self.client.get('/auth/confirm?code=auth-code').location, '/home')

    def test_callback_requires_matching_browser_and_verified_email(self):
        self.post('/login', email=self.EMAIL)
        other = app.test_client()
        self.assertEqual(other.get('/auth/confirm?code=auth-code').status_code, 400)
        self.assertEqual(self.client.get('/auth/confirm').status_code, 400)
        self.auth.exchange_code_for_session.assert_not_called()
        self.auth.exchange_code_for_session.side_effect = AuthApiError('Bad code', 400, 'bad_code_verifier')
        self.assertEqual(self.client.get('/auth/confirm?code=auth-code').status_code, 400)
        self.auth.exchange_code_for_session.side_effect = None
        self.user.email_confirmed_at = None
        self.assertEqual(self.client.get('/auth/confirm?code=auth-code').status_code, 400)
        self.user.email_confirmed_at = '2026-01-01'
        self.user.email = 'other@example.org'
        self.assertEqual(self.client.get('/auth/confirm?code=auth-code').status_code, 400)
        self.assertEqual(self.client.get('/home').location, '/login')

    def test_expired_pending_link_never_reaches_supabase(self):
        self.post('/login', email=self.EMAIL)
        with self.client.session_transaction() as session:
            session['email_auth'] = {**session['email_auth'], 'expires': 0}
        self.assertEqual(self.client.get('/auth/confirm?code=auth-code').status_code, 400)
        self.auth.exchange_code_for_session.assert_not_called()

    def test_email_attempt_limit_is_shared_across_browser_sessions(self):
        for _ in range(5):
            self.assertEqual(self.post('/login', email=self.EMAIL).status_code, 200)
        self.assertEqual(self.post('/register', client=app.test_client(), email=self.EMAIL.upper()).status_code, 429)
        self.assertEqual(self.send.call_count, 5)

    def test_account_keeps_name_and_city_optional_and_sign_in_email_readonly(self):
        self.assertEqual(self.client.get('/account').location, '/login')
        self.user.user_metadata = {'customer_profile_completed': True}
        self.post('/login', email=self.EMAIL)
        self.client.get('/auth/confirm?code=auth-code')
        page = self.client.get('/account')
        self.assertIn(b'Sign-in email', page.data)
        self.assertIn(self.EMAIL.encode(), page.data)
        self.assertEqual(self.post('/account', email='other@example.org').location, '/home')
        self.update_metadata.assert_called_once_with('access', {
            'display_name': '', 'city': '', 'city_code': '', 'customer_profile_completed': True,
        })
        lyon = {'code': '69123', 'nom': 'Lyon', 'codesPostaux': ['69001']}
        with patch('app.french_cities', return_value={'69123': lyon}):
            self.assertEqual(self.client.get('/api/cities?q=69001').json[0]['label'], 'Lyon (69001)')
            self.assertEqual(self.post('/account', display_name=' Alex ', city='Wrong city', city_code='69123').location, '/home')
        self.update_metadata.assert_called_with('access', {
            'display_name': 'Alex', 'city': 'Lyon', 'city_code': '69123', 'customer_profile_completed': True,
        })

    def sign_in(self, path='/login'):
        self.user.user_metadata = {'customer_profile_completed': True}
        self.post(path, email=self.EMAIL)
        self.client.get('/auth/confirm?code=login-code')
        with self.client.session_transaction() as session:
            self.assertNotIn('access_token', session)
            self.assertNotIn('refresh_token', session)
            return session['auth_session_id']

    def expired_access_token(self, token):
        if token == 'access':
            raise AuthApiError('JWT expired', 401, 'bad_jwt')
        return SimpleNamespace(user=self.user)

    def set_refreshed_tokens(self):
        self.auth.get_user.side_effect = self.expired_access_token
        self.auth.refresh_session.return_value = SimpleNamespace(
            session=SimpleNamespace(access_token='new-access', refresh_token='new-refresh'),
        )

    def test_expired_access_token_refreshes_both_tokens_with_the_same_browser_session(self):
        session_id = self.sign_in()
        self.set_refreshed_tokens()
        self.assertEqual(self.client.get('/home').status_code, 200)
        self.auth.refresh_session.assert_called_once_with('refresh')
        with self.client.session_transaction() as session:
            self.assertEqual(session['auth_session_id'], session_id)
        record = auth_sessions.get(auth_session_path(), session_id)
        self.assertEqual((record['access_token'], record['refresh_token']), ('new-access', 'new-refresh'))
        self.assertEqual(self.client.get('/home').status_code, 200)
        self.auth.refresh_session.assert_called_once()

    def test_network_failure_preserves_tokens_and_recovers_on_the_next_request(self):
        session_id = self.sign_in()
        self.auth.get_user.side_effect = httpx.ConnectError('Supabase temporarily unavailable')
        outage = self.client.get('/home')
        self.assertEqual(outage.status_code, 503)
        self.auth.refresh_session.assert_not_called()
        with self.client.session_transaction() as session:
            self.assertEqual(session['auth_session_id'], session_id)
        self.set_refreshed_tokens()
        self.auth.refresh_session.side_effect = httpx.ReadTimeout('Temporary network error')
        response = self.post('/loyalty/scan', qr='invalid')
        self.assertEqual(response.status_code, 503)
        self.assertIn('try again', response.json['error'])
        record = auth_sessions.get(auth_session_path(), session_id)
        self.assertEqual((record['access_token'], record['refresh_token']), ('access', 'refresh'))
        self.auth.refresh_session.side_effect = None
        self.assertEqual(self.client.get('/home').status_code, 200)

    def test_revoked_refresh_token_requires_login(self):
        session_id = self.sign_in('/pro/login')
        self.auth.get_user.side_effect = self.expired_access_token
        self.auth.refresh_session.side_effect = AuthApiError('Revoked', 400, 'refresh_token_not_found')
        self.assertEqual(self.client.get('/pro').location, '/pro/login')
        self.assertIsNone(auth_sessions.get(auth_session_path(), session_id))
        with self.client.session_transaction() as session:
            self.assertNotIn('auth_session_id', session)

    def test_pro_expires_earlier_even_after_signing_in_as_a_customer(self):
        session_id = self.sign_in()
        record = auth_sessions.get(auth_session_path(), session_id)
        self.assertEqual(record['expires_at'] - record['pro_expires_at'], 83 * 86400)
        with auth_sessions.database(auth_session_path()) as connection:
            connection.execute("UPDATE browser_sessions SET pro_expires_at = 0 WHERE id = ?", (session_id,))
        self.assertEqual(self.client.get('/pro').location, '/pro/login')
        self.assertEqual(self.client.get('/pro/login').status_code, 200)
        self.assertEqual(self.client.get('/home').status_code, 200)
        new_session_id = self.sign_in('/pro/login')
        self.assertNotEqual(session_id, new_session_id)
        self.assertIsNone(auth_sessions.get(auth_session_path(), session_id))
        record = auth_sessions.get(auth_session_path(), new_session_id)
        self.assertEqual(record['expires_at'], record['pro_expires_at'])
        with auth_sessions.database(auth_session_path()) as connection:
            connection.execute("UPDATE browser_sessions SET expires_at = 0 WHERE id = ?", (new_session_id,))
        self.assertEqual(self.client.get('/home').location, '/login')
        self.auth.refresh_session.assert_not_called()

    def test_concurrent_requests_refresh_the_same_session_only_once(self):
        session_id = self.sign_in()
        cookie = self.client.get_cookie('session').value
        requests_started = Barrier(2)
        renewal_started = Event()
        finish_renewal = Event()

        def verify(token):
            if token == 'access':
                requests_started.wait(timeout=3)
            return self.expired_access_token(token)

        def refresh(_token):
            renewal_started.set()
            self.assertTrue(finish_renewal.wait(timeout=3))
            return SimpleNamespace(session=SimpleNamespace(access_token='new-access', refresh_token='new-refresh'))

        self.auth.get_user.side_effect = verify
        self.auth.refresh_session.side_effect = refresh

        def open_home():
            client = app.test_client()
            client.set_cookie('session', cookie)
            return client.get('/home').status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = [pool.submit(open_home) for _ in range(2)]
            self.assertTrue(renewal_started.wait(timeout=3))
            finish_renewal.set()
            self.assertEqual([request.result(timeout=5) for request in requests], [200, 200])
        self.auth.refresh_session.assert_called_once_with('refresh')
        self.assertEqual(auth_sessions.get(auth_session_path(), session_id)['refresh_token'], 'new-refresh')

    def test_logout_revokes_the_session_even_if_a_refresh_is_in_flight(self):
        session_id = self.sign_in()
        cookie = self.client.get_cookie('session').value
        renewal_started = Event()
        finish_renewal = Event()

        def refresh(_token):
            renewal_started.set()
            self.assertTrue(finish_renewal.wait(timeout=3))
            return SimpleNamespace(session=SimpleNamespace(access_token='new-access', refresh_token='new-refresh'))

        self.auth.get_user.side_effect = self.expired_access_token
        self.auth.refresh_session.side_effect = refresh
        second = app.test_client()
        second.set_cookie('session', cookie)
        with ThreadPoolExecutor(max_workers=1) as pool:
            request = pool.submit(second.get, '/home')
            self.assertTrue(renewal_started.wait(timeout=3))
            try:
                self.assertEqual(self.post('/logout').location, '/login')
            finally:
                finish_renewal.set()
            self.assertEqual(request.result(timeout=5).location, '/login')
        self.assertIsNone(auth_sessions.get(auth_session_path(), session_id))

    def test_legacy_cookie_migrates_once_and_cannot_reopen_a_logged_out_session(self):
        self.user.user_metadata = {'customer_profile_completed': True}
        with self.client.session_transaction() as session:
            session.update(access_token='access', refresh_token='refresh', _permanent=True)
        previous_cookie = self.client.get_cookie('session').value
        self.assertEqual(self.client.get('/home').status_code, 200)
        with self.client.session_transaction() as session:
            self.assertNotIn('refresh_token', session)
            self.assertTrue(session['auth_session_id'].startswith('legacy-'))
        self.post('/logout')
        self.client.set_cookie('session', previous_cookie)
        self.assertEqual(self.client.get('/home').location, '/login')

    def test_previews_are_development_only(self):
        for path in ('/preview/home', '/preview/account'):
            self.assertEqual(self.client.get(path).status_code, 404)
        with patch.dict(app.config, DEBUG=True):
            for path in ('/preview/home', '/preview/account'):
                self.assertEqual(self.client.get(path).status_code, 200)
            self.assertEqual(self.client.get('/home').location, '/login')
