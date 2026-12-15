import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from PIL import Image

from app import app
import loyalty
import insights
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
        self.auth.return_value = SimpleNamespace(id=user_id, user_metadata={
            'display_name': 'Alex', 'customer_profile_completed': True,
        })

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

    def test_scanner_accepts_legacy_codes_and_only_our_enrollment_links(self):
        self.sign_in('customer')
        code = self.qr.removeprefix(loyalty.QR_PREFIX)
        with patch.dict(app.config, AUTH_CALLBACK_URL='https://sogra.example.org/auth/confirm'):
            url = f'https://sogra.example.org/join/{code}'
            for value in (f'https://example.org/join/{code}', f'{url}?next=/pro', 'http://[bad-url'):
                self.assertEqual(self.scan(value).status_code, 400)
            first = self.scan(url).json
            second = self.scan(self.qr).json
        self.assertTrue(first['added'])
        self.assertFalse(second['added'])
        self.assertEqual(first['id'], second['id'])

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

    def test_apple_wallet_uses_configured_badge_with_text_fallback(self):
        self.sign_in('customer')
        self.scan()
        url = '/wallet/apple-wallet-badge.svg'
        artwork = self.database.with_name('badge.svg')
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="120" height="40"/>'
        artwork.write_bytes(svg)
        with patch.dict(app.config, WALLET_APPLE_BADGE_FILE=None):
            self.assertEqual(self.client.get(url).status_code, 404)
            page = self.client.get('/home').data
            self.assertIn(b'Add to Apple Wallet', page)
            self.assertNotIn(url.encode(), page)
        with patch.dict(app.config, WALLET_APPLE_BADGE_FILE=str(artwork)):
            with self.client.get(url) as badge:
                self.assertEqual(badge.mimetype, 'image/svg+xml')
                self.assertEqual(badge.data, svg)
            self.assertIn(b'src="' + url.encode() + b'" alt="Add to Apple Wallet"', self.client.get('/home').data)
            with patch.dict(app.config, WALLET_PASS_CERTIFICATE=None):
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_member_qr_and_stamp_progress_are_private_and_scans_are_idempotent(self):
        loyalty.save_merchant_program(self.database, 'merchant', 'Bakery', 2, 'Coffee')
        program = loyalty.merchant_program(self.database, 'merchant')
        shop_qr = loyalty.QR_PREFIX + program['code']
        self.sign_in('customer')
        card = self.scan(shop_qr).json
        self.assertEqual(card['stamps'], 0)
        self.assertIn(card['qr_url'].encode(), self.client.get('/home').data)
        member_code = loyalty.MEMBER_QR_PREFIX + card['id']
        with patch('app.qr_response') as render_qr:
            render_qr.return_value = ('qr', 200)
            self.assertEqual(self.client.get(card['qr_url']).status_code, 200)
            render_qr.assert_called_once_with(member_code, 'sogra-member-qr.png')
        qr = self.client.get(card['qr_url'])
        self.assertEqual(qr.mimetype, 'image/png')
        self.assertEqual(qr.headers['Cache-Control'], 'private, no-store')

        def stamp(payload=member_code, scan_id=None):
            return self.client.post('/pro/stamps', data={
                'csrf_token': 'token', 'qr': payload, 'scan_id': scan_id or uuid4().hex,
            })

        self.assertEqual(stamp().status_code, 404)
        self.auth.return_value = None
        self.assertEqual(stamp().status_code, 401)
        self.sign_in('other-merchant')
        loyalty.save_merchant_program(self.database, 'other-merchant', 'Other Bakery', 2, '')
        self.assertEqual(stamp().status_code, 404)
        for endpoint in (card['details_url'], card['qr_url']):
            self.assertEqual(self.client.get(endpoint).status_code, 404)

        self.sign_in('merchant')
        self.assertEqual(self.client.post('/pro/stamps', data={'qr': member_code}).status_code, 400)
        self.assertEqual(stamp(scan_id='invalid').status_code, 400)
        self.assertEqual(stamp(payload=shop_qr).status_code, 404)
        attempt = uuid4().hex
        self.assertEqual(stamp(scan_id=attempt).json, {'stamps': 1, 'stamp_goal': 2, 'added': True, 'card_name': 'Bakery'})
        self.assertEqual(stamp(scan_id=attempt).json, {'stamps': 1, 'stamp_goal': 2, 'added': False, 'card_name': 'Bakery'})
        with ThreadPoolExecutor(max_workers=4) as scans:
            remaining = list(scans.map(lambda scan_id: loyalty.stamp_member_card(
                self.database, 'merchant', member_code, scan_id,
            ), [uuid4().hex for _ in range(4)]))
        self.assertEqual(sum(result['added'] for result in remaining), 1)
        self.assertEqual(stamp().json, {'stamps': 2, 'stamp_goal': 2, 'added': False, 'card_name': 'Bakery'})
        self.sign_in('customer')
        card_data = self.client.get(card['details_url'])
        self.assertEqual(card_data.headers['Cache-Control'], 'private, no-store')
        self.assertEqual(card_data.json['stamps'], 2)
        self.assertEqual(self.scan(shop_qr).json['stamps'], 2)

    def test_reward_redemption_archives_card_opens_new_cycle_and_records_proof_once(self):
        images = {}
        for kind, color in [('logo', 'red'), ('banner', 'blue')]:
            data = BytesIO()
            Image.new('RGB', (20, 20), color).save(data, format='PNG')
            images[kind] = data.getvalue()
        loyalty.save_merchant_program(self.database, 'merchant', 'Bakery', 1, 'A free baguette',
                                      design={'background': '#f5e1c4', 'stamp_color': '#a32020'}, images=images)
        program = loyalty.merchant_program(self.database, 'merchant')
        shop_qr = loyalty.QR_PREFIX + program['code']
        self.sign_in('customer')
        card = self.scan(shop_qr).json
        member_code = loyalty.MEMBER_QR_PREFIX + card['id']
        reward_url = card['details_url'] + '/reward.png'
        self.assertEqual(self.client.get(reward_url).status_code, 404)

        self.sign_in('merchant')
        result = self.client.post('/pro/stamps', data={
            'csrf_token': 'token', 'qr': member_code, 'scan_id': uuid4().hex,
        }).json
        self.assertEqual(result, {'stamps': 1, 'stamp_goal': 1, 'added': True, 'card_name': 'Bakery'})
        self.assertEqual(self.client.get(reward_url).status_code, 404)
        with self.assertRaisesRegex(ValueError, 'A customer has joined'):
            loyalty.save_merchant_program(self.database, 'merchant', 'New Bakery', 3, 'A free croissant')

        self.sign_in('customer')
        earned = self.client.get(card['details_url']).json
        self.assertEqual(earned['reward'], 'A free baguette')
        self.assertEqual(earned['stamp_goal'], 1)
        self.assertIsNone(earned['qr_url'])
        self.assertEqual(earned['reward_qr_url'], reward_url)
        self.assertNotIn('reward_code', earned)
        self.assertEqual(self.client.get(card['qr_url']).status_code, 404)
        original_qr = self.client.get(reward_url)
        self.assertEqual(original_qr.mimetype, 'image/png')
        self.assertEqual(original_qr.data, self.client.get(reward_url).data)
        reward_payload = loyalty.REWARD_QR_PREFIX + loyalty.owned_card(
            self.database, 'customer', card['id'],
        )['reward_code']
        self.assertNotEqual(reward_payload, loyalty.REWARD_QR_PREFIX + card['id'])
        self.assertEqual(self.scan(shop_qr).json['id'], card['id'])

        def claim():
            return self.client.post('/pro/stamps', data={'csrf_token': 'token', 'qr': reward_payload})

        self.sign_in('other-merchant')
        loyalty.save_merchant_program(self.database, 'other-merchant', 'Other Bakery', 2, '')
        self.assertEqual(claim().status_code, 404)
        self.sign_in('merchant')
        first = claim().json
        self.assertEqual(first['kind'], 'reward')
        self.assertEqual(first['reward'], 'A free baguette')
        self.assertTrue(first['redeemed'])
        loyalty.save_merchant_program(self.database, 'merchant', 'New Bakery', 1, 'A free baguette',
                                      design={'background': '#d6e4bc', 'stamp_color': '#132e1d'},
                                      images={'logo': images['banner'], 'banner': None})
        second = claim().json
        self.assertFalse(second['redeemed'])
        self.assertEqual(second['recorded_at'], first['recorded_at'])
        self.assertEqual(self.client.post('/pro/stamps', data={
            'csrf_token': 'token', 'qr': member_code, 'scan_id': uuid4().hex,
        }).status_code, 404)
        recorded_date = datetime.fromisoformat(first['recorded_at']).astimezone(ZoneInfo('Europe/Paris')).date()
        from_previous_year = recorded_date.replace(year=recorded_date.year - 1, day=1)
        for period in ('week', 'month'):
            history = self.client.get(f'/pro/rewards?period={period}&date={recorded_date}')
            self.assertIn(b'<tr><td>A free baguette</td><td>1</td></tr>', history.data)
            self.assertNotIn(b'A free croissant', history.data)
            self.assertIn(b'No rewards claimed', self.client.get(
                f'/pro/rewards?period={period}&date={from_previous_year}',
            ).data)
        self.sign_in('other-merchant')
        self.assertIn(b'No rewards claimed', self.client.get(f'/pro/rewards?date={recorded_date}').data)

        self.sign_in('customer')
        archived = self.client.get(card['details_url']).json
        self.assertEqual(archived['archived_at'], first['recorded_at'])
        self.assertIsNone(archived['reward_qr_url'])
        self.assertIsNone(archived['qr_url'])
        self.assertEqual(self.client.get(reward_url).status_code, 404)
        self.assertEqual((archived['name'], archived['reward'], archived['stamps'], archived['stamp_goal']),
                         ('Bakery', 'A free baguette', 1, 1))
        appearance = archived['appearance']
        self.assertEqual(appearance['background'], '#f5e1c4')
        self.assertEqual(appearance['stamp_color'], '#a32020')
        for kind, image in images.items():
            with self.client.get(appearance[kind]) as response:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data, image)
                self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
        home = self.client.get('/home').data.split(b'id="loyalty-archive-list"')[1]
        self.assertIn(b'src="' + appearance['logo'].encode() + b'"', home)
        self.sign_in('another-customer')
        self.assertEqual(self.client.get(appearance['logo']).status_code, 404)
        self.auth.return_value = None
        self.assertEqual(self.client.get(appearance['logo']).status_code, 404)
        self.sign_in('customer')
        new = archived['next_card']
        self.assertNotEqual(new['id'], card['id'])
        self.assertNotEqual(new['qr_url'], card['qr_url'])
        self.assertEqual(new['reward'], 'A free baguette')
        self.assertEqual(new['stamps'], 0)
        self.assertEqual(new['stamp_goal'], 1)
        self.assertEqual(new['appearance']['background'], '#d6e4bc')
        self.assertEqual(new['appearance']['banner'], '')
        with self.client.get(new['appearance']['logo']) as response:
            self.assertEqual(response.data, images['banner'])
        self.assertEqual(self.scan(shop_qr).json['id'], new['id'])
        with loyalty.database(self.database) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM loyalty_stamps").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT count(*) FROM loyalty_cards").fetchone()[0], 2)

    def test_existing_archive_preserves_design_available_at_upgrade(self):
        loyalty.save_merchant_program(self.database, 'merchant', 'Bakery', 1, 'Bread',
                                      design={'background': '#443322'}, images={'logo': b'original logo'})
        program = loyalty.merchant_program(self.database, 'merchant')
        card = loyalty.enroll(self.database, 'customer', loyalty.QR_PREFIX + program['code'])
        loyalty.stamp_member_card(self.database, 'merchant', loyalty.MEMBER_QR_PREFIX + card['id'], uuid4().hex)
        earned = loyalty.owned_card(self.database, 'customer', card['id'])
        loyalty.redeem_reward(self.database, 'merchant', loyalty.REWARD_QR_PREFIX + earned['reward_code'])
        with loyalty.database(self.database) as connection:
            connection.execute('DROP TABLE archived_card_designs')
            connection.execute('DROP TABLE archived_card_artwork')

        loyalty.save_merchant_program(self.database, 'merchant', 'Bakery', 1, 'Bread',
                                      design={'background': '#ccaabb'}, images={'logo': None, 'banner': b'new banner'})
        archived = loyalty.owned_card(self.database, 'customer', card['id'])
        self.assertEqual(archived['background'], '#443322')
        self.assertEqual(archived['logo_version'], program['logo_version'])
        self.assertIsNone(archived['banner_version'])
        self.assertEqual(loyalty.archived_card_artwork(
            self.database, 'customer', card['id'], 'logo', archived['logo_version'],
        ), b'original logo')

    def test_previous_schema_preserves_completed_card_and_awards_unclaimed_reward(self):
        previous = self.database.with_name('before-rewards.sqlite3')
        card_id = uuid4().hex
        scan_ids = [uuid4().hex for _ in range(2)]
        with sqlite3.connect(previous) as connection:
            connection.executescript("""
                CREATE TABLE loyalty_programs (slug TEXT PRIMARY KEY, name TEXT NOT NULL, code TEXT UNIQUE,
                    stamp_goal INTEGER NOT NULL, reward TEXT NOT NULL);
                CREATE TABLE loyalty_cards (
                    id TEXT PRIMARY KEY, user_id TEXT NOT NULL,
                    program_slug TEXT NOT NULL REFERENCES loyalty_programs (slug),
                    UNIQUE(user_id, program_slug)
                );
                CREATE TABLE loyalty_stamps (
                    card_id TEXT NOT NULL REFERENCES loyalty_cards (id),
                    scan_id TEXT NOT NULL, PRIMARY KEY (card_id, scan_id)
                );
                INSERT INTO loyalty_programs VALUES ('old-shop', 'Old shop', 'old-code', 2, 'Bread');
            """)
            connection.execute("INSERT INTO loyalty_cards VALUES (?, 'customer', 'old-shop')", (card_id,))
            connection.executemany("INSERT INTO loyalty_stamps VALUES (?, ?)", [(card_id, scan) for scan in scan_ids])
        card = loyalty.owned_card(previous, 'customer', card_id)
        self.assertEqual(card['stamps'], 2)
        self.assertEqual(card['reward'], 'Bread')
        self.assertTrue(card['reward_code'])
        self.assertIsNone(card['archived_at'])
        with loyalty.database(previous) as connection:
            self.assertFalse(connection.execute("PRAGMA foreign_key_check").fetchall())
            self.assertCountEqual(
                [row['scan_id'] for row in connection.execute("SELECT scan_id FROM loyalty_stamps")], scan_ids,
            )
            self.assertIsNone(connection.execute("SELECT stamped_at FROM loyalty_stamps").fetchone()[0])
            self.assertEqual(connection.execute("SELECT count(*) FROM loyalty_rewards").fetchone()[0], 1)

    def test_first_enrollment_locks_terms_even_when_the_offer_closes_at_zero_stamps(self):
        code = loyalty.save_merchant_program(self.database, 'merchant', 'Bakery', 2, 'Coffee')
        self.assertFalse(loyalty.merchant_program(self.database, 'merchant')['terms_locked'])
        loyalty.save_merchant_program(self.database, 'merchant', 'Bakery', 3, 'A free baguette')
        qr = loyalty.QR_PREFIX + code
        card = loyalty.enroll(self.database, 'customer', qr)
        self.assertTrue(loyalty.merchant_program(self.database, 'merchant')['terms_locked'])
        with self.assertRaisesRegex(ValueError, 'A customer has joined'):
            loyalty.save_merchant_program(self.database, 'merchant', 'Bakery', 3, 'Coffee')
        with self.assertRaisesRegex(ValueError, 'A customer has joined'):
            loyalty.save_merchant_program(self.database, 'merchant', 'Bakery', 1, 'A free baguette')
        loyalty.save_merchant_program(self.database, 'merchant', 'Bakery Club', 3, 'A free baguette')
        self.assertTrue(loyalty.close_offer(self.database, 'merchant', code))
        with self.assertRaises(loyalty.OfferClosedError):
            loyalty.save_merchant_program(self.database, 'merchant', 'Changed', 3, 'A free baguette')
        current = loyalty.owned_card(self.database, 'customer', card['id'])
        self.assertEqual((current['stamps'], current['stamp_goal'], current['reward']), (0, 3, 'A free baguette'))
        self.assertEqual(current['name'], 'Bakery Club')

    def test_dating_stamps_preserves_undated_rows_and_filters_by_merchant(self):
        loyalty.save_merchant_program(self.database, 'merchant', 'Bakery', 5, 'Bread')
        loyalty.save_merchant_program(self.database, 'other-shop', 'Cafe', 5, 'Coffee')
        qr = loyalty.QR_PREFIX + loyalty.merchant_program(self.database, 'merchant')['code']
        card = loyalty.enroll(self.database, 'customer', qr)
        with loyalty.database(self.database) as connection:
            connection.execute("INSERT INTO loyalty_stamps (card_id, scan_id) VALUES (?, ?)",
                               (card['id'], uuid4().hex))
            connection.execute("ALTER TABLE loyalty_stamps DROP COLUMN stamped_at")
        scan_id = uuid4().hex
        payload = loyalty.MEMBER_QR_PREFIX + card['id']
        self.assertTrue(loyalty.stamp_member_card(self.database, 'merchant', payload, scan_id)['added'])
        self.assertFalse(loyalty.stamp_member_card(self.database, 'merchant', payload, scan_id)['added'])
        with loyalty.database(self.database) as connection:
            dates = [row['stamped_at'] for row in connection.execute(
                "SELECT stamped_at FROM loyalty_stamps ORDER BY stamped_at",
            )]
        self.assertIsNone(dates[0])
        self.assertEqual(datetime.fromisoformat(dates[1]).utcoffset().total_seconds(), 0)
        recorded_date = datetime.fromisoformat(dates[1]).astimezone(ZoneInfo('Europe/Paris')).date()
        self.sign_in('merchant')
        activity = self.client.get(f'/pro/rewards?period=month&date={recorded_date}')
        self.assertIn(b'1 stamp in this period', activity.data)
        self.assertIn(dates[1].encode(), activity.data)
        self.sign_in('other-shop')
        self.assertIn(b'No dated stamps', self.client.get(f'/pro/rewards?date={recorded_date}').data)

    def test_insights_count_returning_customers_by_shop_and_local_day_across_card_cycles(self):
        loyalty.save_merchant_program(self.database, 'merchant', 'Bakery', 10, 'Bread')
        loyalty.save_merchant_program(self.database, 'other-shop', 'Cafe', 10, 'Coffee')
        shop = loyalty.QR_PREFIX + loyalty.merchant_program(self.database, 'merchant')['code']
        other = loyalty.QR_PREFIX + loyalty.merchant_program(self.database, 'other-shop')['code']
        old_card = loyalty.enroll(self.database, 'returning', shop)
        with loyalty.database(self.database) as connection:
            connection.execute("UPDATE loyalty_cards SET archived_at = ? WHERE id = ?",
                               ('2026-12-01T10:00:00+00:00', old_card['id']))
            connection.execute("""
                INSERT INTO loyalty_rewards (card_id, code, card_name, reward, stamp_goal)
                VALUES (?, 'bread-code', 'Bakery', 'Bread', 10)
            """, (old_card['id'],))
        new_card = loyalty.enroll(self.database, 'returning', shop)
        same_day = loyalty.enroll(self.database, 'same-day', shop)
        other_card = loyalty.enroll(self.database, 'same-day', other)
        with loyalty.database(self.database) as connection:
            for card, timestamp in (
                (old_card, '2026-11-26T14:00:00+00:00'),
                (new_card, '2026-12-02T09:00:00+00:00'),
                (same_day, '2026-11-29T23:15:00+00:00'),
                (same_day, '2026-11-30T12:00:00+00:00'),
                (other_card, '2026-11-20T12:00:00+00:00'),
                (new_card, None),
            ):
                connection.execute("INSERT INTO loyalty_stamps VALUES (?, ?, ?)",
                                   (card['id'], uuid4().hex, timestamp))
        report = insights.report(self.database, 'merchant', date(2026, 12, 4), 'week', date(2026, 12, 4))
        self.assertEqual([metric['value'] for metric in report['metrics']], [2, 1, 3, 1])
        self.assertEqual([metric['difference'] for metric in report['metrics']], [1, 1, 2, 1])
        self.assertEqual([bar['count'] for bar in report['bars']], [2, 0, 1, 0, 0])
        self.assertEqual(report['previous_last'], date(2026, 11, 27))
        self.assertEqual(report['counts'], [('Bread', 1)])

        selected = date(2026, 12, 4)
        rolling_week = insights.report(self.database, 'merchant', selected, 'week', selected, days=7)
        self.assertEqual([metric['difference'] for metric in rolling_week['metrics']], [1, 1, 2, 1])
        self.assertEqual([bar['count'] for bar in rolling_week['bars']], [0, 0, 2, 0, 1, 0, 0])
        for days, intervals in ((30, 5), (90, 7)):
            with self.subTest(days=days):
                rolling = insights.report(self.database, 'merchant', selected, 'week', selected, days=days)
                self.assertEqual(rolling['last'], selected)
                self.assertEqual((rolling['last'] - rolling['first']).days + 1, days)
                self.assertEqual((rolling['previous_last'] - rolling['previous_first']).days + 1, days)
                self.assertEqual((rolling['first'] - rolling['previous_last']).days, 1)
                self.assertEqual(len(rolling['bars']), intervals)

    def test_insights_compares_offers_using_unique_shop_members_and_the_latest_visit(self):
        coffee = loyalty.save_merchant_program(self.database, 'merchant', 'Coffee card', 5, 'Coffee')
        lunch = loyalty.save_merchant_program(self.database, 'merchant', 'Lunch card', 5, 'Lunch', new=True)
        other = loyalty.save_merchant_program(self.database, 'other-shop', 'Other card', 5, 'Bread')
        for code, user_id, timestamp in (
            (coffee, 'alex', '2026-12-13T10:00:00+00:00'),
            (coffee, 'sam', None),
            (lunch, 'alex', '2026-11-28T15:00:00+00:00'),
            (lunch, 'morgan', None),
            (other, 'outside', '2026-12-14T15:00:00+00:00'),
        ):
            card = loyalty.enroll(self.database, user_id, loyalty.QR_PREFIX + code)
            if timestamp:
                with loyalty.database(self.database) as connection:
                    connection.execute("INSERT INTO loyalty_stamps VALUES (?, ?, ?)", (card['id'], uuid4().hex, timestamp))
        today = date(2026, 12, 14)
        report = insights.report(self.database, 'merchant', today, 'week', today, days=7)
        offers = {item['code']: item for item in report['offers']}
        self.assertEqual(set(offers), {coffee, lunch})
        for offer in offers.values():
            self.assertEqual((offer['shop_members'], offer['holders'], offer['share']), (3, 2, 66.7))
        self.assertEqual((offers[coffee]['stamps'], offers[coffee]['stamped_customers']), (1, 1))
        self.assertEqual(offers[lunch]['stamps'], 0)
        self.assertEqual(offers[lunch]['last_visit_label'], '28 Nov 2026, 16:00')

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
