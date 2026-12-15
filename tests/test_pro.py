import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from random import Random
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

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
        self.assertEqual(response.location, '/pro/cards')
        cards = self.client.get(response.location).data
        self.assertIn(b'Loyalty card saved.', cards)
        self.assertEqual(cards.count(b'src="/pro/qr.png"'), 1)
        self.assertEqual(cards.count(b'href="/pro/qr.png?download=1"'), 1)
        overview = self.client.get('/pro').data
        for value in (b'Maison Canelle', b'href="/pro/cards"', b'href="/pro/rewards"',
                      b'id="scan-customer"', b'href="/pro/settings"'):
            self.assertIn(value, overview)
        self.assertNotIn(b'href="/home"', overview)
        self.assertNotIn(b'id="card-settings"', overview)
        self.assertNotIn(b'/pro/qr.png', overview)
        editor = self.client.get('/pro/card').data
        self.assertNotIn(b'href="/pro/settings"', editor)
        self.assertNotIn(b'href="/pro/settings"', self.client.get('/pro/rewards').data)
        self.assertIn(self.SIRET.encode(), self.client.get('/pro/settings').data)
        self.assertIn(b'id="card-settings"', editor)
        self.assertNotIn(b'/pro/qr.png', editor)
        self.assertIn(b'alt="Example QR code"', editor)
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

    @patch('app.authenticated_user')
    def test_one_checkout_qr_lets_customers_choose_and_collect_on_separate_cards(self, authenticate):
        merchant = self.verified_user()
        authenticate.return_value = merchant
        loyalty.save_merchant_profile(self.database, merchant.id, self.EMAIL, self.ESTABLISHMENT)
        self.client.get('/pro')
        self.assertEqual(self.post('/pro/card', business_name='Coffee', stamp_goal='2', reward='Espresso').status_code, 303)
        original_qr = self.client.get('/pro/qr.png').data
        coffee = loyalty.merchant_program(self.database, merchant.id)['code']
        checkout = f'/join/{coffee}'
        coffee_link = f'/join/offer/{coffee}'
        self.assertEqual(self.client.get(checkout).location, coffee_link)

        response = self.post('/pro/card?new=1', business_name='Lunch', stamp_goal='5', reward='Sandwich')
        self.assertEqual(response.location, '/pro/cards')
        lunch = next(offer['code'] for offer in loyalty.merchant_offers(self.database, merchant.id) if offer['name'] == 'Lunch')
        lunch_link = f'/join/offer/{lunch}'
        lunch_editor = f'/pro/card?card={lunch}'
        page = self.client.get('/pro/cards').data
        self.assertIn(b'Your checkout QR code', page)
        self.assertEqual(page.count(b'src="/pro/qr.png"'), 1)
        self.assertIn(lunch_editor.encode(), page)
        self.assertEqual(self.client.get('/pro/qr.png').data, original_qr)

        authenticate.return_value = None
        page = self.client.get(checkout).data
        self.assertIn(b'Maison Canelle', page)
        self.assertIn(coffee_link.encode(), page)
        self.assertIn(lunch_link.encode(), page)
        self.assertIn(f'action="{coffee_link}"'.encode(), self.client.get(coffee_link).data)
        self.assertIn(f'{coffee_link}?mode=login'.encode(), self.client.get(f'/forgot-password?shop={coffee}').data)

        customer = SimpleNamespace(id='customer', user_metadata={'customer_profile_completed': True})
        authenticate.return_value = customer
        scan = self.post('/loyalty/scan', qr=loyalty.QR_PREFIX + coffee)
        self.assertEqual(scan.json, {'shop_url': checkout})
        self.assertFalse(loyalty.cards_for(self.database, customer.id))
        for link in (coffee_link, lunch_link):
            self.assertEqual(self.client.get(link, follow_redirects=True).status_code, 200)
        cards = {card['name']: card for card in loyalty.cards_for(self.database, customer.id)}
        self.assertEqual(set(cards), {'Coffee', 'Lunch'})

        authenticate.return_value = merchant
        self.assertEqual(cards['Lunch']['stamps'], 0)
        editor = self.client.get(lunch_editor).data
        self.assertNotIn(b'/pro/qr.png', editor)
        self.assertRegex(editor, rb'id="stamp-goal"[^>]+\breadonly\b')
        self.assertRegex(editor, rb'id="card-reward"[^>]+\breadonly\b')
        self.assertIn(b'A customer has joined this offer.', editor)
        self.assertEqual(self.post(lunch_editor, reward='Cake').status_code, 400)
        self.assertEqual(self.post(lunch_editor, stamp_goal='3').status_code, 400)
        payload = loyalty.MEMBER_QR_PREFIX + cards['Lunch']['id']
        self.assertEqual(self.post('/pro/stamps', qr=payload, scan_id=uuid4().hex).json,
                         {'card_name': 'Lunch', 'stamps': 1, 'stamp_goal': 5, 'added': True})
        self.assertEqual(loyalty.owned_card(self.database, customer.id, cards['Coffee']['id'])['stamps'], 0)
        self.assertEqual(self.post(lunch_editor, business_name='Lunch Club', background='#eadacc').status_code, 303)
        self.assertEqual(self.client.get('/pro/qr.png').data, original_qr)

        authenticate.return_value = SimpleNamespace(id='other-merchant')
        loyalty.save_merchant_profile(self.database, 'other-merchant', 'other@example.org', self.ESTABLISHMENT)
        self.assertEqual(self.client.get(lunch_editor).status_code, 404)
        self.assertEqual(self.post(f'/pro/cards/{lunch}/enrollment', state='closed').status_code, 404)
        self.assertEqual(self.post('/pro/stamps', qr=payload, scan_id=uuid4().hex).status_code, 404)

    @patch('loyalty.shop_today', return_value='2026-12-12')
    @patch('app.authenticated_user')
    def test_scheduled_and_manual_closure_preserve_earned_rewards_and_the_original_qr(self, authenticate, today):
        merchant = self.verified_user()
        authenticate.return_value = merchant
        loyalty.save_merchant_profile(self.database, merchant.id, self.EMAIL, self.ESTABLISHMENT)
        self.client.get('/pro')
        self.assertEqual(self.post('/pro/card', signup_ends_on='2026-02-30').status_code, 400)
        self.assertEqual(self.post('/pro/card', business_name='Coffee', stamp_goal='1', reward='Free coffee',
                                   signup_ends_on='2026-12-12').status_code, 303)
        original_qr = self.client.get('/pro/qr.png').data
        code = loyalty.merchant_program(self.database, merchant.id)['code']
        checkout, selected, status = f'/join/{code}', f'/join/offer/{code}', f'/pro/cards/{code}/enrollment'
        qr = loyalty.QR_PREFIX + code
        card = loyalty.enroll(self.database, 'customer', qr)
        self.assertIsNotNone(card)

        today.return_value = '2026-12-13'
        authenticate.return_value = None
        self.assertIn(b'no cards open for sign-up', self.client.get(checkout).data)
        self.assertEqual(self.client.get(selected).status_code, 410)
        self.assertIsNone(loyalty.enroll(self.database, 'new-customer', qr))
        authenticate.return_value = SimpleNamespace(id='new-customer', user_metadata={'customer_profile_completed': True})
        with self.client.session_transaction() as browser:
            browser['join_code'] = code
        self.assertIn(b'no longer open for sign-up', self.client.get('/home').data)
        self.assertEqual(self.post('/loyalty/scan', qr=qr).json, {'shop_url': checkout})
        authenticate.return_value = SimpleNamespace(id='customer', user_metadata={'customer_profile_completed': True})
        self.assertEqual(self.client.get(checkout).location, selected)
        self.assertEqual(self.post('/loyalty/scan', qr=qr).json['id'], card['id'])

        authenticate.return_value = merchant
        self.assertIn(b'Sign-ups closed', self.client.get('/pro/cards').data)
        self.assertEqual(self.post(status, state='open').status_code, 400)
        self.assertTrue(loyalty.public_program(self.database, code)['enrollment_closed'])
        self.assertEqual(self.post(status, state='closed').location, '/pro/cards')
        self.assertEqual(self.client.get('/pro/qr.png').data, original_qr)
        self.assertEqual(self.post('/pro/stamps', qr=loyalty.MEMBER_QR_PREFIX + card['id'], scan_id=uuid4().hex).json['stamps'], 1)
        earned = loyalty.owned_card(self.database, 'customer', card['id'])
        payload = loyalty.REWARD_QR_PREFIX + earned['reward_code']
        self.assertTrue(self.post('/pro/stamps', qr=payload).json['redeemed'])
        self.assertFalse(self.post('/pro/stamps', qr=payload).json['redeemed'])
        self.assertTrue(loyalty.owned_card(self.database, 'customer', card['id'])['archived_at'])
        self.assertIsNone(loyalty.replacement_card(self.database, 'customer', card['id']))
        self.assertIsNone(loyalty.enroll(self.database, 'customer', qr))

    @patch('loyalty.shop_today', return_value='2026-12-14')
    @patch('app.authenticated_user')
    def test_reactivating_a_closed_card_publishes_a_separate_offer_customers_choose(self, authenticate, _today):
        merchant = self.verified_user()
        authenticate.return_value = merchant
        loyalty.save_merchant_profile(self.database, merchant.id, self.EMAIL, self.ESTABLISHMENT)
        logo = BytesIO()
        Image.new('RGB', (32, 32), '#b56e52').save(logo, 'PNG')
        code = loyalty.save_merchant_program(self.database, merchant.id, 'Coffee', 4, 'Espresso',
                                             design={'background': '#e0cdbb', 'stamp_color': '#aa3322'},
                                             images={'logo': logo.getvalue()},
                                             stamp_ends_on='2026-12-20', reward_ends_on='2026-12-24')
        editor, copy_editor = f'/pro/card?card={code}', f'/pro/card?copy={code}'
        self.assertIn(b'Close card', self.client.get(editor).data)
        qr = loyalty.QR_PREFIX + code
        checkout = f'/join/{code}'
        customer = SimpleNamespace(id='customer', user_metadata={'customer_profile_completed': True})
        original = loyalty.enroll(self.database, customer.id, qr)
        stamp_payload = loyalty.MEMBER_QR_PREFIX + original['id']
        self.assertEqual(self.post('/pro/stamps', qr=stamp_payload, scan_id=uuid4().hex).json['stamps'], 1)
        original_qr = self.client.get('/pro/qr.png').data
        self.assertEqual(self.post(f'/pro/cards/{code}/enrollment', state='closed').location, '/pro/cards')
        listing = self.client.get('/pro/cards').data
        self.assertIn(b'View card', listing)
        self.assertNotIn(b'Edit card', listing)
        self.assertNotIn(b'Reopen sign-ups', listing)
        saved = self.client.get(editor).data
        self.assertIn(b'Reactivate card', saved)
        self.assertIn(b'20 Dec 2026', saved)
        self.assertNotIn(b'id="card-settings"', saved)
        self.assertEqual(self.post(editor, business_name='Changed', background='#ffffff').status_code, 409)

        draft = self.client.get(copy_editor).data
        self.assertIn(b'Publish card', draft)
        self.assertIn(b'value="Coffee"', draft)
        self.assertIn(b'id="stamp_ends_on" name="stamp_ends_on" type="date" value=""', draft)
        self.assertEqual(len(loyalty.merchant_offers(self.database, merchant.id)), 1)
        self.assertEqual(self.post(copy_editor, stamp_goal='0').status_code, 400)
        self.assertEqual(len(loyalty.merchant_offers(self.database, merchant.id)), 1)
        published = self.post(copy_editor, stamp_goal='6', reward='A free lunch', stamp_color='#123456',
                              stamp_ends_on='2027-01-20', reward_ends_on='2027-01-27')
        self.assertEqual(published.location, '/pro/cards')
        latest = next(offer for offer in loyalty.merchant_offers(self.database, merchant.id) if offer['code'] != code)
        self.assertEqual((latest['name'], latest['stamp_goal'], latest['background'], latest['stamp_color']),
                         ('Coffee', 6, '#e0cdbb', '#123456'))
        self.assertEqual(loyalty.program_artwork(self.database, latest['code'])['logo'], logo.getvalue())
        self.assertEqual(loyalty.merchant_program(self.database, merchant.id, code)['stamp_color'], '#aa3322')
        self.assertEqual(self.client.get('/pro/qr.png').data, original_qr)

        authenticate.return_value = SimpleNamespace(id='visitor', user_metadata={'customer_profile_completed': True})
        sole_offer = self.client.get(checkout).data
        self.assertIn(b'Join new offer', sole_offer)
        self.assertEqual(self.post('/loyalty/scan', qr=qr).json, {'shop_url': checkout})
        self.assertFalse(loyalty.cards_for(self.database, 'visitor'))

        authenticate.return_value = customer
        choice = self.client.get(checkout).data
        self.assertIn(b'View card', choice)
        self.assertIn(b'New offer', choice)
        self.assertEqual(len(loyalty.cards_for(self.database, customer.id)), 1)
        self.assertEqual(self.client.get(f'/join/offer/{latest["code"]}', follow_redirects=True).status_code, 200)
        cards = {card['program_code']: card for card in loyalty.cards_for(self.database, customer.id)}
        self.assertEqual((cards[code]['id'], cards[code]['stamps'], cards[code]['reward']), (original['id'], 1, 'Espresso'))
        self.assertEqual((cards[latest['code']]['stamps'], cards[latest['code']]['reward']), (0, 'A free lunch'))
        authenticate.return_value = merchant
        self.assertEqual(self.post('/pro/stamps', qr=stamp_payload, scan_id=uuid4().hex).json['stamps'], 2)

    @patch('loyalty.shop_today', return_value='2026-12-14')
    @patch('app.authenticated_user')
    def test_offer_deadlines_archive_incomplete_cards_and_give_earned_rewards_a_claim_window(self, authenticate, today):
        merchant = self.verified_user()
        authenticate.return_value = merchant
        loyalty.save_merchant_profile(self.database, merchant.id, self.EMAIL, self.ESTABLISHMENT)
        self.client.get('/pro')
        details = {'business_name': 'Winter coffee', 'stamp_goal': '2', 'reward': 'Coffee',
                   'signup_ends_on': '2026-12-15', 'stamp_ends_on': '2026-12-16'}
        self.assertIn(b'Choose a last day to claim', self.post('/pro/card', **details).data)
        self.assertEqual(self.post('/pro/card', reward_ends_on='2026-12-16', **details).status_code, 400)
        self.assertEqual(self.post('/pro/card', reward_ends_on='2026-12-18', background='#e0cdbb', **details).status_code, 303)
        first_qr = self.client.get('/pro/qr.png').data
        code = loyalty.merchant_program(self.database, merchant.id)['code']
        enroll = loyalty.QR_PREFIX + code
        cards = {user: loyalty.enroll(self.database, user, enroll) for user in ('unfinished', 'will-claim', 'will-expire')}

        def stamp(card, count):
            return self.post('/pro/stamps', qr=loyalty.MEMBER_QR_PREFIX + card['id'], scan_id=str(count) * 32)

        today.return_value = '2026-12-16'
        self.assertIsNone(loyalty.enroll(self.database, 'new-customer', enroll))
        for card in cards.values():
            self.assertEqual(stamp(card, 1).json['stamps'], 1)
        rewards = {}
        for user in ('will-claim', 'will-expire'):
            card = cards[user]
            self.assertEqual(stamp(card, 2).json['stamps'], 2)
            rewards[user] = loyalty.REWARD_QR_PREFIX + loyalty.owned_card(self.database, user, card['id'])['reward_code']

        today.return_value = '2026-12-17'
        self.assertEqual(self.post('/pro/card', business_name='New title', background='#ffffff').status_code, 409)
        self.assertEqual(stamp(cards['unfinished'], 2).status_code, 410)
        archived = loyalty.owned_card(self.database, 'unfinished', cards['unfinished']['id'])
        self.assertEqual((archived['archive_reason'], archived['name'], archived['background'], archived['stamps']),
                         ('expired', 'Winter coffee', '#e0cdbb', 1))
        self.assertEqual(archived['archived_at'], '2026-12-16T23:00:00+00:00')
        self.assertIsNone(loyalty.owned_card(self.database, 'will-claim', cards['will-claim']['id'])['archived_at'])
        self.assertEqual(self.post('/pro/card', stamp_ends_on='2026-12-17').status_code, 409)
        self.assertIn(b'Rewards only', self.client.get('/pro/cards').data)

        today.return_value = '2026-12-18'
        self.assertTrue(self.post('/pro/stamps', qr=rewards['will-claim']).json['redeemed'])
        self.assertIsNone(loyalty.replacement_card(self.database, 'will-claim', cards['will-claim']['id']))
        today.return_value = '2026-12-19'
        self.assertEqual(loyalty.archive_expired_cards(self.database), 1)
        self.assertEqual(loyalty.archive_expired_cards(self.database), 0)
        self.assertEqual(self.post('/pro/stamps', qr=rewards['will-expire']).status_code, 410)
        self.assertEqual(self.client.get('/pro/qr.png').data, first_qr)
        records = loyalty.rewards_given(self.database, merchant.id, '2000-01-01', '2099-01-01')
        self.assertEqual([record['reward'] for record in records], ['Coffee'])
        authenticate.return_value = SimpleNamespace(id='will-expire', user_metadata={'customer_profile_completed': True})
        self.assertIn(b'Offer ended', self.client.get('/home').data)

    @patch('loyalty.shop_today', return_value='2026-12-14')
    @patch.dict('os.environ', SUPABASE_URL='https://test.example.org', SUPABASE_SECRET_KEY='test',
                SENDGRID_API_KEY='test', EMAIL_FROM='from@example.org')
    @patch('account_recovery.admin_client')
    @patch('app.email_verification.send_message')
    def test_offer_maintenance_sends_one_relevant_reminder_to_verified_customers(self, send, admin, today):
        code = loyalty.save_merchant_program(self.database, 'shop', 'Winter coffee', 1, 'Coffee',
                                             stamp_ends_on='2026-12-18', reward_ends_on='2026-12-20')
        qr = loyalty.QR_PREFIX + code
        loyalty.enroll(self.database, 'collecting', qr)
        earned = loyalty.enroll(self.database, 'claiming', qr)
        loyalty.enroll(self.database, 'unverified', qr)
        loyalty.stamp_member_card(self.database, 'shop', loyalty.MEMBER_QR_PREFIX + earned['id'], uuid4().hex)
        admin.return_value.get_user_by_id.side_effect = lambda user_id: SimpleNamespace(user=SimpleNamespace(
            email=f'{user_id}@example.org', email_confirmed_at=None if user_id == 'unverified' else '2026-01-01',
        ))
        runner = app.test_cli_runner()
        self.assertEqual(runner.invoke(args=['maintain-offers']).exit_code, 0)
        send.assert_not_called()
        run = runner.invoke(args=['maintain-offers', '--send-notices'])
        self.assertEqual(run.exit_code, 0, run.output)
        messages = {entry.args[0]: entry.args[2] for entry in send.call_args_list}
        self.assertEqual(set(messages), {'collecting@example.org', 'claiming@example.org'})
        self.assertIn('collect stamps through 18 Dec 2026', messages['collecting@example.org'])
        self.assertIn('claim your earned reward through 20 Dec 2026', messages['claiming@example.org'])
        run = runner.invoke(args=['maintain-offers', '--send-notices'])
        self.assertEqual(run.exit_code, 0, run.output)
        self.assertEqual(send.call_count, 2)
        today.return_value = '2026-12-19'
        self.assertIn('Archived 2 ended cards.', runner.invoke(args=['maintain-offers']).output)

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
            connection.execute("INSERT INTO merchant_programs VALUES ('merchant-1', 'bakery', 1)")
            connection.execute("INSERT INTO merchant_establishments (owner_user_id, siret) VALUES ('merchant-1', ?)", (self.SIRET,))
        setup = self.client.get('/pro').data
        self.assertIn(b'Complete your business details', setup)
        self.assertIn(b'href="/pro/cards"', setup)
        self.assertNotIn(b'/pro/qr.png', setup)
        cards = self.client.get('/pro/cards').data
        self.assertEqual(cards.count(b'src="/pro/qr.png"'), 1)
        self.assertNotIn(b'Edit card', cards)
        self.assertNotIn(b'name="phone"', self.client.get('/pro/register').data)
        original = self.client.get('/pro/qr.png').data
        self.assertEqual(self.post('/pro/register', email=self.EMAIL).location, '/pro')
        registry.assert_called_once_with(self.SIRET)
        self.assertEqual(loyalty.merchant_profile(self.database, 'merchant-1')['email'], self.EMAIL)
        self.assertEqual(self.client.get('/pro/qr.png').data, original)

    def test_old_siret_table_is_migrated_without_losing_records(self):
        qr = loyalty.program_qr(self.database, 'bakery', 'Bakery')
        card = loyalty.enroll(self.database, 'existing-customer', qr)
        with loyalty.database(self.database) as connection:
            connection.execute("DROP TABLE merchant_programs")
            connection.execute("""
                CREATE TABLE merchant_programs (
                    owner_user_id TEXT PRIMARY KEY,
                    program_slug TEXT NOT NULL UNIQUE REFERENCES loyalty_programs (slug)
                )
            """)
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
        original_code = qr.removeprefix(loyalty.QR_PREFIX)
        self.assertEqual(loyalty.merchant_program(self.database, 'existing-owner')['code'], original_code)
        loyalty.save_merchant_program(self.database, 'existing-owner', 'Lunch', 5, 'Lunch', new=True)
        self.assertEqual(len(loyalty.counter_shop(self.database, original_code)['offers']), 2)
        self.assertEqual(loyalty.enroll(self.database, 'existing-customer', qr)['id'], card['id'])
        with loyalty.database(self.database) as connection:
            self.assertFalse(connection.execute("PRAGMA foreign_key_check").fetchall())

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
