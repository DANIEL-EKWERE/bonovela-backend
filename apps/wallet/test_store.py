"""Coin Store, chapter price bands and Short Story Membership (Dec 2026 spec)."""

from datetime import timedelta
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.catalog.models import Chapter, Genre, Story
from apps.users.models import User
from apps.wallet import purchases
from apps.wallet.models import (ChapterUnlock, CoinPackage, FirstPurchaseClaim, StorePurchase, StoreSettings,
                                SubscriptionPlan)
from apps.wallet.services import has_plus, wallet_for


def store_says(order_id, ok=True, expires=None, renewing=False, product='coins_50'):
    return {'order_id': order_id, 'original_id': 'tok-' + order_id, 'product_id': product, 'ok': ok,
            'expires_at': expires, 'auto_renewing': renewing, 'currency': 'NGN', 'price_micros': None, 'raw': {}}


class ChapterPriceTests(TestCase):
    def test_price_bands_and_unlock_rules(self):
        bands = StoreSettings.current()
        for words, coins in [(600, 18), (899, 18), (900, 22), (1000, 25), (1299, 25), (1300, 28), (1500, 30),
                             (1700, 35), (2000, 35), (599, None), (2001, None)]:
            self.assertEqual(bands.chapter_price(words), coins, words)
        author = User.objects.create_user(email='au@example.com', password='Quill_2026x', role=User.ROLE_AUTHOR)
        reader = User.objects.create_user(email='rd@example.com', password='Quill_2026x', email_verified=True)
        story = Story.objects.create(author=author, title='Priced', synopsis='x', genre=Genre.objects.create(name='G', slug='g'),
                                     is_signed=True, in_app=True, status=Story.STATUS_ONGOING, paid_from_chapter=2)
        free = Chapter.objects.create(story=story, number=1, content='word ' * 700, status=Chapter.STATUS_PUBLISHED)
        paid = Chapter.objects.create(story=story, number=2, content='word ' * 1350, status=Chapter.STATUS_PUBLISHED)
        self.assertEqual((free.price, paid.price), (0, 28))
        from apps.wallet.services import unlock_chapter
        before = wallet_for(reader).coins
        self.assertIsNone(unlock_chapter(reader, free))  # free chapters never cost coins
        self.assertEqual(wallet_for(reader).coins, before)
        # Not enough coins: the app is told how many more are needed.
        w = wallet_for(reader)
        w.coins = 10
        w.save()
        reader.bonus_batches.all().delete()
        api = APIClient()
        api.force_authenticate(reader)
        r = api.post(f'/api/books/{story.pk}/chapters/2/unlock/')
        self.assertEqual(r.status_code, 402)
        self.assertEqual((r.data['price'], r.data['needed'], r.data['word_count']), (28, 18, 1350))
        w.coins = 100
        w.save()
        api.post(f'/api/books/{story.pk}/chapters/2/unlock/')
        api.post(f'/api/books/{story.pk}/chapters/2/unlock/')  # a retry doesn't charge twice
        self.assertEqual((wallet_for(reader).coins, ChapterUnlock.objects.filter(user=reader).count()), (72, 1))
        # A paid chapter outside every band can't be sold.
        Chapter.objects.filter(pk=paid.pk).update(word_count=2500)
        paid.refresh_from_db()
        with self.assertRaises(ValidationError):
            unlock_chapter(User.objects.create_user(email='x@example.com', password='Quill_2026x'), paid)


class PurchaseTests(TestCase):
    def setUp(self):
        self.reader = User.objects.create_user(email='rd@example.com', password='Quill_2026x', email_verified=True)
        self.p50 = CoinPackage.objects.get(product_id='coins_50')
        self.weekly = SubscriptionPlan.objects.get(product_id='membership_weekly')

    def test_store_lists_spec_packages_and_first_offer(self):
        api = APIClient()
        api.force_authenticate(self.reader)
        data = api.get('/api/store/').data
        rows = {p['product_id']: p for p in data['packages']}
        self.assertEqual(sorted((p['coins'], p['total_coins']) for p in rows.values()),
                         [(50, 50), (100, 100), (400, 440), (1000, 1200), (2000, 2600), (5000, 7000)])
        self.assertTrue(rows['coins_50']['first_purchase_available'])
        self.assertEqual(rows['coins_50']['first_purchase_bonus'], 100)
        self.assertEqual([p['name'] for p in data['plans']], ['Daily', 'Weekly', 'Monthly'])

    def test_coins_credited_once_after_verification_first_offer_once(self):
        start = wallet_for(self.reader).coins
        with mock.patch('apps.wallet.stores.verify', return_value=store_says('GPA.1', product='coins_50_first')):
            purchases.record(self.reader, 'google', 'coins_50_first', 'tok')
            purchases.record(self.reader, 'google', 'coins_50_first', 'tok')  # repeated notification
        self.assertEqual(wallet_for(self.reader).coins, start + 150)
        self.assertTrue(FirstPurchaseClaim.objects.filter(user=self.reader, package=self.p50).exists())
        self.assertFalse(purchases.first_offer_open(self.reader, self.p50))
        with mock.patch('apps.wallet.stores.verify', return_value=store_says('GPA.2', product='coins_50_first')):
            purchases.record(self.reader, 'google', 'coins_50_first', 'tok2')  # offer already used: plain 50
        self.assertEqual(wallet_for(self.reader).coins, start + 200)
        # The 2,000 offer is tracked separately.
        p2000 = CoinPackage.objects.get(product_id='coins_2000')
        self.assertTrue(purchases.first_offer_open(self.reader, p2000))
        # Unconfirmed payments credit nothing and don't use up an offer.
        with mock.patch('apps.wallet.stores.verify', return_value=store_says('GPA.3', ok=False, product='coins_2000_first')):
            with self.assertRaises(ValidationError):
                purchases.record(self.reader, 'google', 'coins_2000_first', 'tok3')
        self.assertTrue(purchases.first_offer_open(self.reader, p2000))
        self.assertEqual(StorePurchase.objects.filter(user=self.reader).count(), 2)

    def test_membership_extends_trial_once_and_separate_from_coins(self):
        coins = wallet_for(self.reader).coins
        api = APIClient()
        api.force_authenticate(self.reader)
        self.assertTrue(api.get('/api/wallet/membership/').data['trial_available'])
        r = api.post('/api/wallet/membership/trial/')
        self.assertEqual((r.status_code, r.data['plan']), (201, 'Free trial'))
        self.assertTrue(has_plus(self.reader))
        self.assertEqual(api.post('/api/wallet/membership/trial/').status_code, 400)  # once per account
        trial_end = r.data['expires_at']
        expires = timezone.now() + timedelta(days=7)
        with mock.patch('apps.wallet.stores.verify',
                        return_value=store_says('GPA.S1', expires=expires, renewing=True, product='membership_weekly')):
            r = api.post('/api/wallet/purchase/', {'platform': 'google', 'product_id': 'membership_weekly', 'token': 't'})
        self.assertEqual(r.status_code, 200)
        status = r.data['membership']
        # Bought while the trial was active: the week starts when the trial ends.
        self.assertGreaterEqual(status['expires_at'], trial_end + timedelta(days=7))
        self.assertTrue(status['auto_renewing'])
        self.assertEqual(wallet_for(self.reader).coins, coins)  # membership adds no coins

    def test_renewal_sync_extends_and_cancellation_stops(self):
        soon = timezone.now() + timedelta(minutes=30)
        with mock.patch('apps.wallet.stores.verify',
                        return_value=store_says('GPA.S1', expires=soon, renewing=True, product='membership_weekly')):
            purchases.record(self.reader, 'google', 'membership_weekly', 't')
        later = soon + timedelta(days=7)
        with mock.patch('apps.wallet.stores.verify',
                        return_value=store_says('GPA.S1..0', expires=later, renewing=True, product='membership_weekly')):
            self.assertEqual(purchases.sync_renewals(), 1)
        self.assertEqual(StorePurchase.objects.filter(user=self.reader, kind='membership').count(), 2)
        from apps.wallet.stores import StoreError
        StorePurchase.objects.filter(order_id='GPA.S1..0').update(expires_at=timezone.now() + timedelta(minutes=10))
        with mock.patch('apps.wallet.stores.verify', side_effect=StoreError('cancelled')):
            purchases.sync_renewals()
        self.assertFalse(StorePurchase.objects.get(order_id='GPA.S1..0').auto_renewing)


class StoreParsingTests(TestCase):
    """How Google's and Apple's answers are read (the HTTP calls are faked)."""

    def _jws(self, claims):
        import base64
        import json
        enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip('=')  # noqa: E731
        return f'{enc({"alg": "ES256"})}.{enc(claims)}.sig'

    def test_google_and_apple(self):
        from django.test import override_settings
        from apps.wallet import stores
        with mock.patch.object(stores, '_google_access_token', return_value='t'), \
                mock.patch.object(stores, '_http', return_value={'orderId': 'GPA.9', 'purchaseState': 0}):
            p = stores.google_product('coins_100', 'tok')
        self.assertEqual((p['order_id'], p['ok']), ('GPA.9', True))
        with mock.patch.object(stores, '_google_access_token', return_value='t'), \
                mock.patch.object(stores, '_http', return_value={'orderId': 'GPA.9', 'purchaseState': 2}):
            self.assertFalse(stores.google_product('coins_100', 'tok')['ok'])  # pending
        sub = {'latestOrderId': 'GPA.7', 'subscriptionState': 'SUBSCRIPTION_STATE_ACTIVE',
               'lineItems': [{'productId': 'membership_daily', 'expiryTime': '2099-01-01T00:00:00Z',
                              'autoRenewingPlan': {'autoRenewEnabled': True}}]}
        with mock.patch.object(stores, '_google_access_token', return_value='t'), \
                mock.patch.object(stores, '_http', return_value=sub):
            s = stores.google_subscription('membership_daily', 'tok')
        self.assertEqual((s['order_id'], s['ok'], s['auto_renewing'], s['expires_at'].year), ('GPA.7', True, True, 2099))
        with override_settings(APPLE_BUNDLE_ID='com.bonovela.app.bonovela'):
            tx = {'transactionId': '2000', 'originalTransactionId': '1000', 'productId': 'coins_400',
                  'bundleId': 'com.bonovela.app.bonovela', 'currency': 'NGN', 'price': 6174000}
            with mock.patch.object(stores, '_apple_jwt', return_value='j'), \
                    mock.patch.object(stores, '_http', return_value={'signedTransactionInfo': self._jws(tx)}):
                a = stores.apple_product('coins_400', '2000')
            self.assertEqual((a['order_id'], a['ok'], a['currency']), ('2000', True, 'NGN'))
            with mock.patch.object(stores, '_apple_jwt', return_value='j'), \
                    mock.patch.object(stores, '_http', return_value={'signedTransactionInfo': self._jws(
                        {**tx, 'revocationDate': 1})}):
                self.assertFalse(stores.apple_product('coins_400', '2000')['ok'])  # refunded
        with override_settings(GOOGLE_PLAY_SERVICE_ACCOUNT=''):
            stores._google_token['value'] = ''
            with self.assertRaises(stores.StoreError):
                stores.google_product('coins_100', 'tok')  # not configured: nothing is credited


class AdminStoreTests(TestCase):
    def test_admin_edits_prices_and_sees_records(self):
        admin = User.objects.create_user(email='boss@example.com', password='Quill_2026x', role=User.ROLE_ADMIN)
        reader = User.objects.create_user(email='rd@example.com', password='Quill_2026x', email_verified=True)
        self.client.force_login(admin)
        page = self.client.get('/admin-panel/store/')
        for text in ('coins_50_first', '\u20a6715', 'membership_weekly', '600-899: 18', 'Store purchases'):
            self.assertContains(page, text)
        pkg = CoinPackage.objects.get(product_id='coins_400')
        self.client.post('/admin-panel/store/', {'kind': 'package', 'action': 'save', 'id': pkg.pk, 'coins': '400',
                                                 'bonus': '60', 'product_id': 'coins_400', 'price': '4.20',
                                                 'local_price_note': '\u20a66,174'})
        pkg.refresh_from_db()
        self.assertEqual((pkg.bonus, pkg.price_cents), (60, 420))
        r = self.client.post('/admin-panel/store/', {'kind': 'bands', 'bands': '600-899: 18\n850-999: 22'}, follow=True)
        self.assertContains(r, 'overlap')
        self.client.post('/admin-panel/store/', {'kind': 'bands', 'bands': '600-999: 20\n1000-2000: 30', 'trial_hours': '48'})
        cfg = StoreSettings.current()
        self.assertEqual((cfg.chapter_price(950), cfg.chapter_price(1500), cfg.trial_hours), (20, 30, 48))
        purchases.claim_trial(reader)
        found = self.client.get('/admin-panel/store/?q=rd@example.com')
        self.assertContains(found, 'trial used')
        self.assertContains(found, 'Free trial')
        self.client.force_login(reader)
        self.assertEqual(self.client.get('/admin-panel/store/').status_code, 403)
