"""Website top-up (Flutterwave) and Earn Rewards for readers."""

import json
from unittest import mock

from django.conf import settings
from django.core.management import call_command
from django.test import TestCase, override_settings

from apps.engagement.models import ReadingTime, TaskClaim
from apps.users.models import User
from apps.wallet.models import CoinPackage, StorePurchase, SubscriptionPlan, WebPayment

FLW = override_settings(FLUTTERWAVE_SECRET_KEY='FLWSECK_TEST-x', FLUTTERWAVE_WEBHOOK_HASH='hash-123')


def flutterwave(payments, verified):
    """A stand-in for Flutterwave's API: POST /payments gives a link; GET
    .../verify answers with [verified] (a dict, or a function of the id)."""
    def call(method, path, payload=None):
        if method == 'POST' and path == '/payments':
            payments.append(payload)
            return {'status': 'success', 'data': {'link': 'https://checkout.flutterwave.com/pay/abc'}}
        data = verified(path.split('/')[2]) if callable(verified) else verified
        return {'status': 'success', 'data': data}
    return mock.patch('apps.wallet.flutterwave._call', side_effect=call)


class WebTopUpTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=1, episodes=1, verbosity=0)

    def setUp(self):
        self.reader = User.objects.get(email='reader@bonovela.app')
        self.client.force_login(self.reader)
        self.package = CoinPackage.objects.filter(is_active=True).exclude(price_cents=0).first()

    def coins(self):
        self.reader.wallet.refresh_from_db()
        return self.reader.wallet.coins

    def test_without_keys_the_store_says_so_and_nothing_starts(self):
        page = self.client.get('/me/top-up/')
        self.assertContains(page, 'being switched on')
        self.client.post('/me/top-up/buy/', {'kind': 'coins', 'item': self.package.pk})
        self.assertFalse(WebPayment.objects.exists())

    @FLW
    def test_buy_coins_pay_return_and_webhook_credit_once(self):
        sent = []
        before = self.coins()
        with flutterwave(sent, {}):
            r = self.client.post('/me/top-up/buy/', {'kind': 'coins', 'item': self.package.pk})
        self.assertRedirects(r, 'https://checkout.flutterwave.com/pay/abc', fetch_redirect_response=False)
        payment = WebPayment.objects.get()
        self.assertEqual((sent[0]['amount'], sent[0]['currency']), (f'{self.package.price_cents / 100:.2f}', 'USD'))
        self.assertEqual(sent[0]['customer']['email'], self.reader.email)
        paid = {'id': 9001, 'tx_ref': payment.tx_ref, 'status': 'successful', 'currency': 'USD',
                'amount': self.package.price_cents / 100}
        with flutterwave([], paid):
            r = self.client.get('/me/top-up/done/', {'status': 'successful', 'tx_ref': payment.tx_ref,
                                                     'transaction_id': 9001}, follow=True)
            self.assertContains(r, 'Payment received')
            # The webhook for the same payment changes nothing.
            hook = self.client.post('/payments/flutterwave/webhook/', json.dumps({'data': paid}),
                                    content_type='application/json', HTTP_VERIF_HASH='hash-123')
        self.assertEqual(hook.status_code, 200)
        self.assertEqual(self.coins(), before + self.package.coins + self.package.bonus)
        payment.refresh_from_db()
        self.assertEqual(payment.status, WebPayment.STATUS_PAID)
        self.assertEqual(StorePurchase.objects.filter(platform='web').count(), 1)

    @FLW
    def test_underpaid_wrong_currency_and_forged_webhook_are_refused(self):
        with flutterwave([], {}):
            self.client.post('/me/top-up/buy/', {'kind': 'coins', 'item': self.package.pk})
        payment = WebPayment.objects.get()
        before = self.coins()
        for bad in ({'amount': 0.5, 'currency': 'USD'}, {'amount': 999, 'currency': 'NGN'}):
            data = {'id': 77, 'tx_ref': payment.tx_ref, 'status': 'successful', **bad}
            with flutterwave([], data):
                self.client.get('/me/top-up/done/', {'status': 'successful', 'tx_ref': payment.tx_ref,
                                                     'transaction_id': 77})
        self.assertEqual(self.coins(), before)
        r = self.client.post('/payments/flutterwave/webhook/', json.dumps({'data': {'id': 1, 'tx_ref': payment.tx_ref}}),
                             content_type='application/json', HTTP_VERIF_HASH='wrong')
        self.assertEqual(r.status_code, 401)

    @FLW
    def test_membership_bought_on_the_web_extends_the_current_one(self):
        from apps.wallet import purchases
        plan = SubscriptionPlan.objects.filter(is_active=True).exclude(price_cents=0).first()
        for n in (1, 2):
            with flutterwave([], {}):
                self.client.post('/me/top-up/buy/', {'kind': 'membership', 'item': plan.pk})
            payment = WebPayment.objects.filter(kind='membership').first()
            paid = {'id': 500 + n, 'tx_ref': payment.tx_ref, 'status': 'successful', 'currency': 'USD',
                    'amount': plan.price_cents / 100}
            with flutterwave([], paid):
                self.client.get('/me/top-up/done/', {'status': 'successful', 'tx_ref': payment.tx_ref,
                                                     'transaction_id': 500 + n})
        status = purchases.status(self.reader)
        self.assertTrue(status['active'])
        self.assertNotContains(self.client.get('/me/top-up/'), 'Renews automatically')
        # The free trial is gone: no card on the website, and the server won't start one.
        self.assertNotContains(self.client.get('/me/top-up/'), 'Free 24-hour trial')
        self.assertFalse(purchases.status(self.reader)['trial_available'])
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            purchases.claim_trial(self.reader)
        self.assertFalse(self.reader.subscriptions.filter(source='trial').exists())
        subs = list(self.reader.subscriptions.order_by('starts_at'))
        self.assertEqual(subs[1].starts_at, subs[0].ends_at)  # the second purchase starts when the first ends


class WebRewardsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=1, episodes=1, verbosity=0)

    def setUp(self):
        self.reader = User.objects.get(email='reader@bonovela.app')
        self.client.force_login(self.reader)

    def test_check_in_tasks_and_reading_rewards(self):
        from apps.wallet.rewards import summary
        page = self.client.get('/me/rewards/')
        for text in ('Daily Check-in', 'Verify your email', 'Follow us on Instagram', 'Invite Friends',
                     'Read for 30 minutes'):
            self.assertContains(page, text)
        self.client.post('/me/rewards/', {'action': 'check_in'})
        r = self.client.post('/me/rewards/', {'action': 'check_in'}, follow=True)
        self.assertContains(r, 'Already checked in today')
        self.assertEqual(summary(self.reader)['checkin']['streak'], 1)
        self.client.post('/me/rewards/', {'action': 'instagram'})
        self.client.post('/me/rewards/', {'action': 'instagram'})
        self.assertEqual(TaskClaim.objects.filter(user=self.reader, key='instagram').count(), 1)
        # Reading minutes from the chapter page count once per ~minute.
        self.client.post('/me/rewards/reading/')
        self.client.post('/me/rewards/reading/')
        self.assertEqual(ReadingTime.objects.get(user=self.reader).minutes, 1)
        r = self.client.post('/me/rewards/', {'action': 'reading', 'minutes': 30}, follow=True)
        self.assertContains(r, 'more minutes to go')
        ReadingTime.objects.filter(user=self.reader).update(minutes=31)
        self.client.post('/me/rewards/', {'action': 'reading', 'minutes': 30})
        self.assertTrue(TaskClaim.objects.filter(user=self.reader, key='read_30').exists())
        # The app sees the same check-in and claims.
        from rest_framework.test import APIClient
        api = APIClient()
        api.force_authenticate(self.reader)
        data = api.get('/api/rewards/').data
        self.assertTrue(data['checkin']['checked_in_today'])
        self.assertTrue(data['one_time_tasks']['instagram']['done'])


class RefundDisputeTests(TestCase):
    """Refunds and chargebacks take back what was bought, once; disputes won
    are restored; repeat offenders are flagged and can be blocked."""

    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=1, episodes=1, verbosity=0)

    def setUp(self):
        self.reader = User.objects.get(email='reader@bonovela.app')
        self.package = CoinPackage.objects.filter(is_active=True).exclude(price_cents=0).order_by('coins').first()

    def coins(self):
        self.reader.wallet.refresh_from_db()
        return self.reader.wallet.coins

    def buy(self, platform='web', item=None, n=1):
        from apps.wallet import purchases
        item = item or self.package
        kind = 'coins' if isinstance(item, CoinPackage) else 'membership'
        return purchases.credit_item(self.reader, platform, kind, item, False, {
            'ok': True, 'order_id': f'{platform}-order-{n}', 'original_id': '', 'product_id': 'x', 'currency': 'USD',
            'price_micros': item.price_cents * 10_000, 'raw': {}, 'expires_at': None, 'auto_renewing': False})

    @FLW
    def test_flutterwave_refund_takes_coins_back_once(self):
        from apps.engagement.models import InboxMessage
        from apps.finance.models import RefundCase
        from apps.wallet.models import Transaction
        start = self.coins()
        p = self.buy()
        WebPayment.objects.create(user=self.reader, tx_ref='BNV-REFUND1', kind='coins', package=self.package,
                                  amount_cents=self.package.price_cents, status='paid', flw_transaction_id='4242',
                                  purchase=p)
        self.assertEqual(self.coins(), start + p.coins + p.bonus)
        hook = {'event': 'refund.completed', 'data': {'tx_ref': 'BNV-REFUND1', 'status': 'completed'}}
        for _ in range(2):  # Flutterwave may send it twice
            self.client.post('/payments/flutterwave/webhook/', json.dumps(hook), content_type='application/json',
                             HTTP_VERIF_HASH='hash-123')
        self.assertEqual(self.coins(), start)
        p.refresh_from_db()
        self.assertEqual(p.status, StorePurchase.STATUS_REFUNDED)
        self.assertEqual(Transaction.objects.get(reference=p.order_id).status, Transaction.STATUS_REVERSED)
        case = RefundCase.objects.get(purchase=p)
        self.assertEqual((case.processor, case.coins_removed), ('Flutterwave', p.coins + p.bonus))
        self.assertTrue(InboxMessage.objects.filter(user=self.reader, kind='purchase_reversed').exists())

    def test_spent_coins_never_go_below_zero(self):
        from apps.wallet import reversals
        from apps.wallet.models import Wallet
        p = self.buy()
        Wallet.objects.filter(user=self.reader).update(coins=10)
        reversals.reverse(p, reversals.REFUND)
        p.refresh_from_db()
        self.assertEqual((self.coins(), p.coins_taken), (0, 10))

    def test_refunded_membership_ends_and_later_time_moves_up(self):
        from django.utils import timezone

        from apps.wallet import reversals
        plan = SubscriptionPlan.objects.filter(is_active=True).exclude(price_cents=0).order_by('days').first()
        first, second = self.buy(item=plan, n=1), self.buy(item=plan, n=2)
        end_before = self.reader.subscriptions.order_by('-ends_at').first().ends_at
        reversals.reverse(first, reversals.REFUND)
        subs = list(self.reader.subscriptions.filter(ends_at__gt=timezone.now()).order_by('starts_at'))
        self.assertEqual(len(subs), 1)  # the refunded block is over; the second now runs from today
        self.assertLess(subs[0].starts_at, timezone.now() + timezone.timedelta(minutes=1))
        self.assertAlmostEqual((end_before - subs[0].ends_at).total_seconds(), plan.days * 86400, delta=120)
        second.refresh_from_db()
        self.assertIsNone(second.reversed_at)

    @FLW
    def test_chargeback_then_dispute_won_restores(self):
        start = self.coins()
        p = self.buy()
        WebPayment.objects.create(user=self.reader, tx_ref='BNV-DISPUTE1', kind='coins', package=self.package,
                                  amount_cents=self.package.price_cents, status='paid', purchase=p)
        post = lambda status: self.client.post(  # noqa: E731
            '/payments/flutterwave/webhook/', json.dumps({'event': 'chargeback.updated',
                                                          'data': {'tx_ref': 'BNV-DISPUTE1', 'status': status}}),
            content_type='application/json', HTTP_VERIF_HASH='hash-123')
        post('initiated')
        p.refresh_from_db()
        self.assertEqual((p.status, self.coins()), (StorePurchase.STATUS_DISPUTED, start))
        post('declined')  # decided in Bonovela's favour
        p.refresh_from_db()
        self.assertEqual((p.status, self.coins()), (StorePurchase.STATUS_VERIFIED, start + p.coins + p.bonus))

    def test_google_play_refund_through_revenuecat(self):
        from apps.wallet import revenuecat
        start = self.coins()
        p = self.buy(platform='google')
        note = revenuecat.handle({'type': 'CANCELLATION', 'cancel_reason': 'CUSTOMER_SUPPORT',
                                  'app_user_id': str(self.reader.pk), 'transaction_id': p.order_id,
                                  'product_id': 'x', 'store': 'PLAY_STORE'})
        self.assertEqual(note, 'refunded')
        self.assertEqual(self.coins(), start)
        note = revenuecat.handle({'type': 'REFUND_REVERSED', 'app_user_id': str(self.reader.pk),
                                  'transaction_id': p.order_id, 'product_id': 'x', 'store': 'PLAY_STORE'})
        self.assertEqual((note, self.coins()), ('restored', start + p.coins + p.bonus))

    @FLW
    def test_finance_records_flags_blocks_and_restores(self):
        from apps.finance.models import RefundCase
        admin = User.objects.filter(is_superuser=True).first() or User.objects.filter(role=User.ROLE_ADMIN).first()
        self.client.force_login(admin)
        a, b = self.buy(n=1), self.buy(n=2)
        self.client.post('/finance/refunds/', {'action': 'reverse', 'reference': a.order_id, 'kind': 'refund'})
        r = self.client.post('/finance/refunds/', {'action': 'reverse', 'reference': b.order_id, 'kind': 'chargeback'},
                             follow=True)
        self.assertContains(r, 'Dispute won: restore')
        page = self.client.get('/finance/refunds/?tab=resolved')
        self.assertContains(page, self.reader.email)  # 2 reversals: to review
        self.assertContains(page, 'Block purchases')
        self.client.post('/finance/refunds/', {'action': 'block', 'user': self.reader.pk})
        self.client.force_login(self.reader)
        with flutterwave([], {}):
            r = self.client.post('/me/top-up/buy/', {'kind': 'coins', 'item': self.package.pk}, follow=True)
        self.assertContains(r, 'Purchases on this account are paused')
        self.assertFalse(WebPayment.objects.exists())
        self.client.force_login(admin)
        case = RefundCase.objects.get(purchase=b)
        before = self.coins()
        self.client.post(f'/finance/refunds/{case.pk}/', {'action': 'restore'})
        self.assertEqual(self.coins(), before + b.coins + b.bonus)


class SignOutAndExpiredPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=1, episodes=1, verbosity=0)

    def test_sign_out_never_blocked_and_expired_forms_explained(self):
        from django.test import Client
        browser = Client(enforce_csrf_checks=True)  # like a real browser: form tokens are checked
        browser.force_login(User.objects.get(email='reader@bonovela.app'))
        r = browser.post('/logout/')  # a stale page's sign-out button (no valid token)
        self.assertRedirects(r, '/', fetch_redirect_response=False)
        self.assertEqual(browser.get('/me/').status_code, 302)  # signed out
        browser.force_login(User.objects.get(email='reader@bonovela.app'))
        r = browser.post('/me/settings/', {'pen_name': 'X'})  # any other form without a valid token
        self.assertEqual(r.status_code, 403)
        self.assertContains(r, 'This page has expired', status_code=403)
        self.assertNotContains(r, 'CSRF verification failed', status_code=403)
