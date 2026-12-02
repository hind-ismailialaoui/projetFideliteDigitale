import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

import business_registry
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

    def confirm_registration(self, **data):
        with self.client.session_transaction() as session:
            draft_id = session['pro_registration_draft']['id']
        return self.post('/pro/register/confirm', draft_id=draft_id, **data)

    @patch('app.auth_client')
    def test_pro_uses_existing_phone_login_and_lands_in_dashboard(self, auth):
        public = self.client.get('/')
        self.assertEqual(public.status_code, 200)
        for destination in (b'/login', b'/register', b'/pro'):
            self.assertIn(b'href="' + destination + b'"', public.data)
        self.assertEqual(self.client.get('/pro').location, '/pro/login')
        login = self.client.get('/pro/login')
        self.assertIn(b'href="/pro/register"', login.data)
        self.assertEqual(self.post('/pro/login', phone='0612345678').location, '/verify-code')
        auth.return_value.sign_in_with_otp.assert_called_once_with({
            'phone': '+33612345678', 'options': {'should_create_user': False},
        })
        prompt = self.client.get('/verify-code')
        self.assertIn(b'href="/pro/login"', prompt.data)
        user = SimpleNamespace(id='merchant-1', user_metadata={})
        auth.return_value.verify_otp.return_value = SimpleNamespace(
            user=user, session=SimpleNamespace(access_token='access', refresh_token='refresh'),
        )
        auth.return_value.get_user.return_value = SimpleNamespace(user=user)
        self.assertEqual(self.post('/verify-code', code='123456').location, '/pro')
        self.assertIn(b'Register your business', self.client.get('/pro').data)

    @patch('business_registry.find_establishment')
    @patch('app.french_cities')
    @patch('app.auth_client')
    def test_pro_register_confirms_establishment_before_sms_and_persists_contact(self, auth, cities, registry):
        self.assertNotIn(b'name="siret"', self.client.get('/register').data)
        form = self.client.get('/pro/register').data
        self.assertIn(b'name="siret"', form)
        self.assertIn(b'name="email"', form)
        self.assertNotIn(b'name="city"', form)
        self.assertEqual(self.client.get('/pro/register/confirm').location, '/pro/register')
        self.assertEqual(self.post('/pro/register', phone='0612345678', siret=self.SIRET).status_code, 400)
        registration = {'phone': '0612345678', 'email': self.EMAIL}
        self.assertEqual(self.post('/pro/register', **registration).status_code, 400)
        registry.assert_not_called()
        registry.return_value = {**self.ESTABLISHMENT, 'status': 'F'}
        closed = self.post('/pro/register', **registration, siret=self.SIRET)
        self.assertEqual(closed.status_code, 400)
        self.assertIn(b'listed as closed', closed.data)
        auth.assert_not_called()

        registry.return_value = self.ESTABLISHMENT
        response = self.post('/pro/register', **registration, siret='123 456 789 01234')
        self.assertEqual(response.location, '/pro/register/confirm')
        registry.assert_called_with(self.SIRET)
        auth.assert_not_called()
        cities.assert_not_called()
        confirmation = self.client.get('/pro/register/confirm').data
        for value in ('Maison Canelle', 'Canelle SARL', '10 rue de Test', '10.71C', 'Branch', self.EMAIL, self.SIRET):
            self.assertIn(value.encode(), confirmation)
        self.assertIn(self.EMAIL.encode(), self.client.get('/pro/register').data)

        self.assertEqual(self.post('/pro/register/confirm', draft_id='old').location, '/pro/register/confirm')
        auth.assert_not_called()
        self.assertEqual(self.confirm_registration(email='ignored@example.org').location, '/verify-code')
        auth.return_value.sign_in_with_otp.assert_called_once_with({
            'phone': '+33612345678',
            'options': {'should_create_user': True},
        })
        self.assertIn(b'href="/pro/register"', self.client.get('/verify-code').data)
        self.assertIsNone(loyalty.merchant_profile(self.database, 'merchant-1'))

        user = SimpleNamespace(id='merchant-1', user_metadata={})
        auth.return_value.verify_otp.return_value = SimpleNamespace(
            user=user, session=SimpleNamespace(access_token='access', refresh_token='refresh'),
        )
        auth.return_value.get_user.return_value = SimpleNamespace(user=user)
        self.assertEqual(self.post('/verify-code', code='123456').location, '/pro')
        self.assertEqual(loyalty.merchant_profile(self.database, user.id)['email'], self.EMAIL)
        dashboard = self.client.get('/pro')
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
        self.assertEqual(self.client.get('/pro/qr.png').location, '/pro/login')

        authenticate.return_value = SimpleNamespace(id='merchant-1')
        self.assertEqual(self.client.get('/pro/qr.png').status_code, 404)
        self.assertEqual(self.client.post('/pro', data={'business_name': 'Bakery'}).status_code, 400)
        self.assertEqual(self.post('/pro', business_name='Bakery').location, '/pro/register')
        self.assertEqual(self.post('/pro/register', email=self.EMAIL, siret=self.SIRET).location, '/pro/register/confirm')
        self.assertEqual(self.confirm_registration().location, '/pro')
        self.assertEqual(self.post('/pro', business_name=' a\tb ').status_code, 400)
        response = self.post('/pro', business_name=' Maison Canelle ', stamp_goal='8', reward='Free coffee')
        self.assertEqual(response.status_code, 303)
        self.assertIn(b'Maison Canelle', self.client.get('/pro').data)
        self.assertIn(self.SIRET.encode(), self.client.get('/pro').data)
        registry.assert_called_once_with(self.SIRET)
        first_qr = self.client.get('/pro/qr.png')
        self.assertEqual(first_qr.mimetype, 'image/png')
        self.assertEqual(self.post('/pro', stamp_goal='0').status_code, 400)
        self.assertEqual(self.post('/pro', stamp_goal='21').status_code, 400)
        self.assertEqual(loyalty.merchant_program(self.database, 'merchant-1')['stamp_goal'], 8)
        self.assertEqual(self.post('/pro', business_name='Maison Canelle Rewards', stamp_goal='12',
                                   reward='Coffee and cake').status_code, 303)
        download = self.client.get('/pro/qr.png?download=1')
        self.assertEqual(first_qr.data, download.data)
        self.assertTrue(download.headers['Content-Disposition'].startswith('attachment;'))

        program = loyalty.merchant_program(self.database, 'merchant-1')
        authenticate.return_value = SimpleNamespace(id='merchant-2', user_metadata={'display_name': 'Alex'})
        self.assertEqual(self.client.get('/pro/qr.png').status_code, 404)
        card = self.post('/loyalty/scan', qr=loyalty.QR_PREFIX + program['code']).get_json()
        self.assertEqual(card['name'], 'Maison Canelle Rewards')
        self.assertEqual(card['stamp_goal'], 12)
        self.assertEqual(card['reward'], 'Coffee and cake')
        self.assertEqual(loyalty.owned_card(self.database, 'merchant-2', card['id'])['stamp_goal'], 12)
        loyalty.save_merchant_profile(self.database, 'merchant-2', self.EMAIL, self.ESTABLISHMENT)
        self.assertEqual(self.post('/pro', business_name='Maison Canelle').status_code, 303)
        self.assertNotEqual(self.client.get('/pro/qr.png').data, first_qr.data)

    @patch('business_registry.find_establishment')
    @patch('app.authenticated_user', return_value=SimpleNamespace(id='merchant-1'))
    def test_creation_requires_a_public_active_establishment(self, _authenticate, registry):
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
    @patch('app.authenticated_user', return_value=SimpleNamespace(id='merchant-1'))
    def test_existing_merchant_can_complete_contact_without_changing_qr(self, _authenticate, registry):
        registry.return_value = self.ESTABLISHMENT
        loyalty.program_qr(self.database, 'bakery', 'Bakery')
        with loyalty.database(self.database) as connection:
            connection.execute("INSERT INTO merchant_programs VALUES ('merchant-1', 'bakery')")
            connection.execute("INSERT INTO merchant_establishments (owner_user_id, siret) VALUES ('merchant-1', ?)", (self.SIRET,))
        self.assertIn(b'Complete your business details', self.client.get('/pro').data)
        self.assertNotIn(b'name="phone"', self.client.get('/pro/register').data)
        original = self.client.get('/pro/qr.png').data
        self.assertEqual(self.post('/pro/register', email=self.EMAIL).location, '/pro/register/confirm')
        self.assertEqual(self.confirm_registration().location, '/pro')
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
