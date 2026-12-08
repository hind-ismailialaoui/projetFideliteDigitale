import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from random import Random
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from PIL import Image

import business_registry
import card_design
import loyalty
from app import app


class ProTests(unittest.TestCase):
    SIRET = '12345678901234'
    EMAIL = 'contact@example.org'
    ESTABLISHMENT = {
        'siret': SIRET, 'siren': '123456789', 'status': 'A', 'name': 'Canelle SARL',
        'trade_name': 'Maison Canelle', 'address': '10 rue de Test, 75001 Paris',
        'city': 'Paris', 'postal_code': '75001', 'activity': '10.71C',
        'creation_date': '2023-01-01', 'head_office': False,
    }

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / 'loyalty.sqlite3'
        config = patch.dict(app.config, {
            'TESTING': True,
            'DEBUG': False,
            'LOYALTY_DB': self.database,
            'EMAIL_VERIFICATION_DB': str(Path(temporary.name) / 'emails.sqlite3'),
        })
        config.start()
        self.addCleanup(config.stop)
        self.client = app.test_client()

    def post(self, path, **data):
        with self.client.session_transaction() as session:
            token = session['csrf_token']
        return self.client.post(path, data={'csrf_token': token, **data})

    def verified_user(self):
        return SimpleNamespace(
            id='merchant-1', email=self.EMAIL, email_confirmed_at='2026-01-01', user_metadata={},
        )

    def stub_confirmed_link(self, auth):
        user = self.verified_user()
        auth.return_value.exchange_code_for_session.return_value = SimpleNamespace(
            user=user, session=SimpleNamespace(access_token='access', refresh_token='refresh'),
        )
        auth.return_value.get_user.return_value = SimpleNamespace(user=user)
        return user

    @patch('app.request_email_link', return_value=httpx.Response(200))
    @patch('app.auth_client')
    def test_pro_uses_existing_email_login_and_lands_in_dashboard(self, auth, send):
        public = self.client.get('/')
        for destination in (b'/login', b'/register', b'/pro'):
            self.assertIn(b'href="' + destination + b'"', public.data)
        self.assertEqual(self.client.get('/pro').location, '/pro/login')
        login = self.client.get('/pro/login')
        self.assertIn(b'href="/pro/register"', login.data)
        self.assertEqual(self.post('/pro/login', email=self.EMAIL).status_code, 200)
        self.assertEqual(send.call_args.args, (self.EMAIL,))
        self.assertFalse(send.call_args.kwargs['register'])
        self.stub_confirmed_link(auth)
        self.assertEqual(self.client.get('/auth/confirm?code=login-code').location, '/pro')
        self.assertIn(b'Register your business', self.client.get('/pro').data)

    @patch('business_registry.find_establishment')
    @patch('app.french_cities')
    @patch('app.request_email_link', return_value=httpx.Response(200))
    @patch('app.auth_client')
    def test_pro_register_validates_siret_then_opens_dashboard_from_email(self, auth, send, cities, registry):
        self.assertNotIn(b'name="siret"', self.client.get('/register').data)
        form = self.client.get('/pro/register').data
        self.assertIn(b'name="siret"', form)
        self.assertIn(b'name="email"', form)
        self.assertNotIn(b'name="city"', form)
        self.assertNotIn(b'name="phone"', form)
        self.assertEqual(self.client.get('/pro/register/confirm').status_code, 404)
        self.assertEqual(self.post('/pro/register', siret=self.SIRET).status_code, 400)
        self.assertEqual(self.post('/pro/register', email=self.EMAIL).status_code, 400)
        registry.assert_not_called()
        registry.return_value = {**self.ESTABLISHMENT, 'status': 'F'}
        closed = self.post('/pro/register', email=self.EMAIL, siret=self.SIRET)
        self.assertEqual(closed.status_code, 400)
        self.assertIn(b'listed as closed', closed.data)
        send.assert_not_called()

        registry.return_value = self.ESTABLISHMENT
        response = self.post('/pro/register', email=self.EMAIL, siret='123 456 789 01234')
        self.assertEqual(response.status_code, 200)
        registry.assert_called_with(self.SIRET)
        send.assert_called_once()
        self.assertEqual(send.call_args.args, (self.EMAIL,))
        self.assertTrue(send.call_args.kwargs['register'])
        cities.assert_not_called()
        for value in ('Check your email', 'Maison Canelle', 'Canelle SARL', '10 rue de Test',
                      '10.71C', 'Branch', self.EMAIL, self.SIRET):
            self.assertIn(value.encode(), response.data)
        self.assertIsNone(loyalty.merchant_profile(self.database, 'merchant-1'))

        user = self.stub_confirmed_link(auth)
        self.assertEqual(self.client.get('/auth/confirm?code=register-code').location, '/pro')
        dashboard = self.client.get('/pro')
        self.assertNotIn(b'My cards', dashboard.data)
        self.assertNotIn(b'href="/home"', dashboard.data)
        self.assertNotIn(b'name="siret"', dashboard.data)
        self.assertIn(b'name="business_name"', dashboard.data)
        self.assertIn(b'value="Maison Canelle"', dashboard.data)
        profile = loyalty.merchant_profile(self.database, user.id)
        self.assertEqual(profile['siret'], self.SIRET)
        self.assertEqual(profile['email'], self.EMAIL)
        self.assertEqual(profile['establishment'], self.ESTABLISHMENT)
        self.assertIsNone(loyalty.merchant_program(self.database, user.id))
        self.assertEqual(self.post('/pro', business_name='Bakery').status_code, 303)
        self.assertEqual(loyalty.merchant_program(self.database, user.id)['name'], 'Bakery')
        self.assertEqual(registry.call_count, 2)

    @patch('business_registry.find_establishment')
    @patch('app.authenticated_user')
    def test_qr_is_scannable_stable_and_belongs_to_the_merchant(self, authenticate, registry):
        registry.return_value = self.ESTABLISHMENT
        authenticate.return_value = None
        self.client.get('/')
        self.assertEqual(self.post('/pro', business_name='Bakery').location, '/pro/login')
        self.assertEqual(self.client.get('/pro/card').location, '/pro/login')
        self.assertEqual(self.client.get('/pro/qr.png').location, '/pro/login')

        authenticate.return_value = self.verified_user()
        self.assertEqual(self.client.get('/pro/qr.png').status_code, 404)
        self.assertEqual(self.client.post('/pro', data={'business_name': 'Bakery'}).status_code, 400)
        self.assertEqual(self.post('/pro', business_name='Bakery').location, '/pro/register')
        self.assertEqual(self.post('/pro/register', email='ignored@example.org', siret=self.SIRET).location, '/pro')
        self.assertEqual(loyalty.merchant_profile(self.database, 'merchant-1')['email'], self.EMAIL)
        self.assertEqual(self.post('/pro', business_name=' a\tb ').status_code, 400)
        response = self.post('/pro/card', business_name=' Maison Canelle ', stamp_goal='8', reward='Free coffee')
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.location, '/pro/card')
        overview = self.client.get('/pro').data
        for value in (b'Maison Canelle', b'href="/pro/card"', b'href="/pro/rewards"',
                      b'id="scan-customer"', b'href="/pro/settings"'):
            self.assertIn(value, overview)
        self.assertNotIn(b'href="/home"', overview)
        self.assertNotIn(b'id="card-settings"', overview)
        editor = self.client.get('/pro/card').data
        self.assertNotIn(b'href="/pro/settings"', editor)
        self.assertNotIn(b'href="/pro/settings"', self.client.get('/pro/rewards').data)
        self.assertIn(self.SIRET.encode(), self.client.get('/pro/settings').data)
        self.assertIn(b'id="card-settings"', editor)
        self.assertIn(b'id="shop-qr"', editor)
        self.assertIn(b'Loyalty card saved.', editor)
        registry.assert_called_once_with(self.SIRET)
        first_qr = self.client.get('/pro/qr.png')
        self.assertEqual(first_qr.mimetype, 'image/png')
        program = loyalty.merchant_program(self.database, 'merchant-1')
        with patch('app.qr_response') as render_qr:
            render_qr.return_value = ('qr', 200)
            with patch.dict(app.config, AUTH_CALLBACK_URL='https://sogra.example.org/auth/confirm'):
                self.assertEqual(self.client.get('/pro/qr.png').status_code, 200)
            render_qr.assert_called_once_with(f'https://sogra.example.org/join/{program["code"]}', 'sogra-qr.png')
        self.assertEqual(self.post('/pro', stamp_goal='0').status_code, 400)
        self.assertEqual(self.post('/pro', stamp_goal='21').status_code, 400)
        self.assertEqual(loyalty.merchant_program(self.database, 'merchant-1')['stamp_goal'], 8)
        self.assertEqual(self.post('/pro', business_name='Maison Canelle Rewards', stamp_goal='12',
                                   reward='Coffee and cake').status_code, 303)
        download = self.client.get('/pro/qr.png?download=1')
        self.assertEqual(first_qr.data, download.data)
        self.assertTrue(download.headers['Content-Disposition'].startswith('attachment;'))

        program = loyalty.merchant_program(self.database, 'merchant-1')
        authenticate.return_value = SimpleNamespace(id='customer-2', user_metadata={
            'display_name': 'Alex', 'customer_profile_completed': True,
        })
        self.assertEqual(self.client.get('/pro/qr.png').status_code, 404)
        card = self.post('/loyalty/scan', qr=loyalty.QR_PREFIX + program['code']).get_json()
        self.assertEqual(card['name'], 'Maison Canelle Rewards')
        self.assertEqual(card['stamp_goal'], 12)
        self.assertEqual(card['reward'], 'Coffee and cake')
        self.assertEqual(loyalty.owned_card(self.database, 'customer-2', card['id'])['stamp_goal'], 12)
        authenticate.return_value = SimpleNamespace(id='merchant-2')
        loyalty.save_merchant_profile(self.database, 'merchant-2', 'other-shop@example.org', self.ESTABLISHMENT)
        self.assertEqual(self.post('/pro', business_name='Maison Canelle').status_code, 303)
        self.assertNotEqual(self.client.get('/pro/qr.png').data, first_qr.data)

    @patch('business_registry.find_establishment')
    @patch('app.authenticated_user')
    def test_creation_requires_a_public_active_establishment(self, authenticate, registry):
        authenticate.return_value = self.verified_user()
        self.client.get('/pro/register')
        self.assertEqual(self.post('/pro/register', email=self.EMAIL, siret='123456789').status_code, 400)
        registry.assert_not_called()
        for result, message in [(None, b'was not found'), ({**self.ESTABLISHMENT, 'status': 'F'}, b'listed as closed')]:
            registry.return_value = result
            response = self.post('/pro/register', email=self.EMAIL, siret=self.SIRET)
            self.assertEqual(response.status_code, 400)
            self.assertIn(message, response.data)
        registry.side_effect = RuntimeError('The public business register is temporarily unavailable.')
        self.assertEqual(self.post('/pro/register', email=self.EMAIL, siret=self.SIRET).status_code, 503)
        self.assertIsNone(loyalty.merchant_program(self.database, 'merchant-1'))

    @patch('business_registry.find_establishment')
    @patch('app.authenticated_user')
    def test_existing_merchant_can_complete_contact_without_changing_qr(self, authenticate, registry):
        authenticate.return_value = self.verified_user()
        registry.return_value = self.ESTABLISHMENT
        loyalty.program_qr(self.database, 'bakery', 'Bakery')
        with loyalty.database(self.database) as connection:
            connection.execute("INSERT INTO merchant_programs VALUES ('merchant-1', 'bakery')")
            connection.execute("INSERT INTO merchant_establishments (owner_user_id, siret) VALUES ('merchant-1', ?)", (self.SIRET,))
        self.assertIn(b'Complete your business details', self.client.get('/pro').data)
        self.assertNotIn(b'name="phone"', self.client.get('/pro/register').data)
        original = self.client.get('/pro/qr.png').data
        self.assertEqual(self.post('/pro/register', email=self.EMAIL).location, '/pro')
        registry.assert_called_once_with(self.SIRET)
        self.assertEqual(loyalty.merchant_profile(self.database, 'merchant-1')['email'], self.EMAIL)
        self.assertEqual(self.client.get('/pro/qr.png').data, original)

    def test_old_siret_table_is_migrated_without_losing_records(self):
        loyalty.program_qr(self.database, 'bakery', 'Bakery')
        with loyalty.database(self.database) as connection:
            connection.execute("INSERT INTO merchant_programs VALUES ('existing-owner', 'bakery')")
            connection.execute("DROP TABLE merchant_establishments")
            connection.execute("""
                CREATE TABLE merchant_establishments (
                    owner_user_id TEXT PRIMARY KEY REFERENCES merchant_programs (owner_user_id),
                    siret TEXT NOT NULL
                )
            """)
            connection.execute("INSERT INTO merchant_establishments VALUES ('existing-owner', ?)", (self.SIRET,))
        loyalty.save_merchant_profile(self.database, 'new-owner', self.EMAIL, self.ESTABLISHMENT)
        self.assertEqual(loyalty.merchant_profile(self.database, 'existing-owner')['siret'], self.SIRET)
        self.assertEqual(loyalty.merchant_profile(self.database, 'new-owner')['email'], self.EMAIL)

    @patch('app.authenticated_user')
    def test_card_design_saves_artwork_and_applies_to_existing_cards(self, authenticate):
        authenticate.return_value = self.verified_user()
        authenticate.return_value.user_metadata = {'customer_profile_completed': True}
        owner = authenticate.return_value.id
        loyalty.save_merchant_profile(self.database, owner, self.EMAIL, self.ESTABLISHMENT)
        loyalty.save_merchant_program(self.database, owner, 'Bakery', 10, 'Bread')
        program = loyalty.merchant_program(self.database, owner)
        qr = loyalty.QR_PREFIX + program['code']
        card = loyalty.enroll(self.database, owner, qr)
        loyalty.stamp_member_card(
            self.database, owner, loyalty.MEMBER_QR_PREFIX + card['id'], 'a' * 32,
        )
        self.client.get('/pro/card')

        with BytesIO() as photo:
            Image.new('RGB', (40, 20), '#b56e52').save(photo, 'JPEG')
            jpeg = photo.getvalue()
        result = self.post('/pro/card', background='#F4DFCA', stamp_color='#784329',
                           logo=(BytesIO(jpeg), 'logo.jpg'), banner=(BytesIO(jpeg), 'banner.jpg'))
        self.assertEqual(result.status_code, 303)
        self.assertEqual(loyalty.merchant_program(self.database, owner)['code'], program['code'])

        returned = self.post('/loyalty/scan', qr=qr).json
        self.assertEqual((returned['id'], returned['stamps'], returned['added']), (card['id'], 1, False))
        appearance = returned['appearance']
        self.assertEqual((appearance['background'], appearance['foreground'], appearance['stamp_color']),
                         ('#f4dfca', '#000000', '#784329'))
        for kind in ('logo', 'banner'):
            artwork = self.client.get(appearance[kind])
            self.assertEqual(artwork.mimetype, 'image/png')
            with Image.open(BytesIO(artwork.data)) as image:
                self.assertEqual(image.size, (40, 20))
            artwork.close()

        home = self.client.get('/home').get_data(as_text=True)
        self.assertIn('--card-background: #f4dfca', home)
        self.assertIn(f'src="{appearance["logo"]}"', home)
        self.assertIn(f'data-qr-url="{returned["qr_url"]}"', home)
        self.assertIn('1 of 10 stamps', home)
        self.assertIn('View my card', home)

        bad = self.post('/pro/card', background='#004433',
                        logo=(BytesIO(b'<svg></svg>'), 'fake.png'))
        self.assertEqual(bad.status_code, 400)
        self.assertIn(b'Choose a readable PNG or JPEG', bad.data)
        self.assertEqual(self.post('/loyalty/scan', qr=qr).json['appearance'], appearance)

        with BytesIO() as photo:
            Image.new('RGB', (32, 32), '#25463b').save(photo, 'PNG')
            photo.seek(0)
            self.assertEqual(self.post('/pro/card', logo=(photo, 'new-logo.png')).status_code, 303)
        updated = self.client.get(returned['details_url']).json
        new_logo = updated['appearance']['logo']
        self.assertNotEqual(new_logo, appearance['logo'])
        self.assertEqual(updated['qr_url'], returned['qr_url'])
        self.assertIn(f'src="{new_logo}"', self.client.get('/home').get_data(as_text=True))
        with self.client.get(new_logo) as artwork:
            self.assertEqual(artwork.status_code, 200)
            with Image.open(BytesIO(artwork.data)) as image:
                self.assertEqual(image.getpixel((0, 0))[:3], (37, 70, 59))

        self.assertEqual(self.post('/pro/card', remove_logo='1').status_code, 303)
        current = self.post('/loyalty/scan', qr=qr).json['appearance']
        self.assertFalse(current['logo'])
        self.assertEqual(current['banner'], appearance['banner'])
        self.assertEqual(self.client.get(new_logo).status_code, 404)
        self.assertIn(f'src="{current["banner"]}"', self.client.get('/home').get_data(as_text=True))

    @patch('app.authenticated_user')
    def test_large_card_uploads_stay_light_after_saving(self, authenticate):
        authenticate.return_value = self.verified_user()
        owner = authenticate.return_value.id
        loyalty.save_merchant_profile(self.database, owner, self.EMAIL, self.ESTABLISHMENT)
        editor = self.client.get('/pro/card')
        self.assertIn(b'up to 10 MB per image', editor.data)

        width, height = 1920, 1080
        image = Image.frombytes('RGB', (width, height), Random(42).randbytes(width * height * 3))
        logo, banner = BytesIO(), BytesIO()
        image.save(logo, 'JPEG', quality=96)
        image.save(banner, 'PNG')
        for original in (logo, banner):
            self.assertGreater(original.tell(), 1024 * 1024)
            self.assertLess(original.tell(), card_design.IMAGE_LIMIT)
            original.seek(0)
        result = self.post('/pro/card', business_name='Bakery', logo=(logo, 'logo.jpg'), banner=(banner, 'banner.png'))
        result.request.input_stream.close()
        self.assertEqual(result.status_code, 303)

        code = loyalty.merchant_program(self.database, owner)['code']
        saved = loyalty.program_artwork(self.database, code)
        for kind, bounds in card_design.ARTWORK_SIZES.items():
            self.assertLessEqual(len(saved[kind]), card_design.SAVED_IMAGE_LIMIT)
            with Image.open(BytesIO(saved[kind])) as picture:
                self.assertEqual(picture.format, 'PNG')
                self.assertLessEqual(picture.width, bounds[0])
                self.assertLessEqual(picture.height, bounds[1])

        rejected = self.post('/pro/card',
                             logo=(BytesIO(b'x' * (card_design.IMAGE_LIMIT + 1)), 'oversize.png'))
        rejected.request.input_stream.close()
        self.assertEqual(rejected.status_code, 400)
        self.assertIn(b'Each image must be 10 MB or smaller.', rejected.data)
        self.assertEqual(loyalty.program_artwork(self.database, code), saved)

    @patch('app.request_pro_email_change')
    @patch('app.request_email_link', return_value=httpx.Response(200))
    @patch('app.auth_client')
    def test_pro_changes_sign_in_email_only_after_final_confirmation_for_the_same_account(self, auth, login, change):
        settings_url = '/pro/settings'
        self.assertEqual(self.client.get(settings_url).location, '/pro/login')
        user = self.stub_confirmed_link(auth)
        loyalty.save_merchant_profile(self.database, user.id, self.EMAIL, self.ESTABLISHMENT)
        loyalty.save_merchant_program(self.database, user.id, 'Maison Canelle', 10, 'Coffee')
        before = loyalty.merchant_program(self.database, user.id)
        self.client.get('/pro/login')
        self.post('/pro/login', email=self.EMAIL)
        self.assertEqual(self.client.get('/auth/confirm?code=login-code').location, '/pro')
        self.client.get(settings_url)
        self.assertEqual(self.post(settings_url, email=self.EMAIL).status_code, 400)
        change.assert_not_called()

        updated_email = 'bonjour@example.org'
        self.assertEqual(self.post(settings_url, email=updated_email).location, settings_url)
        self.assertEqual(change.call_args.args[:2], ('access', updated_email))
        verifier = change.call_args.args[2]
        self.assertEqual(loyalty.merchant_profile(self.database, user.id)['email'], self.EMAIL)
        self.assertIn(b'Confirmation pending', self.client.get(settings_url).data)
        partial = self.client.get('/auth/confirm', query_string={
            'message': 'Confirmation link accepted. Please proceed to confirm link sent to the other email',
        }, follow_redirects=True)
        self.assertIn(b'One address confirmed', partial.data)
        self.assertEqual(loyalty.merchant_profile(self.database, user.id)['email'], self.EMAIL)

        tokens = SimpleNamespace(access_token='new-access', refresh_token='new-refresh')
        confirmed = SimpleNamespace(email=updated_email, email_confirmed_at='2026-01-01', id='wrong-account')
        auth.return_value.exchange_code_for_session.return_value = SimpleNamespace(user=confirmed, session=tokens)
        self.assertEqual(self.client.get('/auth/confirm?code=wrong-owner').status_code, 400)
        self.assertEqual(loyalty.merchant_profile(self.database, user.id)['email'], self.EMAIL)

        confirmed.id = user.id
        auth.return_value.get_user.return_value = SimpleNamespace(user=confirmed)
        final = self.client.get('/auth/confirm?code=email-change', follow_redirects=True)
        self.assertIn(b'Sign-in email updated.', final.data)
        self.assertIn(updated_email.encode(), final.data)
        auth.return_value.exchange_code_for_session.assert_called_with({
            'auth_code': 'email-change', 'code_verifier': verifier,
        })
        self.assertEqual(loyalty.merchant_profile(self.database, user.id)['email'], updated_email)
        self.assertEqual(loyalty.merchant_profile(self.database, user.id)['siret'], self.SIRET)
        self.assertEqual(loyalty.merchant_program(self.database, user.id), before)

    @patch('app.authenticated_user')
    def test_native_wallet_test_pass_uses_the_merchants_saved_settings(self, authenticate):
        endpoint = '/pro/wallet-test.pkpass'
        authenticate.return_value = None
        self.assertEqual(self.client.get(endpoint).location, '/pro/login')
        authenticate.return_value = SimpleNamespace(id='merchant-1')
        self.assertEqual(self.client.get(endpoint).status_code, 404)
        loyalty.save_merchant_program(self.database, 'merchant-1', 'Maison Canelle', 12, 'Coffee')
        with patch.dict(app.config, WALLET_PASS_CERTIFICATE=None):
            self.assertEqual(self.client.get(endpoint).status_code, 503)
        with patch('app.wallet_pass.configured', return_value=True), patch('app.wallet_pass.build_pass') as sign:
            sign.side_effect = lambda *args, **kwargs: BytesIO(b'pass body')
            response = self.client.get(endpoint)
            self.assertEqual(response.mimetype, 'application/vnd.apple.pkpass')
            self.assertIn('sogra-wallet-test.pkpass', response.headers['Content-Disposition'])
            first, config = sign.call_args.args
            self.assertEqual((first['name'], first['stamp_goal'], first['reward']), ('Maison Canelle', 12, 'Coffee'))
            self.assertTrue(first['id'].startswith('preview-'))
            self.assertTrue(sign.call_args.kwargs['test'])
            self.assertIs(config, app.config)
            loyalty.save_merchant_program(self.database, 'merchant-1', 'Maison Canelle', 8, '')
            self.assertEqual(self.client.get(endpoint).status_code, 200)
            self.assertEqual(sign.call_args.args[0]['id'], first['id'])
            authenticate.return_value = SimpleNamespace(id='merchant-2')
            self.assertEqual(self.client.get(endpoint).status_code, 404)
            self.assertEqual(loyalty.cards_for(self.database, 'merchant-1'), [])

    @patch('business_registry.httpx.get')
    def test_registry_matches_the_establishment_not_the_head_office(self, get):
        head_office = {'siret': '12345678900001', 'etat_administratif': 'A'}
        branch = {'siret': self.SIRET, 'etat_administratif': 'F'}
        get.return_value = httpx.Response(200, request=httpx.Request('GET', 'https://example.test'), json={
            'results': [{'etat_administratif': 'A', 'siege': head_office, 'matching_etablissements': [branch]}],
        })
        self.assertEqual(business_registry.find_establishment(self.SIRET)['status'], 'F')
        self.assertEqual(business_registry.verify_siret(head_office['siret'])['status'], 'A')
        self.assertIsNone(business_registry.find_establishment('00000000000000'))
