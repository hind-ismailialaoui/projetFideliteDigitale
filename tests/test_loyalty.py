import sqlite3
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from app import app
import loyalty
from wallet_pass import stamp_strip


class LoyaltyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / 'loyalty.sqlite3'
        pass_certificate = self.database.with_name('pass.p12')
        wwdr_certificate = self.database.with_name('wwdr.cer')
        pass_certificate.touch()
        wwdr_certificate.touch()
        config = patch.dict(app.config, {
            'TESTING': True,
            'DEBUG': False,
            'LOYALTY_DB': self.database,
            'WALLET_PASS_CERTIFICATE': str(pass_certificate),
            'WALLET_WWDR_CERTIFICATE': str(wwdr_certificate),
        })
        config.start()
        self.addCleanup(config.stop)
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session['csrf_token'] = 'token'
        auth = patch('app.authenticated_user', return_value=None)
        self.auth = auth.start()
        self.addCleanup(auth.stop)
        self.qr = loyalty.program_qr(self.database, 'bakery', 'Bakery Rewards')

    def sign_in(self, user_id):
        self.auth.return_value = SimpleNamespace(id=user_id, user_metadata={'display_name': 'Alex'})

    def scan(self, qr=None, endpoint='/loyalty/scan'):
        return self.client.post(endpoint, data={'csrf_token': 'token', 'qr': qr or self.qr})

    def test_only_known_programs_are_added_and_rescanning_is_idempotent(self):
        self.assertEqual(self.scan().status_code, 401)
        self.sign_in('customer-1')
        self.assertEqual(self.client.post('/loyalty/scan', data={'qr': self.qr}).status_code, 400)
        self.assertEqual(self.scan(loyalty.QR_PREFIX + ('A' * 24)).status_code, 400)
        self.assertEqual(self.scan(loyalty.DEMO_QR).status_code, 400)
        first = self.scan().get_json()
        second = self.scan().get_json()
        self.assertTrue(first['added'])
        self.assertFalse(second['added'])
        self.assertEqual(first['id'], second['id'])
        self.assertIn(b'Bakery Rewards', self.client.get('/home').data)

    def test_wallet_pass_belongs_to_its_customer(self):
        self.sign_in('customer-1')
        card = self.scan().get_json()
        with patch('app.wallet_pass.build_pass', return_value=BytesIO(b'pass body')) as build:
            response = self.client.get(card['wallet_url'])
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, 'application/vnd.apple.pkpass')
            self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
            self.sign_in('customer-2')
            self.assertEqual(self.client.get(card['wallet_url']).status_code, 404)
            build.assert_called_once()

    def test_demo_is_debug_only_and_keeps_real_enrollments_empty(self):
        self.assertEqual(self.scan(loyalty.DEMO_QR, '/preview/loyalty/scan').status_code, 404)
        self.assertEqual(self.client.get('/preview/loyalty/qr.png').status_code, 404)
        with patch.dict(app.config, DEBUG=True):
            self.assertEqual(self.client.get('/preview/loyalty/qr.png').mimetype, 'image/png')
            result = self.scan(loyalty.DEMO_QR, '/preview/loyalty/scan').get_json()
            self.assertIsNone(result['wallet_url'])
            self.assertIn(b'SOGRA Demo', self.client.get('/preview/home').data)
        self.sign_in('customer-1')
        self.assertNotIn(b'SOGRA Demo', self.client.get('/home').data)

    def test_existing_program_receives_defaults_and_retains_its_qr(self):
        previous = self.database.with_name('previous.sqlite3')
        code = 'z' * 24
        with sqlite3.connect(previous) as connection:
            connection.execute("CREATE TABLE loyalty_programs (slug TEXT PRIMARY KEY, name TEXT, code TEXT UNIQUE)")
            connection.execute("INSERT INTO loyalty_programs VALUES ('old', 'Old Rewards', ?)", (code,))
        card = loyalty.enroll(previous, 'customer-1', loyalty.QR_PREFIX + code)
        self.assertEqual(card['stamp_goal'], loyalty.DEFAULT_STAMP_GOAL)
        self.assertEqual(card['reward'], '')
        self.assertEqual(card['name'], 'Old Rewards')

    def test_wallet_preview_uses_the_packaged_stamp_artwork(self):
        response = self.client.get('/loyalty/stamps/20.png')
        self.assertEqual(response.mimetype, 'image/png')
        self.assertEqual(response.data, stamp_strip(20, 2))
        self.assertEqual(Image.open(BytesIO(response.data)).size, (750, 288))
        self.assertNotEqual(response.data, self.client.get('/loyalty/stamps/1.png').data)
        self.assertEqual(self.client.get('/loyalty/stamps/21.png').status_code, 404)
