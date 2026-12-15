import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from PIL import Image

import google_wallet
import loyalty
from app import app


class GoogleWalletTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        self.database = folder / 'loyalty.sqlite3'
        self.address = 'sogra-wallet@example.iam.gserviceaccount.com'
        account = folder / 'wallet-service-account.json'
        account.write_text(json.dumps({
            'type': 'service_account', 'client_email': self.address, 'private_key_id': 'test-key',
            'private_key': self.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                  serialization.NoEncryption()).decode(),
        }))
        config = patch.dict(app.config, {
            'TESTING': True, 'DEBUG': False, 'LOYALTY_DB': self.database,
            'AUTH_CALLBACK_URL': 'https://sogra.example.org/auth/confirm',
            'WALLET_GOOGLE_ISSUER_ID': '123456789', 'WALLET_GOOGLE_SERVICE_ACCOUNT_FILE': str(account),
            'WALLET_GOOGLE_CUSTOMERS_ENABLED': True, 'WALLET_PASS_CERTIFICATE': None,
        })
        config.start()
        self.addCleanup(config.stop)
        self.client = app.test_client()
        authenticate = patch('app.authenticated_user')
        self.auth = authenticate.start()
        self.addCleanup(authenticate.stop)
        self.sign_in('customer')
        self.classes = {}
        self.objects = {}
        self.fail_updates = False
        self.http = httpx.Client(transport=httpx.MockTransport(self.google_response))
        self.addCleanup(self.http.close)
        wallet = google_wallet.GoogleWallet
        wallet_client = patch('app.google_wallet.GoogleWallet', side_effect=lambda config, http: wallet(config, self.http))
        wallet_client.start()
        self.addCleanup(wallet_client.stop)
        loyalty.save_merchant_program(self.database, 'merchant', 'Bakery', 2, 'A free baguette')
        self.program = loyalty.merchant_program(self.database, 'merchant')

    def google_response(self, request):
        if self.fail_updates:
            raise httpx.ConnectError('Google Wallet unavailable', request=request)
        if str(request.url) == google_wallet.TOKEN_URL:
            form = parse_qs(request.content.decode())
            assertion = jwt.decode(form['assertion'][0], self.key.public_key(), algorithms=['RS256'],
                                   audience=google_wallet.TOKEN_URL)
            self.assertEqual(assertion['iss'], self.address)
            self.assertEqual(assertion['scope'], google_wallet.WALLET_SCOPE)
            return httpx.Response(200, json={'access_token': 'token', 'expires_in': 3600})
        self.assertEqual(request.headers['Authorization'], 'Bearer token')
        self.assertEqual(request.url.host, 'walletobjects.googleapis.com')
        resource, _, resource_id = request.url.path.removeprefix('/walletobjects/v1/').partition('/')
        storage = {'loyaltyClass': self.classes, 'loyaltyObject': self.objects}[resource]
        if request.method == 'GET':
            return httpx.Response(200, json=storage[resource_id]) if resource_id in storage else httpx.Response(404)
        payload = json.loads(request.content)
        if request.method == 'POST':
            resource_id = payload['id']
            self.assertNotIn(resource_id, storage)
            storage[resource_id] = {}
        elif resource_id not in storage:
            return httpx.Response(404)
        storage[resource_id].update(payload)
        return httpx.Response(200, json=storage[resource_id])

    def sign_in(self, user_id):
        self.auth.return_value = SimpleNamespace(id=user_id, user_metadata={'customer_profile_completed': True})

    def post(self, url, **fields):
        with self.client.session_transaction() as session:
            session.setdefault('csrf_token', 'token')
            token = session['csrf_token']
        return self.client.post(url, data={'csrf_token': token, **fields})

    def add_card(self):
        return self.post('/loyalty/scan', qr=loyalty.QR_PREFIX + self.program['code']).json

    def save_payload(self, response):
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
        url = urlsplit(response.location)
        self.assertEqual(url.hostname, 'pay.google.com')
        token = url.path.removeprefix('/gp/v/save/')
        claims = jwt.decode(token, self.key.public_key(), algorithms=['RS256'], audience='google')
        self.assertEqual(claims['origins'], ['sogra.example.org'])
        self.assertEqual(claims['typ'], 'savetowallet')
        return claims['payload']['loyaltyObjects'][0]

    def test_customer_pass_updates_and_survives_a_reward_cycle(self):
        card = self.add_card()
        url = card['google_wallet_url']
        self.assertIsNone(card['wallet_url'])
        self.sign_in('another-customer')
        self.assertEqual(self.post(url).status_code, 404)
        self.assertFalse(self.objects)
        self.sign_in('customer')
        self.assertEqual(self.client.post(url).status_code, 400)
        assigned = self.save_payload(self.post(url))
        object_id = assigned['id']
        pass_class = self.classes[assigned['classId']]
        self.assertEqual(pass_class['programName'], 'Bakery')
        self.assertTrue(pass_class['programLogo']['sourceUri']['uri'].startswith('https://sogra.example.org/'))
        barcode = loyalty.MEMBER_QR_PREFIX + card['id']
        self.assertEqual(self.objects[object_id]['barcode']['value'], barcode)
        self.assertEqual(self.objects[object_id]['loyaltyPoints']['balance']['string'], '0 / 2')

        self.sign_in('merchant')
        self.fail_updates = True
        self.assertEqual(self.post('/pro/stamps', qr=barcode, scan_id=uuid4().hex).json['stamps'], 1)
        self.assertEqual(loyalty.pending_google_wallet_cards(self.database, 10), [card['id']])
        self.fail_updates = False
        retry = app.test_cli_runner().invoke(args=['sync-google-wallet'])
        self.assertEqual(retry.exit_code, 0, retry.output)
        self.assertEqual(self.objects[object_id]['loyaltyPoints']['balance']['string'], '1 / 2')

        self.assertEqual(self.post('/pro/stamps', qr=barcode, scan_id=uuid4().hex).json['stamps'], 2)
        earned = loyalty.owned_card(self.database, 'customer', card['id'])
        reward = loyalty.REWARD_QR_PREFIX + earned['reward_code']
        self.assertEqual(self.objects[object_id]['barcode']['value'], reward)
        self.assertEqual(self.objects[object_id]['secondaryLoyaltyPoints']['label'], 'Reward ready')
        self.assertTrue(self.post('/pro/stamps', qr=reward).json['redeemed'])
        self.assertFalse(self.post('/pro/stamps', qr=reward).json['redeemed'])

        self.sign_in('customer')
        archived = self.client.get(card['details_url']).json
        next_card = archived['next_card']
        self.assertIsNone(archived['google_wallet_url'])
        self.assertEqual(self.post(url).status_code, 404)
        self.assertEqual(self.objects[object_id]['barcode']['value'], loyalty.MEMBER_QR_PREFIX + next_card['id'])
        self.assertEqual(self.objects[object_id]['loyaltyPoints']['balance']['string'], '0 / 2')
        self.assertEqual(self.save_payload(self.post(next_card['google_wallet_url'])), assigned)
        self.assertEqual(len(self.objects), 1)

        loyalty.save_merchant_program(self.database, 'merchant', 'New Bakery', 2, 'A free baguette',
                                      design={'background': '#e2c6a9'})
        update = app.test_cli_runner().invoke(args=['sync-google-wallet'])
        self.assertEqual(update.exit_code, 0, update.output)
        self.assertEqual(self.classes[assigned['classId']]['programName'], 'New Bakery')
        self.assertEqual(self.classes[assigned['classId']]['hexBackgroundColor'], '#e2c6a9')
        self.assertEqual(self.objects[object_id]['loyaltyPoints']['balance']['string'], '0 / 2')
        self.assertEqual(self.objects[object_id]['secondaryLoyaltyPoints']['balance']['string'], 'A free baguette')

    @patch('loyalty.shop_today', return_value='2026-12-14')
    def test_demo_can_test_saved_design_before_customer_activation(self, _today):
        image = BytesIO()
        Image.new('RGB', (40, 20), '#e2c6a9').save(image, 'PNG')
        loyalty.save_merchant_program(self.database, 'merchant', 'Bakery', 2, 'A free baguette',
                                      design={'background': '#e2c6a9'},
                                      images={'logo': image.getvalue(), 'banner': image.getvalue()},
                                      stamp_ends_on='2027-01-30', reward_ends_on='2027-02-06')
        with patch.dict(app.config, WALLET_GOOGLE_CUSTOMERS_ENABLED=False):
            self.assertIsNone(self.add_card()['google_wallet_url'])
            self.sign_in('merchant')
            assigned = self.save_payload(self.post('/pro/google-wallet-test'))
            self.auth.assert_called_with(pro=True)
        pass_class = self.classes[assigned['classId']]
        self.assertEqual(pass_class['hexBackgroundColor'], '#e2c6a9')
        self.assertEqual(self.objects[assigned['id']]['barcode']['value'], google_wallet.TEST_BARCODE)
        self.assertEqual([field['body'] for field in self.objects[assigned['id']]['textModulesData']],
                         ['30 Jan 2027', '06 Feb 2027'])
        self.assertEqual(self.post('/pro/stamps', qr=google_wallet.TEST_BARCODE, scan_id=uuid4().hex).status_code, 404)
        for field, size in [('programLogo', (660, 660)), ('heroImage', (1032, 812))]:
            url = urlsplit(pass_class[field]['sourceUri']['uri'])
            with self.client.get(f'{url.path}?{url.query}') as response, Image.open(BytesIO(response.data)) as artwork:
                self.assertEqual(artwork.size, size)

    def test_relaunched_offer_uses_a_new_pass_after_the_final_reward(self):
        card = self.add_card()
        object_id = self.save_payload(self.post(card['google_wallet_url']))['id']
        self.sign_in('merchant')
        self.assertTrue(loyalty.close_offer(self.database, 'merchant', self.program['code']))
        self.assertEqual(self.objects[object_id]['state'], 'ACTIVE')
        for _ in range(2):
            self.post('/pro/stamps', qr=loyalty.MEMBER_QR_PREFIX + card['id'], scan_id=uuid4().hex)
        earned = loyalty.owned_card(self.database, 'customer', card['id'])
        self.assertTrue(self.post('/pro/stamps', qr=loyalty.REWARD_QR_PREFIX + earned['reward_code']).json['redeemed'])
        self.assertEqual(self.objects[object_id]['state'], 'EXPIRED')
        self.assertIsNone(self.objects[object_id]['barcode'])

        new_code = loyalty.save_merchant_program(self.database, 'merchant', 'Bakery', 2, 'A free baguette',
                                                 copy_code=self.program['code'])
        self.sign_in('customer')
        self.assertEqual(self.add_card(), {'shop_url': f'/join/{self.program["code"]}'})
        self.assertEqual(self.client.get(f'/join/offer/{new_code}', follow_redirects=True).status_code, 200)
        current = next(item for item in loyalty.cards_for(self.database, 'customer') if not item['archived_at'])
        detail = self.client.get(f'/loyalty/cards/{UUID(hex=current["id"])}').json
        new_pass_id = self.save_payload(self.post(detail['google_wallet_url']))['id']
        self.assertNotEqual(object_id, new_pass_id)
        self.assertEqual(self.objects[object_id]['state'], 'EXPIRED')
        self.assertEqual(self.objects[new_pass_id]['state'], 'ACTIVE')
        self.assertEqual(self.objects[new_pass_id]['barcode']['value'], loyalty.MEMBER_QR_PREFIX + current['id'])

    def test_change_during_a_sync_stays_queued(self):
        card = self.add_card()
        self.assertTrue(loyalty.track_google_wallet_card(self.database, 'customer', card['id']))
        first = loyalty.claim_google_wallet_card(self.database, card['id'])
        self.assertIsNone(loyalty.claim_google_wallet_card(self.database, card['id']))
        loyalty.save_merchant_program(self.database, 'merchant', 'New Bakery', 2, 'A free baguette')
        loyalty.finish_google_wallet_sync(self.database, first, synced=True)
        second = loyalty.claim_google_wallet_card(self.database, card['id'])
        self.assertEqual(second['program_name'], 'New Bakery')
        self.assertGreater(second['revision'], first['revision'])
