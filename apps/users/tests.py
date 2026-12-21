import json
from unittest import mock

from django.test import SimpleTestCase, override_settings


@override_settings(EMAIL_BACKEND='apps.users.mail_backends.RelayBackend', MAIL_RELAY_KEY='test-key',
                   MAIL_RELAY_URL='https://bonovela.com/mail-relay/send.php',
                   DEFAULT_FROM_EMAIL='Bonovela <noreply@bonovela.com>')
class RelayBackendTests(SimpleTestCase):
    def test_sends_html_email_over_https(self):
        from apps.users.emails import send
        with mock.patch('urllib.request.urlopen') as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b'{"ok": true}'
            self.assertTrue(send('ada@example.com', 'Activate your Bonovela account', 'emails/verify.html',
                                 'plain text', {'name': 'Ada', 'button_url': 'https://x', 'button_label': 'GO'}))
        request = urlopen.call_args[0][0]
        body = json.loads(request.data)
        self.assertEqual(request.full_url, 'https://bonovela.com/mail-relay/send.php')
        self.assertEqual((request.get_header('X-relay-key'), body['key']), ('test-key', 'test-key'))
        self.assertEqual((body['to'], body['from_name'], body['text']), (['ada@example.com'], 'Bonovela', 'plain text'))
        self.assertIn('https://x', body['html'])

    def test_relay_refusal_counts_as_failure(self):
        from apps.users.emails import send
        with mock.patch('urllib.request.urlopen') as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b'{"ok": false, "error": "refused"}'
            self.assertFalse(send('ada@example.com', 'Hi', 'emails/verify.html', 'text', {'name': 'Ada'}))

    def test_failure_is_reported_not_raised(self):
        from apps.users.emails import send
        with mock.patch('urllib.request.urlopen', side_effect=OSError('blocked')):
            self.assertFalse(send('ada@example.com', 'Hi', 'emails/verify.html', 'text', {'name': 'Ada'}))


from django.test import TestCase  # noqa: E402


class ReferralTests(TestCase):
    def setUp(self):
        from apps.users.models import User
        self.User = User
        self.ref = User.objects.create_user(email='ref@example.com', password='Quill_2026x', email_verified=True)

    def _signup(self, n, ip='41.58.0.1', code=None):
        from rest_framework.test import APIClient
        r = APIClient(REMOTE_ADDR=ip).post('/api/auth/register/', {
            'email': f'friend{n}@example.com', 'password': 'Quill_2026x',
            'referral_code': code or self.ref.public_id}, format='json')
        self.assertEqual(r.status_code, 201, r.content)
        return self.User.objects.get(email=f'friend{n}@example.com')

    def test_counts_only_after_purchase_blocks_self_and_claims_once(self):
        from apps.users import referrals
        from apps.users.models import IPLog, Referral
        from apps.wallet.services import bonus_balance
        IPLog.objects.create(user=self.ref, ip='102.89.1.1', first_event='login', last_event='login')
        friends = [self._signup(i, ip=f'41.58.0.{i + 1}') for i in range(24)]
        same_ip = self._signup(99, ip='102.89.1.1')  # the referrer's own IP: doesn't count
        self.assertTrue(Referral.objects.get(referred=same_ip).blocked_reason)
        self.assertEqual(referrals.status(self.ref)['qualified'], 0)  # registration alone doesn't count
        for f in friends[:23] + [same_ip]:
            referrals.purchase_made(f)
        s = referrals.status(self.ref)
        self.assertEqual((s['qualified'], s['claimable']), (23, False))
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            referrals.claim(self.ref)
        referrals.purchase_made(friends[23])
        referrals.purchase_made(friends[23])  # a second purchase changes nothing
        self.assertTrue(referrals.status(self.ref)['claimable'])
        before = bonus_balance(self.ref)
        self.client.force_login(self.ref)
        page = self.client.get('/author/invite/')
        self.assertContains(page, '24 / 24')
        self.assertContains(page, self.ref.public_id)
        self.client.post('/author/invite/')
        self.client.post('/author/invite/')  # claimed once only
        self.assertEqual(bonus_balance(self.ref) - before, 350)
        self.assertTrue(referrals.status(self.ref)['claimed'])
        # A referred account can't be referred again, and a code can't refer itself.
        self.assertIsNone(referrals.attach(friends[0], self.ref.public_id))
        self.assertIsNone(referrals.attach(self.ref, self.ref.public_id))

    def test_web_signup_with_link(self):
        r = self.client.get(f'/signup/?ref={self.ref.public_id}')
        self.assertContains(r, f'value="{self.ref.public_id}"')
        self.client.post('/signup/', {'first_name': 'Ada', 'last_name': 'O', 'email': 'web@example.com',
                                      'password': 'Quill_2026x', 'password2': 'Quill_2026x', 'agree': '1',
                                      'ref': self.ref.public_id})
        from apps.users.models import Referral
        self.assertTrue(Referral.objects.filter(referrer=self.ref, referred__email='web@example.com').exists())
