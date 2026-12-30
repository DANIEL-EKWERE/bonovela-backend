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


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class AccountDeletionTests(TestCase):
    """The Google Play account-deletion link, the API and what gets kept."""

    def setUp(self):
        from django.core.cache import cache

        from apps.catalog.models import Story
        from apps.engagement.models import LibraryEntry
        from apps.users.models import IPLog, User
        from apps.wallet.models import Transaction
        cache.clear()
        self.User = User
        self.user = User.objects.create_user(email='Ada@Example.com', username='ada', password='pink_reads27',
                                             pen_name='Ada', role=User.ROLE_AUTHOR)
        writer = User.objects.create_user(email='w@x.com', username='w', password='pink_reads27',
                                          role=User.ROLE_AUTHOR)
        self.book = Story.objects.create(author=writer, title='Some Book', is_signed=True)
        self.draft = Story.objects.create(author=self.user, title='My Draft')
        LibraryEntry.objects.create(user=self.user, story=self.book)
        IPLog.objects.create(user=self.user, ip='1.2.3.4', first_event='login', last_event='login')
        self.tx = Transaction.objects.create(user=self.user, kind=Transaction.KIND_TOP_UP, title='Top up',
                                             coins=100, price_cents=105)

    def _assert_erased(self):
        from apps.catalog.models import Story
        from apps.engagement.models import LibraryEntry
        from apps.users.models import AccountDeletion, IPLog
        from apps.wallet.models import Transaction
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertTrue(self.user.email.endswith('@deleted.invalid'))
        self.assertEqual(self.user.pen_name, 'Deleted user')
        self.assertFalse(self.user.has_usable_password())
        self.assertFalse(LibraryEntry.objects.filter(user=self.user).exists())
        self.assertFalse(IPLog.objects.filter(user=self.user).exists())
        self.assertFalse(Story.objects.filter(pk=self.draft.pk).exists())
        self.assertTrue(Transaction.objects.filter(pk=self.tx.pk).exists())  # kept for the law, anonymised
        rec = AccountDeletion.objects.get(user=self.user)
        self.assertEqual(rec.status, AccountDeletion.STATUS_DONE)
        self.assertNotIn('ada', rec.email_hash.lower())
        # The email can be used for a new account again.
        self.User.objects.create_user(email='ada@example.com', username='ada2', password='pink_reads27')

    def test_public_page_and_email_confirmation(self):
        from django.core import mail
        self.assertContains(self.client.get('/account/delete/'), 'Delete your Bonovela account')
        self.assertContains(self.client.get('/privacy/'), '/account/delete/')
        r = self.client.post('/account/delete/', {'email': 'ada@example.com'})
        self.assertContains(r, 'confirmation link')
        self.assertEqual(len(mail.outbox), 1)
        link = next(w for w in mail.outbox[0].body.split() if '/account/delete/' in w)
        path = link.split('bonovela.com')[-1] if 'bonovela.com' in link else link[link.index('/account'):]
        self.assertContains(self.client.get(path), 'Delete my account')
        self.client.post(path, {'confirm': 'yes', 'reason': 'Too busy'})
        self._assert_erased()
        self.assertContains(self.client.get(path), 'expired or was already used')  # one-time link

    def test_unknown_email_gets_same_answer_and_no_mail(self):
        from django.core import mail
        r = self.client.post('/account/delete/', {'email': 'nobody@example.com'})
        self.assertContains(r, 'confirmation link')
        self.assertEqual(len(mail.outbox), 0)

    def test_api_needs_password_then_deletes(self):
        from rest_framework.test import APIClient
        c = APIClient()
        c.force_authenticate(self.user)
        self.assertEqual(c.post('/api/auth/delete-account/', {'password': 'wrong'}, format='json').status_code, 400)
        r = c.post('/api/auth/delete-account/', {'password': 'pink_reads27'}, format='json')
        self.assertEqual(r.data['status'], 'deleted')
        self._assert_erased()
        # The old login no longer works.
        r = APIClient().post('/api/auth/token/', {'email': 'ada@example.com', 'password': 'pink_reads27'}, format='json')
        self.assertNotEqual(r.status_code, 200)

    def test_social_account_confirms_with_word(self):
        from rest_framework.test import APIClient
        self.user.set_unusable_password()
        self.user.provider = 'google'
        self.user.save()
        c = APIClient()
        c.force_authenticate(self.user)
        self.assertEqual(c.post('/api/auth/delete-account/', {}, format='json').status_code, 400)
        self.assertEqual(c.post('/api/auth/delete-account/', {'confirm': 'DELETE'}, format='json').data['status'],
                         'deleted')

    def test_signed_author_is_switched_off_and_queued_for_staff(self):
        from rest_framework.test import APIClient

        from apps.users.models import AccountDeletion
        self.draft.is_signed = True
        self.draft.save()
        c = APIClient()
        c.force_authenticate(self.user)
        r = c.post('/api/auth/delete-account/', {'password': 'pink_reads27'}, format='json')
        self.assertEqual(r.data['status'], 'review')
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        rec = AccountDeletion.objects.get(user=self.user)
        self.assertEqual(rec.status, AccountDeletion.STATUS_REVIEW)
        self.assertIn('Has signed (contracted) books', rec.review_reasons)
        # Staff finish it from Django admin.
        from apps.users.deletion import delete_account
        admin = self.User.objects.create_superuser(email='root@x.com', username='root', password='pink_reads27')
        delete_account(self.user, source='app', handled_by=admin)
        rec.refresh_from_db()
        self.assertEqual(rec.status, AccountDeletion.STATUS_DONE)

    def test_staff_cannot_self_delete(self):
        from rest_framework.test import APIClient
        se = self.User.objects.create_user(email='se@x.com', username='se', password='pink_reads27',
                                           role=self.User.ROLE_SE)
        c = APIClient()
        c.force_authenticate(se)
        self.assertEqual(c.post('/api/auth/delete-account/', {'password': 'pink_reads27'}, format='json').status_code,
                         403)


class DeviceTokenTests(TestCase):
    """Push tokens from the app (Firebase Cloud Messaging)."""

    def test_register_link_unlink(self):
        from rest_framework.test import APIClient

        from apps.users.models import DeviceToken, User
        anon = APIClient()
        self.assertEqual(anon.post('/api/devices/', {'token': 'fcm-1', 'platform': 'android'}, format='json')
                         .status_code, 200)
        self.assertIsNone(DeviceToken.objects.get(token='fcm-1').user)
        user = User.objects.create_user(email='p@x.com', username='p', password='pink_reads27')
        signed = APIClient()
        signed.force_authenticate(user)
        signed.post('/api/devices/', {'token': 'fcm-1', 'platform': 'ios'}, format='json')
        d = DeviceToken.objects.get(token='fcm-1')
        self.assertEqual((d.user, d.platform, DeviceToken.objects.count()), (user, 'ios', 1))
        anon.post('/api/devices/remove/', {'token': 'fcm-1'}, format='json')
        self.assertIsNone(DeviceToken.objects.get(token='fcm-1').user)
        self.assertEqual(anon.post('/api/devices/', {}, format='json').status_code, 400)
