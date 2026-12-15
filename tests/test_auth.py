import base64
import hashlib
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch
from uuid import UUID

import httpx
from supabase_auth.errors import AuthApiError

from app import app, auth_session_path, request_email_link, request_password_email, request_pro_email_change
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

    def test_customer_and_pro_forms_offer_google_and_password(self):
        for path in ('/register', '/login', '/pro/login'):
            form = self.client.get(path).data
            self.assertIn(b'name="email"', form)
            self.assertIn(b'Continue with Google', form)
            self.assertIn(b'name="password"', form)
            self.assertEqual(b'name="confirm_password"' in form, path == '/register')
            self.assertEqual(b'Forgot password?' in form, path != '/register')
            for field in ('phone', 'recovery_email', 'city', 'display_name', 'siret'):
                self.assertNotIn(f'name="{field}"'.encode(), form)
        self.assertEqual(self.client.get('/verify-code').status_code, 404)
        self.assertEqual(self.client.get('/account-recovery').status_code, 404)
        self.assertEqual(self.client.get('/choose-name').status_code, 404)

    @patch('app.request_password_email')
    def test_signed_in_customer_can_register_with_another_email(self, send):
        previous = self.sign_in()
        landing = self.client.get('/')
        self.assertIn(b'href="/login">Log in', landing.data)
        self.assertIn(b'href="/register">Register', landing.data)
        self.assertEqual(self.client.get('/login').location, '/home')
        registration = self.client.get('/register')
        self.assertEqual(registration.status_code, 200)
        self.assertIn(b'Use a different email to create another account.', registration.data)
        self.assertIn(b'Back to my cards', registration.data)
        self.assertIn(b'name="confirm_password"', registration.data)
        password = {'password': 'valid-new-password', 'confirm_password': 'valid-new-password'}
        self.assertEqual(self.post('/register', email=self.EMAIL.upper(), **password).status_code, 400)
        send.assert_not_called()

        new_user = SimpleNamespace(
            id='new-customer', email='new@example.org', email_confirmed_at='2026-01-01', user_metadata={},
        )
        self.assertEqual(self.post('/register', email=new_user.email, **password).status_code, 200)
        self.assertEqual(send.call_args.args[0], new_user.email)
        self.assertEqual(self.client.get('/home').status_code, 200)
        self.assertIsNotNone(auth_sessions.get(auth_session_path(), previous))
        self.auth.exchange_code_for_session.return_value = SimpleNamespace(
            user=new_user, session=SimpleNamespace(access_token='new-access', refresh_token='new-refresh'),
        )
        self.auth.get_user.side_effect = lambda token: SimpleNamespace(
            user=new_user if token == 'new-access' else self.user,
        )
        self.assertEqual(self.client.get('/auth/confirm?code=new-customer-code').location, '/home')
        self.assertIsNone(auth_sessions.get(auth_session_path(), previous))
        self.assertEqual(self.client.get('/home').location, '/account')

    @patch('app.google_authorize_url', return_value='https://auth.example.org/authorize')
    def test_signed_in_customer_can_register_with_another_google_account(self, authorize):
        previous = self.sign_in()
        self.user.identities = [SimpleNamespace(provider='google')]
        self.assertEqual(self.post('/register', action='google').status_code, 303)
        response = self.client.get('/auth/confirm?code=current-google-account')
        self.assertEqual(response.status_code, 409)
        self.assertIn(b'Use a different email to register.', response.data)
        self.assertIn(b'href="/register"', response.data)
        self.assertIsNotNone(auth_sessions.get(auth_session_path(), previous))
        self.assertEqual(self.client.get('/home').status_code, 200)

        other_user = SimpleNamespace(
            id='second-google-customer', email='new-google@example.org',
            email_confirmed_at='2026-01-01', user_metadata={},
        )
        self.auth.exchange_code_for_session.return_value = SimpleNamespace(
            user=other_user, session=SimpleNamespace(access_token='other-access', refresh_token='other-refresh'),
        )
        self.assertEqual(self.post('/register', action='google').status_code, 303)
        self.assertEqual(self.client.get('/auth/confirm?code=other-google-account').location, '/home')
        self.assertEqual(loyalty.account_type(self.database, other_user.id), 'customer')
        self.assertIsNone(auth_sessions.get(auth_session_path(), previous))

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

    def test_password_emails_send_the_pkce_challenge(self):
        challenge = base64.urlsafe_b64encode(hashlib.sha256(b'verifier').digest()).decode().rstrip('=')
        with patch('app.auth_settings', return_value=('https://project.supabase.co', 'test-key')):
            with patch('app.auth_http') as client:
                for endpoint, password in (('signup', 'valid-long-password'), ('recover', None)):
                    request_password_email(self.EMAIL, 'verifier', password=password)
                    details = {'email': self.EMAIL, 'code_challenge': challenge, 'code_challenge_method': 's256'}
                    if password is not None:
                        details['password'] = password
                    client.return_value.post.assert_called_with(
                        f'https://project.supabase.co/auth/v1/{endpoint}', headers={'apikey': 'test-key'},
                        params={'redirect_to': self.CALLBACK}, json=details,
                    )

    def test_google_is_enabled_and_preserves_the_offer_chosen_from_checkout(self):
        checkout = loyalty.save_merchant_program(self.database, 'merchant', 'Bakery', 10, 'Bread')
        code = loyalty.save_merchant_program(self.database, 'merchant', 'Lunch', 5, 'Sandwich', new=True)
        path = f'/join/offer/{code}?mode=login'
        self.assertIn(f'href="/join/offer/{code}"'.encode(), self.client.get(f'/join/{checkout}').data)
        with patch('app.auth_settings', return_value=('https://project.supabase.co', 'test-key')):
            with patch('app.auth_http') as client:
                client.return_value.get.return_value = self.provider_response(200, external={'google': False})
                self.assertEqual(self.post(path, action='google').status_code, 503)
                client.return_value.get.return_value = self.provider_response(200, external={'google': True})
                start = self.post(path, action='google')
        self.assertEqual(start.status_code, 303)
        redirect_url = urlsplit(start.location)
        self.assertEqual(redirect_url.path, '/auth/v1/authorize')
        with self.client.session_transaction() as browser:
            verifier = browser['email_auth']['verifier']
        query = parse_qs(redirect_url.query)
        self.assertEqual(query['provider'], ['google'])
        self.assertEqual(query['redirect_to'], [self.CALLBACK])
        self.assertEqual(query['code_challenge_method'], ['s256'])
        self.assertEqual(query['prompt'], ['select_account'])
        self.assertEqual(query['code_challenge'], [
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('='),
        ])
        self.assertEqual(app.test_client().get('/auth/confirm?code=google-code').status_code, 400)
        self.auth.exchange_code_for_session.assert_not_called()
        self.assertEqual(self.client.get('/auth/confirm?code=google-code').location, '/home')
        with self.client.session_transaction() as browser:
            self.assertEqual(browser['join_code'], code)

    def test_google_pro_registration_requires_siret_and_keeps_existing_business(self):
        details = {'siret': '12345678901234', 'name': 'Bakery', 'trade_name': ''}
        with patch('app.google_authorize_url', return_value='https://auth.example.org/authorize') as authorize:
            with patch('app.business_registry.verify_siret', side_effect=ValueError('Enter your SIRET.')):
                self.assertEqual(self.post('/pro/register', action='google').status_code, 400)
            authorize.assert_not_called()
            with patch('app.business_registry.verify_siret', return_value=details):
                self.assertEqual(self.post('/pro/register', action='google', siret=details['siret']).status_code, 303)
            self.assertEqual(self.client.get('/auth/confirm?code=google').location, '/pro')
            self.assertEqual(loyalty.merchant_profile(self.database, self.user.id)['siret'], details['siret'])
            card_setup = self.client.get('/pro')
            self.assertIn(b'Create your loyalty card', card_setup.data)
            self.assertNotIn(b'Log out', card_setup.data)
            self.assertIn(b'action="/pro/logout"', self.client.get('/pro/settings').data)
            self.post('/pro/logout')
            with patch('app.business_registry.verify_siret', return_value={**details, 'siret': '98765432109876'}):
                self.assertEqual(self.post('/pro/register', action='google', siret='98765432109876').status_code, 303)
            self.assertEqual(self.client.get('/auth/confirm?code=google-again').location, '/pro')
            self.assertEqual(loyalty.merchant_profile(self.database, self.user.id)['siret'], details['siret'])

    @patch('app.google_authorize_url', return_value='https://auth.example.org/authorize')
    def test_existing_google_merchant_cannot_sign_in_as_customer_or_join_from_qr(self, authorize):
        details = {'siret': '12345678901234', 'name': 'Bakery', 'trade_name': ''}
        loyalty.save_merchant_profile(self.database, self.user.id, self.EMAIL, details)
        code = loyalty.program_qr(self.database, 'bakery', 'Bakery').removeprefix(loyalty.QR_PREFIX)
        join_url = f'/join/{code}'
        self.post('/pro/login', action='google')
        self.assertEqual(self.client.get('/auth/confirm?code=pro-google').location, '/pro')
        self.assertIn(b'Email address', self.client.get('/login').data)
        self.assertEqual(self.client.get('/account').location, '/login')

        for endpoint in ('/login', '/register', join_url):
            self.assertEqual(self.post(endpoint, action='google').status_code, 303)
            result = self.client.get('/auth/confirm?code=wrong-space')
            self.assertEqual(result.status_code, 403)
            self.assertIn(b'This email belongs to a Pro account.', result.data)
            self.assertIn(f'href="{endpoint}"'.encode(), result.data)
        self.auth.sign_in_with_password.return_value = self.auth.exchange_code_for_session.return_value
        password_attempt = self.post('/login', email=self.EMAIL, password='valid-long-password')
        self.assertIn(b'This email belongs to a Pro account.', password_attempt.data)
        self.assertEqual(loyalty.cards_for(self.database, self.user.id), [])
        self.assertEqual(self.client.get('/pro/login').location, '/pro')

        customer = SimpleNamespace(
            id='personal', email='personal@example.org', email_confirmed_at='2026-01-01',
            user_metadata={'display_name': 'Alex', 'customer_profile_completed': True},
        )
        self.auth.exchange_code_for_session.return_value = SimpleNamespace(
            user=customer, session=SimpleNamespace(access_token='personal-access', refresh_token='personal-refresh'),
        )
        self.auth.get_user.side_effect = lambda token: SimpleNamespace(
            user=customer if token == 'personal-access' else self.user,
        )
        self.post(join_url, action='google')
        self.assertEqual(self.client.get('/auth/confirm?code=personal-google').location, '/home')
        self.assertEqual(self.client.get('/home').status_code, 200)
        self.assertEqual(len(loyalty.cards_for(self.database, customer.id)), 1)
        self.assertEqual(self.client.get('/pro/login').location, '/pro')
        with self.client.session_transaction() as browser:
            merchant_session = browser['pro_auth_session_id']
        self.post('/pro/logout')
        self.assertIsNone(auth_sessions.get(auth_session_path(), merchant_session))
        self.assertEqual(self.client.get('/home').status_code, 200)
        self.assertEqual(self.client.get('/pro/login').status_code, 200)
        self.post('/logout')
        self.assertEqual(self.client.get('/home').location, '/login')

    @patch('app.google_authorize_url', return_value='https://auth.example.org/authorize')
    @patch('app.business_registry.verify_siret', return_value={'siret': '12345678901234'})
    def test_google_customer_email_is_reserved_before_profile_setup(self, registry, authorize):
        self.post('/register', action='google')
        self.assertEqual(self.client.get('/auth/confirm?code=customer-google').location, '/home')
        self.assertEqual(self.client.get('/home').location, '/account')
        self.assertEqual(self.client.get('/pro').location, '/pro/login')
        self.post('/pro/register', action='google', siret='12345678901234')
        result = self.client.get('/auth/confirm?code=wrong-space')
        self.assertEqual(result.status_code, 403)
        self.assertIn(b'This email belongs to a customer account.', result.data)
        self.assertIsNone(loyalty.merchant_profile(self.database, self.user.id))
        self.assertEqual(self.client.get('/home').location, '/account')

    def test_legacy_merchant_session_cannot_open_customer_account(self):
        loyalty.save_merchant_profile(self.database, self.user.id, self.EMAIL, {'siret': '12345678901234'})
        self.user.user_metadata = {'customer_profile_completed': True}
        session_id = auth_sessions.create(
            auth_session_path(), 'access', 'refresh', expires_at=4102444800, pro_expires_at=4102444800,
        )
        with self.client.session_transaction() as browser:
            browser['auth_session_id'] = session_id
        self.assertEqual(self.client.get('/login').status_code, 200)
        self.assertEqual(self.client.get('/account').location, '/login')
        self.assertEqual(self.client.get('/pro/login').location, '/pro')
        with self.client.session_transaction() as browser:
            self.assertEqual(browser['pro_auth_session_id'], session_id)
            self.assertNotIn('auth_session_id', browser)

    def test_password_signup_checks_confirmation_and_waits_for_verified_email(self):
        with patch('app.request_password_email') as send:
            data = {'email': self.EMAIL, 'password': 'valid-long-password'}
            self.assertEqual(self.post('/register', **data, confirm_password='bad-mismatch').status_code, 400)
            send.assert_not_called()
            response = self.post('/register', **data, confirm_password=data['password'])
        self.assertIn(b'confirmation link', response.data)
        self.assertEqual(send.call_args.kwargs['password'], data['password'])
        self.assertEqual(self.client.get('/home').location, '/login')
        self.assertEqual(self.client.get('/auth/confirm?code=signup-code').location, '/home')

    def test_password_login_returns_to_the_scanned_shop_and_requires_verified_email(self):
        shop = loyalty.program_qr(self.database, 'bakery', 'My Card').removeprefix(loyalty.QR_PREFIX)
        path = f'/join/{shop}?mode=login'
        self.auth.sign_in_with_password.return_value = self.auth.exchange_code_for_session.return_value
        self.user.email_confirmed_at = None
        self.assertEqual(self.post(path, email=self.EMAIL, password='valid-long-password').status_code, 401)
        self.user.email_confirmed_at = '2026-01-01'
        self.assertEqual(self.post(path, email=self.EMAIL, password='valid-long-password').location, '/home')
        with self.client.session_transaction() as browser:
            self.assertEqual(browser['join_code'], shop)

    def test_password_recovery_is_same_browser_and_cannot_open_an_account(self):
        with patch('app.request_password_email'):
            page = self.post('/forgot-password?pro=1', email=self.EMAIL)
        self.assertIn(b'password reset link', page.data)
        self.assertEqual(app.test_client().get('/auth/confirm?code=recovery').status_code, 400)
        self.assertEqual(self.client.get('/auth/confirm?code=recovery').location, '/reset-password')
        self.assertEqual(self.client.get('/pro').location, '/pro/login')
        self.assertEqual(self.client.get('/home').location, '/login')
        self.assertIn(b'Choose a new password', self.client.get('/reset-password').data)
        with patch('app.auth_settings', return_value=('https://project.supabase.co', 'test-key')):
            with patch('app.auth_http') as client:
                result = self.post('/reset-password', password='new-long-password', confirm_password='new-long-password')
        self.assertEqual(result.location, '/pro/login')
        client.return_value.put.assert_called_once_with(
            'https://project.supabase.co/auth/v1/user', json={'password': 'new-long-password'},
            headers={'apikey': 'test-key', 'Authorization': 'Bearer access'},
        )
        self.assertEqual(self.client.get('/reset-password').location, '/forgot-password')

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
        self.assertNotIn(b'Log out', setup.data)
        self.assertEqual(self.post('/loyalty/scan', qr=qr).status_code, 403)
        invalid_setup = self.post('/account', city_code='69123')
        self.assertEqual(invalid_setup.status_code, 400)
        self.assertIn(b'aria-invalid="true" aria-describedby="display-name-error"', invalid_setup.data)
        self.assertEqual(self.post('/account', display_name='Alex', city='Lyon').status_code, 400)
        self.update_metadata.assert_not_called()
        lyon = {'code': '69123', 'nom': 'Lyon', 'codesPostaux': ['69001']}
        with patch('app.french_cities', return_value={'69123': lyon}):
            self.assertEqual(self.post('/account', display_name=' Alex ', city_code='69123').location, '/home')
        expected = {'display_name': 'Alex', 'city': 'Lyon', 'city_code': '69123',
                    'customer_profile_completed': True}
        self.update_metadata.assert_called_once_with('access', expected)
        self.user.user_metadata = expected
        self.assertIn(b'action="/logout"', self.client.get('/settings').data)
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
        self.assertIn(b'Continue with Google', landing.data)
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

    def test_customer_settings_requires_name_and_city_and_keeps_sign_in_email_readonly(self):
        self.assertEqual(self.client.get('/account').location, '/login')
        self.user.user_metadata = {
            'display_name': 'Alex', 'city': 'Paris', 'city_code': '75056',
            'customer_profile_completed': True,
        }
        self.post('/login', email=self.EMAIL)
        self.client.get('/auth/confirm?code=auth-code')
        page = self.client.get('/settings').get_data(as_text=True)
        self.assertIn('Sign-in email', page)
        self.assertIn(self.EMAIL, page)
        self.assertRegex(page, r'<input\b[^>]*name="display_name"[^>]*value="Alex" required')
        self.assertRegex(page, r'<input\b[^>]*name="city"[^>]*value="Paris" required')
        self.assertNotIn('(optional)', page)
        missing_name = self.post('/settings', display_name='   ', city='Paris', city_code='75056')
        self.assertEqual(missing_name.status_code, 400)
        self.assertIn(b'aria-invalid="true" aria-describedby="display-name-error"', missing_name.data)
        self.assertIn(b'id="display-name-error" class="auth-field-error" aria-live="polite">Enter the name',
                      missing_name.data)
        missing_city = self.post('/settings', display_name='Alex')
        self.assertEqual(missing_city.status_code, 400)
        self.assertIn(b'aria-describedby="city-error city-status"', missing_city.data)
        self.assertIn(b'id="city-error" class="auth-field-error" aria-live="polite">Select a city from the list.',
                      missing_city.data)
        lyon = {'code': '69123', 'nom': 'Lyon', 'codesPostaux': ['69001']}
        with patch('app.french_cities', return_value={'69123': lyon}):
            self.assertEqual(self.client.get('/api/cities?q=69001').json[0]['label'], 'Lyon (69001)')
            invalid_city = self.post('/settings', display_name='Alex', city='Lyon', city_code='00000')
            self.assertEqual(invalid_city.status_code, 400)
            self.update_metadata.assert_not_called()
            saved = self.post('/settings', display_name=' Camille ', city='Lyon (69001)', city_code='69123',
                              email='other@example.org')
            self.assertEqual(saved.location, '/settings')
        self.update_metadata.assert_called_once_with('access', {
            'display_name': 'Camille', 'city': 'Lyon', 'city_code': '69123', 'customer_profile_completed': True,
        })

    @patch('app.password_status', return_value=True)
    @patch('app.google_authorize_url', return_value='https://auth.example.org/authorize')
    def test_settings_google_link_preserves_account_and_session_method(self, authorize, password_status):
        self.user.identities = [SimpleNamespace(provider='email')]
        session_id = self.sign_in()
        self.assertIn(b'href="/settings"', self.client.get('/home').data)
        settings = self.client.get('/settings')
        self.assertIn(b'Signed in with email', settings.data)
        self.assertIn(b'Link Google account', settings.data)
        self.assertIn(b'Log out', settings.data)
        original_result = self.auth.exchange_code_for_session.return_value
        self.assertEqual(self.post('/settings', action='google').status_code, 303)
        self.assertEqual(authorize.call_args.kwargs['login_hint'], self.EMAIL)
        wrong_user = SimpleNamespace(
            id='merchant', email='shop@example.org', email_confirmed_at='2026-01-01',
            identities=[SimpleNamespace(provider='google', identity_data={'email': 'shop@example.org'})],
        )
        self.auth.exchange_code_for_session.return_value = SimpleNamespace(
            user=wrong_user, session=original_result.session,
        )
        self.assertEqual(self.client.get('/auth/confirm?code=wrong-google').location, '/settings')
        self.assertIn(b'Choose the Google account that matches', self.client.get('/settings').data)
        self.assertEqual(self.post('/settings', action='google').status_code, 303)
        self.user.identities.append(SimpleNamespace(provider='google', identity_data={'email': self.EMAIL}))
        self.auth.exchange_code_for_session.return_value = original_result
        self.assertEqual(self.client.get('/auth/confirm?code=correct-google').location, '/settings')
        result = self.client.get('/settings')
        self.assertIn(b'Google account linked.', result.data)
        self.assertIn(b'Signed in with email', result.data)
        self.assertNotIn(b'Link Google account', result.data)
        with self.client.session_transaction() as browser:
            self.assertEqual(browser['customer_auth_session_id'], session_id)

    @patch('app.auth_settings', return_value=('https://auth.example.org', 'key'))
    @patch('app.auth_http')
    def test_settings_create_and_change_password_with_server_side_confirmation(self, auth_http, auth_settings):
        self.user.identities = [SimpleNamespace(provider='google')]
        self.sign_in()
        http = auth_http.return_value
        http.post.return_value = self.provider_response(200)
        http.post.return_value.json = lambda: False
        page = self.client.get('/settings')
        self.assertIn(b'Create password', page.data)
        self.assertNotIn(b'name="current_password"', page.data)
        self.assertEqual(http.post.call_args.args[0], 'https://auth.example.org/rest/v1/rpc/sogra_has_password')
        payload = {'action': 'password', 'password': 'valid-new-password', 'confirm_password': 'valid-new-password'}
        mismatch = self.post('/settings', **{**payload, 'confirm_password': 'different-password'})
        self.assertEqual(mismatch.status_code, 400)
        self.assertIn(b'id="confirm_password-error"', mismatch.data)
        http.put.assert_not_called()
        self.assertEqual(self.post('/settings', **payload).location, '/settings')
        self.assertEqual(http.put.call_args.kwargs['json'], {'password': payload['password']})

        http.post.return_value.json = lambda: True
        page = self.client.get('/settings')
        self.assertIn(b'Change password', page.data)
        self.assertIn(b'name="current_password"', page.data)
        http.put.reset_mock()
        self.auth.sign_in_with_password.side_effect = AuthApiError('Invalid password', 400, 'invalid_credentials')
        failure = self.post('/settings', **payload, current_password='incorrect-password')
        self.assertEqual(failure.status_code, 400)
        self.assertIn(b'Your current password is incorrect.', failure.data)
        http.put.assert_not_called()
        self.auth.sign_in_with_password.side_effect = None
        self.auth.sign_in_with_password.return_value = SimpleNamespace(
            user=self.user, session=SimpleNamespace(access_token='temporary-password-proof'),
        )
        self.assertEqual(self.post('/settings', **payload, current_password='valid-old-password').location, '/settings')
        self.assertEqual(http.put.call_args.kwargs['json'], {
            'password': payload['password'], 'current_password': 'valid-old-password',
        })
        self.assertEqual(http.post.call_args.kwargs['params'], {'scope': 'local'})

    def sign_in(self, path='/login', *, email=None):
        pro = path == '/pro/login'
        if not pro:
            self.user.user_metadata = {'customer_profile_completed': True}
        self.post(path, email=email or self.EMAIL)
        self.client.get('/auth/confirm?code=login-code')
        with self.client.session_transaction() as session:
            self.assertNotIn('access_token', session)
            self.assertNotIn('refresh_token', session)
            return session['pro_auth_session_id' if pro else 'customer_auth_session_id']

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
            self.assertEqual(session['customer_auth_session_id'], session_id)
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
            self.assertEqual(session['customer_auth_session_id'], session_id)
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
            self.assertNotIn('pro_auth_session_id', session)

    def test_pro_session_expires_without_signing_out_the_customer(self):
        session_id = self.sign_in()
        record = auth_sessions.get(auth_session_path(), session_id)
        self.assertEqual(record['expires_at'] - record['pro_expires_at'], 83 * 86400)
        merchant = SimpleNamespace(
            id='merchant', email='shop@example.org', email_confirmed_at='2026-01-01', user_metadata={},
        )
        self.auth.exchange_code_for_session.return_value = SimpleNamespace(
            user=merchant, session=SimpleNamespace(access_token='pro-access', refresh_token='pro-refresh'),
        )
        self.auth.get_user.side_effect = lambda token: SimpleNamespace(
            user=merchant if token == 'pro-access' else self.user,
        )
        self.assertEqual(self.client.get('/pro').location, '/pro/login')
        pro_session_id = self.sign_in('/pro/login', email=merchant.email)
        record = auth_sessions.get(auth_session_path(), pro_session_id)
        self.assertEqual(record['expires_at'], record['pro_expires_at'])
        with auth_sessions.database(auth_session_path()) as connection:
            connection.execute("UPDATE browser_sessions SET expires_at = 0 WHERE id = ?", (pro_session_id,))
        self.assertEqual(self.client.get('/pro').location, '/pro/login')
        self.assertEqual(self.client.get('/pro/login').status_code, 200)
        self.assertEqual(self.client.get('/home').status_code, 200)
        self.assertIsNotNone(auth_sessions.get(auth_session_path(), session_id))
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
            self.assertTrue(session['customer_auth_session_id'].startswith('legacy-'))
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
