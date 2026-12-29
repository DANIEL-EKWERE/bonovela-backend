"""RevenueCat purchases (same setup as NoveluX) and Google Sign-In."""

from unittest import mock

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.users.models import User
from apps.wallet.models import CoinPackage, StorePurchase, SubscriptionPlan
from apps.wallet.services import has_plus, wallet_for

RC = 'apps.wallet.revenuecat.subscriber'


def coins_tx(tx_id, date='2026-12-28T10:00:00Z', store='play_store'):
    return {'id': 'rc-' + tx_id, 'store_transaction_id': tx_id, 'purchase_date': date, 'store': store,
            'is_sandbox': False, 'price': {'amount': 1.99, 'currency': 'USD'}}


@override_settings(REVENUECAT_SECRET_KEY='sk_test', REVENUECAT_WEBHOOK_AUTH='Bearer hook-secret')
class RevenueCatTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='rc@example.com', password='Quill_2026x', email_verified=True)
        self.pack = CoinPackage.objects.create(coins=500, bonus=50, price_cents=199, product_id='bonovela_coins_500')
        self.plan = SubscriptionPlan.objects.create(name='Weekly', price_cents=290, days=7, period='week',
                                                    product_id='bonovela_membership_weekly')
        self.api = APIClient()
        self.api.force_authenticate(self.user)

    def buy(self, product_id):
        return self.api.post('/api/wallet/purchase/', {'platform': 'revenuecat', 'product_id': product_id},
                             format='json')

    def test_coins_confirmed_with_revenuecat_and_credited_once(self):
        before = wallet_for(self.user).coins
        with mock.patch(RC, return_value={'non_subscriptions': {'bonovela_coins_500': [coins_tx('GPA.1')]}}) as rc:
            r = self.buy('bonovela_coins_500')
            self.assertEqual(r.status_code, 200, r.data)
            self.buy('bonovela_coins_500')  # a retry doesn't credit twice
        rc.assert_called_with(self.user.pk)  # looked up for the signed-in account only
        self.assertEqual(wallet_for(self.user).coins, before + 550)
        p = StorePurchase.objects.get()
        self.assertEqual((p.platform, p.order_id, p.price_micros), ('google', 'GPA.1', 1_990_000))

    def test_second_purchase_of_same_pack_gets_newest_uncredited(self):
        txs = [coins_tx('GPA.1', '2026-12-01T10:00:00Z')]
        with mock.patch(RC, return_value={'non_subscriptions': {'bonovela_coins_500': txs}}):
            self.buy('bonovela_coins_500')
        txs.append(coins_tx('GPA.2', '2026-12-02T10:00:00Z'))
        with mock.patch(RC, return_value={'non_subscriptions': {'bonovela_coins_500': txs}}):
            self.buy('bonovela_coins_500')
        self.assertEqual(set(StorePurchase.objects.values_list('order_id', flat=True)), {'GPA.1', 'GPA.2'})

    def test_unknown_or_missing_purchase_is_refused(self):
        with mock.patch(RC, return_value={'non_subscriptions': {}}):
            r = self.buy('bonovela_coins_500')
        self.assertEqual((r.status_code, r.data['code']), (400, 'not_confirmed'))
        self.assertFalse(StorePurchase.objects.exists())

    def test_membership_from_subscription(self):
        sub = {'bonovela_membership_weekly:weekly': {
            'expires_date': '2099-01-01T00:00:00Z', 'purchase_date': '2026-12-28T10:00:00Z',
            'store': 'play_store', 'store_transaction_id': 'GPA.9', 'is_sandbox': False}}
        with mock.patch(RC, return_value={'subscriptions': sub}):
            r = self.buy('bonovela_membership_weekly')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(has_plus(self.user))

    def test_webhook_credits_renews_and_checks_secret(self):
        def event(kind, tx, product='bonovela_membership_weekly', **extra):
            return {'event': {'type': kind, 'app_user_id': str(self.user.pk), 'product_id': product,
                              'transaction_id': tx, 'original_transaction_id': 'GPA.orig', 'store': 'PLAY_STORE',
                              'environment': 'PRODUCTION', 'currency': 'NGN', 'price_in_purchased_currency': 4500,
                              'expiration_at_ms': 4_070_908_800_000, **extra}}
        hook = APIClient()
        self.assertEqual(hook.post('/api/wallet/revenuecat-webhook/', event('INITIAL_PURCHASE', 'GPA.10'),
                                   format='json').status_code, 401)
        hook.credentials(HTTP_AUTHORIZATION='Bearer hook-secret')
        for kind, tx in [('INITIAL_PURCHASE', 'GPA.10'), ('RENEWAL', 'GPA.11'), ('RENEWAL', 'GPA.11')]:
            self.assertEqual(hook.post('/api/wallet/revenuecat-webhook/', event(kind, tx), format='json').status_code,
                             200)
        self.assertEqual(StorePurchase.objects.filter(kind=StorePurchase.KIND_MEMBERSHIP).count(), 2)
        self.assertTrue(has_plus(self.user))
        hook.post('/api/wallet/revenuecat-webhook/', event('CANCELLATION', 'GPA.11'), format='json')
        self.assertFalse(StorePurchase.objects.filter(original_id='GPA.orig', auto_renewing=True).exists())
        # Coins bought, then the app died: the webhook still credits them.
        before = wallet_for(self.user).coins
        hook.post('/api/wallet/revenuecat-webhook/',
                  event('NON_RENEWING_PURCHASE', 'GPA.20', product='bonovela_coins_500'), format='json')
        self.assertEqual(wallet_for(self.user).coins, before + 550)
        # Purchases before sign-in (anonymous RevenueCat ID) are skipped.
        r = hook.post('/api/wallet/revenuecat-webhook/',
                      {'event': {'type': 'NON_RENEWING_PURCHASE', 'app_user_id': '$RCAnonymousID:abc',
                                 'product_id': 'bonovela_coins_500', 'transaction_id': 'GPA.30'}}, format='json')
        self.assertEqual(r.data['note'], 'no matching user')


@override_settings(GOOGLE_CLIENT_IDS=['web-client.apps.googleusercontent.com'])
class GoogleSignInTests(TestCase):
    VERIFY = 'apps.api.views._verify_google_id_token'

    def test_creates_account_then_signs_in(self):
        claims = {'email': 'Ada@Gmail.com', 'email_verified': True, 'name': 'Ada Obi', 'given_name': 'Ada',
                  'family_name': 'Obi'}
        with mock.patch(self.VERIFY, return_value=claims):
            r = APIClient().post('/api/auth/google/', {'id_token': 'tok'}, format='json')
            self.assertEqual((r.status_code, r.data['is_new']), (201, True))
            self.assertIn('access', r.data)
            r = APIClient().post('/api/auth/google/', {'id_token': 'tok'}, format='json')
            self.assertEqual((r.status_code, r.data['is_new']), (200, False))
        user = User.objects.get(email='ada@gmail.com')
        self.assertEqual((user.provider, user.email_verified, user.has_usable_password()), ('google', True, False))

    def test_existing_email_account_can_use_google(self):
        User.objects.create_user(email='bo@example.com', password='Quill_2026x')
        with mock.patch(self.VERIFY, return_value={'email': 'bo@example.com', 'email_verified': True}):
            r = APIClient().post('/api/auth/google/', {'id_token': 'tok'}, format='json')
        self.assertEqual(r.status_code, 200)
        self.assertTrue(User.objects.get(email='bo@example.com').email_verified)

    def test_bad_token_rejected(self):
        with mock.patch(self.VERIFY, side_effect=ValueError('Invalid Google token.')):
            r = APIClient().post('/api/auth/google/', {'id_token': 'forged'}, format='json')
        self.assertEqual(r.status_code, 401)

    def test_audience_must_be_our_client(self):
        """A real token-shaped JWT for another app's client ID is refused."""
        import jwt
        from cryptography.hazmat.primitives.asymmetric import rsa

        from apps.api import views
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        token = jwt.encode({'iss': 'https://accounts.google.com', 'aud': 'someone-else', 'email': 'x@y.com',
                            'email_verified': True, 'exp': 4_070_908_800}, key, algorithm='RS256')
        fake = mock.Mock()
        fake.get_signing_key_from_jwt.return_value = mock.Mock(key=key.public_key())
        with mock.patch.object(views, '_google_keys', fake), self.assertRaises(ValueError):
            views._verify_google_id_token(token)
        good = jwt.encode({'iss': 'https://accounts.google.com', 'aud': 'web-client.apps.googleusercontent.com',
                           'email': 'x@y.com', 'email_verified': True, 'exp': 4_070_908_800}, key, algorithm='RS256')
        with mock.patch.object(views, '_google_keys', fake):
            self.assertEqual(views._verify_google_id_token(good)['email'], 'x@y.com')
