"""Notification centre (bell) and contract notifications/control."""

from django.core import mail
from django.core.management import call_command
from django.test import TestCase

from apps.catalog.models import Story
from apps.editorial import services
from apps.editorial.models import ContractApplication as App
from apps.engagement.models import InboxMessage
from apps.engagement.notify import notify
from apps.users.models import User


class NotificationCentreTests(TestCase):
    def setUp(self):
        self.author = User.objects.create_user(email='ada@example.com', password='Quill_2026x',
                                               role=User.ROLE_AUTHOR, pen_name='Moon Quill', email_verified=True)
        InboxMessage.objects.filter(user=self.author).delete()  # the welcome message

    def test_notify_saves_once_and_emails_after_commit(self):
        with self.captureOnCommitCallbacks(execute=True):
            msg = notify(self.author, 'Hello', 'Body text', kind='test', url='/author/', key='evt:1', email=True)
        self.assertEqual(InboxMessage.objects.get(pk=msg.pk).email_status, InboxMessage.EMAIL_SENT)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Body text', mail.outbox[0].body)
        self.assertIsNone(notify(self.author, 'Hello', 'Again', key='evt:1', email=True))  # duplicate event
        self.assertEqual((InboxMessage.objects.count(), len(mail.outbox)), (1, 1))

    def test_bell_page_mark_read_and_open(self):
        a = notify(self.author, 'First', 'One', url='/author/home/')
        notify(self.author, 'Second', 'Two')
        self.client.force_login(self.author)
        page = self.client.get('/author/notifications/')
        self.assertContains(page, 'aria-label="Notifications, 2 unread"')
        self.assertContains(page, 'Mark all as read')
        self.assertContains(self.client.get('/author/notifications/?unread=1'), 'First')
        # Clicking a notification marks it read and follows its link.
        r = self.client.get(f'/notifications/{a.pk}/')
        self.assertRedirects(r, '/author/home/', fetch_redirect_response=False)
        a.refresh_from_db()
        self.assertTrue(a.is_read and a.read_at)
        self.client.post('/author/notifications/', {'action': 'read_all'})
        self.assertFalse(InboxMessage.objects.filter(user=self.author, is_read=False).exists())
        # Another user's notification can't be opened.
        other = User.objects.create_user(email='bo@example.com', password='Quill_2026x', role=User.ROLE_AUTHOR)
        theirs = notify(other, 'Private', 'x')
        self.assertEqual(self.client.get(f'/notifications/{theirs.pk}/').status_code, 404)


class ContractControlTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=3, episodes=1, verbosity=0)

    def setUp(self):
        self.se = User.objects.get(email='se@bonovela.app')
        self.ce = User.objects.get(email='ce@bonovela.app')
        self.admin = User.objects.get(email='admin@bonovela.app')
        self.story = Story.objects.filter(editor=self.se, is_signed=True).first()
        Story.objects.filter(pk=self.story.pk).update(is_signed=False)
        self.story.refresh_from_db()
        self.story.applications.all().delete()
        self.app = App.objects.create(story=self.story)
        self.author = self.story.author

    def titles(self):
        return list(InboxMessage.objects.filter(user=self.author).order_by('pk').values_list('title', flat=True))

    def test_approve_send_sign_notify_and_record_history(self):
        with self.captureOnCommitCallbacks(execute=True):
            services.se_decide(self.app, self.se, 'approve')
        self.assertIn('Book Approved for Contract', self.titles())
        self.assertTrue(any('approved for a publishing contract' in m.body for m in mail.outbox))
        with self.captureOnCommitCallbacks(execute=True):
            services.ce_send_contract(self.app, self.ce)
        self.assertIn('Your Bonovela Contract Is Ready', self.titles())
        services.author_sign(self.app, self.app.signer_name)
        services.countersign(self.app, self.ce)
        self.assertIn('Contract Signed', self.titles())
        self.assertEqual(list(self.app.events.values_list('action', flat=True)),
                         ['se_approved', 'contract_sent', 'author_signed', 'signed'])

    def test_decline_notifies_with_reason_and_email(self):
        with self.captureOnCommitCallbacks(execute=True):
            services.se_decide(self.app, self.se, 'reject', 'Pacing is too slow.')
        msg = InboxMessage.objects.get(user=self.author, kind='contract_declined')
        self.assertEqual(msg.title, 'Contract Application Declined')
        self.assertIn('Pacing is too slow.', msg.body)
        self.assertEqual(msg.email_status, InboxMessage.EMAIL_SENT)

    def test_reject_after_approval_and_return_to_se(self):
        services.se_decide(self.app, self.se, 'approve')
        # The CE returns it to the SE (author not told), then the SE rejects it with a reason.
        self.client.force_login(self.ce)
        self.client.post(f'/editorial/submissions/{self.app.pk}/', {'action': 'return_to_se', 'reason': 'Check ch 3.'})
        self.app.refresh_from_db()
        self.assertEqual(self.app.status, App.STATUS_PENDING)
        self.assertTrue(InboxMessage.objects.filter(user=self.se, kind='returned_to_se').exists())
        services.se_decide(self.app, self.se, 'approve')
        self.client.force_login(self.se)
        r = self.client.post(f'/editorial/submissions/{self.app.pk}/', {'action': 'reject_approved', 'reason': ''},
                             follow=True)
        self.assertContains(r, 'Give a reason')  # a reason is required
        self.client.post(f'/editorial/submissions/{self.app.pk}/', {'action': 'reject_approved', 'reason': 'Too short.'})
        self.app.refresh_from_db()
        self.assertEqual((self.app.status, self.app.rejection_reason), (App.STATUS_REJECTED, 'Too short.'))
        self.assertTrue(self.story.chapters.exists())  # rejection never deletes the book
        self.assertEqual(list(self.app.events.values_list('action', 'actor__email')),
                         [('se_approved', 'se@bonovela.app'), ('returned_to_se', 'ce@bonovela.app'),
                          ('se_approved', 'se@bonovela.app'), ('rejected', 'se@bonovela.app')])

    def test_revoke_only_unsigned_and_terminate_signed_through_admin(self):
        services.se_decide(self.app, self.se, 'approve')
        services.ce_send_contract(self.app, self.ce)
        self.client.force_login(self.se)
        page = self.client.get(f'/editorial/submissions/{self.app.pk}/')
        self.assertContains(page, 'Revoke contract')
        self.assertContains(page, 'Contract history')
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f'/editorial/submissions/{self.app.pk}/', {'action': 'revoke', 'reason': 'Wrong type.'})
        self.app.refresh_from_db()
        self.assertEqual(self.app.status, App.STATUS_REVOKED)
        msg = InboxMessage.objects.get(user=self.author, kind='contract_revoked')
        self.assertEqual(msg.title, 'Contract Revoked')
        self.assertIn('Wrong type.', msg.body)
        self.assertIn('(Senior Editor)', msg.body)
        # A signed contract can't be revoked; it is terminated by CE request + admin confirmation.
        app2 = App.objects.create(story=self.story)
        services.se_decide(app2, self.se, 'approve')
        services.ce_send_contract(app2, self.ce)
        services.author_sign(app2, app2.signer_name)
        services.countersign(app2, self.ce)
        from django.core.exceptions import ValidationError, PermissionDenied
        with self.assertRaises(ValidationError):
            services.revoke_contract(app2, self.ce, 'nope')
        with self.assertRaises(PermissionDenied):
            services.request_termination(app2, self.se, 'SE cannot')
        services.request_termination(app2, self.ce, 'Breach of the content policy.')
        with self.assertRaises(PermissionDenied):
            services.decide_termination(app2, self.ce, True)  # the CE can't confirm their own request
        self.client.force_login(self.admin)
        self.assertContains(self.client.get('/editorial/contracts/?tab=terminations'), 'Confirm or withdraw')
        self.client.post(f'/editorial/submissions/{app2.pk}/', {'action': 'confirm_termination'})
        app2.refresh_from_db()
        self.story.refresh_from_db()
        self.assertEqual(app2.status, App.STATUS_TERMINATED)
        self.assertFalse(self.story.is_signed)
        self.assertTrue(self.story.chapters.exists())
        self.assertTrue(InboxMessage.objects.filter(user=self.author, kind='contract_terminated').exists())


class PayToReadNotificationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=3, episodes=1, verbosity=0)

    def test_eligibility_once_then_decisions(self):
        from django.conf import settings
        from django.test import override_settings
        from apps.catalog.models import Chapter
        from apps.editorial.models import PayToReadApplication
        se = User.objects.get(email='se@bonovela.app')
        story = Story.objects.filter(editor=se, is_signed=True, is_short=False, paid_from_chapter__isnull=True).first()
        story.pay_to_read_applications.all().delete()
        author = story.author
        InboxMessage.objects.filter(user=author).delete()
        words = story.total_words
        with override_settings(BONOVELA={**settings.BONOVELA, 'PAY_TO_READ_MIN_WORDS': words + 50}):
            with self.captureOnCommitCallbacks(execute=True):
                services.check_pay_to_read_eligibility(story)  # below the threshold: nothing
            self.assertFalse(InboxMessage.objects.filter(user=author, kind='ptr_eligible').exists())
            last = story.chapters.order_by('-number').first()
            with self.captureOnCommitCallbacks(execute=True):  # publishing a chapter crosses it
                Chapter.objects.create(story=story, number=last.number + 1, title='More',
                                       content='word ' * 700, status=Chapter.STATUS_PUBLISHED)
            with self.captureOnCommitCallbacks(execute=True):  # ...and another one doesn't repeat it
                Chapter.objects.create(story=story, number=last.number + 2, title='Even more',
                                       content='word ' * 700, status=Chapter.STATUS_PUBLISHED)
            note = InboxMessage.objects.get(user=author, kind='ptr_eligible')
            self.assertEqual(note.title, 'Your Book Is Eligible for Pay-to-Read!')
            self.client.force_login(author)
            page = self.client.get('/author/notifications/')
            self.assertContains(page, 'Apply for Pay-to-Read')
            self.assertContains(page, 'Maybe later')
            self.client.post('/author/notifications/', {'id': note.pk})  # Maybe later
            self.assertContains(self.client.get(f'/author/stories/{story.pk}/chapters/'), 'Eligible')
            self.assertNotContains(self.client.get('/author/'), 'Apply for Pay-to-Read')  # no permanent card
            app = services.apply_pay_to_read(story, 2)
            with self.captureOnCommitCallbacks(execute=True):
                services.decide_pay_to_read(se, app, False, note='Too many typos.')
            declined = InboxMessage.objects.get(user=author, kind='ptr_declined')
            self.assertIn('Too many typos.', declined.body)
            self.assertEqual(declined.email_status, InboxMessage.EMAIL_SENT)
            story.refresh_from_db()
            self.assertTrue(story.can_apply_pay_to_read)  # may apply again
            app2 = services.apply_pay_to_read(story, 2)
            services.decide_pay_to_read(se, app2, True)
            self.assertEqual(InboxMessage.objects.get(user=author, kind='ptr_approved').title, 'Pay-to-Read Approved!')


class PromotionNotificationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=3, episodes=1, verbosity=0)

    def test_request_decline_approve_live_and_end(self):
        from datetime import timedelta
        from django.utils import timezone
        from apps.editorial.models import Promotion
        se = User.objects.get(email='se@bonovela.app')
        ce = User.objects.get(email='ce@bonovela.app')
        story = Story.objects.filter(editor=se, is_signed=True).first()
        author = story.author
        InboxMessage.objects.filter(user=author).delete()
        today = timezone.localdate()
        self.client.force_login(se)
        self.client.post('/editorial/promotions/', {'action': 'request', 'story': story.pk, 'sections': ['trending'],
                                                    'start_date': (today - timedelta(days=1)).isoformat(),
                                                    'end_date': today.isoformat(), 'reason': 'x'})
        self.assertFalse(story.promotion_requests.exists())  # a start date in the past is refused
        for _ in range(2):
            self.client.post('/editorial/promotions/', {
                'action': 'request', 'story': story.pk, 'sections': ['trending', 'editors_pick'],
                'start_date': (today + timedelta(days=2)).isoformat(),
                'end_date': (today + timedelta(days=8)).isoformat(), 'reason': 'Readers love it'})
        first, second = story.promotion_requests.order_by('pk')
        self.client.force_login(ce)
        page = self.client.get('/editorial/promotions/')
        self.assertContains(page, "Trending, Editor&#x27;s Pick")  # the CE sees sections...
        self.assertContains(page, (today + timedelta(days=2)).strftime('%b %d, %Y'))  # ...and dates
        self.client.post('/editorial/promotions/', {'action': 'reject', 'request': first.pk, 'note': ''})
        first.refresh_from_db()
        self.assertEqual(first.status, 'pending')  # declining needs a reason
        self.client.post('/editorial/promotions/', {'action': 'reject', 'request': first.pk, 'note': 'Already featured.'})
        declined = InboxMessage.objects.get(user=se, kind='promotion_declined')
        self.assertIn('Already featured.', declined.body)
        self.assertFalse(InboxMessage.objects.filter(user=author).exists())  # the author hears nothing of a decline
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post('/editorial/promotions/', {'action': 'approve', 'request': second.pk,
                                                        'sections': ['trending'],
                                                        'start_date': (today + timedelta(days=2)).isoformat(),
                                                        'end_date': (today + timedelta(days=8)).isoformat()})
        note = InboxMessage.objects.get(user=author, kind='promotion_approved')
        self.assertEqual(note.title, 'Your Book Has Been Selected for Promotion!')
        self.assertIn('Promotion Section: Trending', note.body)
        self.assertIn('Start Date: ' + (today + timedelta(days=2)).strftime('%d %B %Y'), note.body)
        email = next(m for m in mail.outbox if m.to == [author.email])
        self.assertEqual(email.subject, 'Congratulations! Your Book Has Been Approved for Promotion on Bonovela')
        self.assertIn('Hello Dear Author,', email.body)
        promo = Promotion.objects.get(request=second)
        self.assertEqual(promo.state, 'scheduled')
        services.promotion_tick()
        self.assertFalse(InboxMessage.objects.filter(user=author, kind='promotion_live').exists())
        # The start date arrives, then the end.
        Promotion.objects.filter(pk=promo.pk).update(starts_at=timezone.now() - timedelta(hours=1))
        services.promotion_tick()
        services.promotion_tick()
        self.assertEqual(InboxMessage.objects.filter(user=author, kind='promotion_live').count(), 1)
        Promotion.objects.filter(pk=promo.pk).update(ends_at=timezone.now() - timedelta(minutes=1))
        call_command('publish_scheduled', stdout=__import__('io').StringIO())
        self.assertEqual(InboxMessage.objects.filter(user=author, kind='promotion_ended').count(), 1)


class BulkEmailTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=3, episodes=1, verbosity=0)

    def test_se_only_their_signed_authors_preview_send_once_and_log(self):
        from apps.editorial import bulk_email
        from apps.editorial.models import BulkEmail
        se = User.objects.get(email='se@bonovela.app')
        ce = User.objects.get(email='ce@bonovela.app')
        mine = list(bulk_email.eligible_authors(se))
        everyone = list(bulk_email.eligible_authors(ce))
        self.assertTrue(mine)
        self.assertGreater(len(everyone), len(mine))
        outsider = next(a for a in everyone if a not in mine)
        self.client.force_login(se)
        page = self.client.get('/editorial/bulk-email/?template=update')
        self.assertContains(page, 'Important Update \u2013 Please Continue Updating Your Bonovela Book')
        self.assertNotContains(page, outsider.email)  # SEs only see their own signed authors
        ids = [a.pk for a in mine] + [outsider.pk]  # a forged id is silently dropped
        form = {'subject': 'Hello authors', 'body': 'Please keep writing.', 'authors': ids}
        preview = self.client.post('/editorial/bulk-email/', {**form, 'action': 'preview'})
        self.assertContains(preview, f'Send to {len(mine)} author')
        token = preview.context['token']
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.post('/editorial/bulk-email/', {**form, 'action': 'send', 'token': token}, follow=True)
        bulk = BulkEmail.objects.get()
        self.assertEqual((bulk.recipient_count, bulk.status), (len(mine), BulkEmail.STATUS_SENT))
        self.assertEqual(len(mail.outbox), len(mine))
        self.assertTrue(all(len(m.to) == 1 and not m.cc and not m.bcc for m in mail.outbox))  # private copies
        self.assertNotIn(outsider.email, [m.to[0] for m in mail.outbox])
        self.assertContains(r, 'Sent')
        # A double submit with the same confirmation doesn't send again; neither does a quick repeat.
        self.client.post('/editorial/bulk-email/', {**form, 'action': 'send', 'token': token})
        again = self.client.post('/editorial/bulk-email/', {**form, 'action': 'preview'}).context['token']
        r = self.client.post('/editorial/bulk-email/', {**form, 'action': 'send', 'token': again}, follow=True)
        self.assertContains(r, 'less than an hour ago')
        self.assertEqual(BulkEmail.objects.count(), 1)
        # The CE sees every campaign in the history and can filter recipients by SE.
        self.client.force_login(ce)
        self.assertContains(self.client.get('/editorial/bulk-email/'), 'Hello authors')
        self.assertContains(self.client.get(f'/editorial/bulk-email/?se={se.pk}'), 'Authors of')
        self.assertEqual(self.client.get(f'/editorial/bulk-email/{bulk.pk}/').status_code, 200)


    def test_chief_editor_announcement_reaches_all_signed_authors_by_email_and_inbox(self):
        from apps.editorial import bulk_email
        from apps.editorial.models import BulkEmail
        from apps.engagement.models import InboxMessage
        se = User.objects.get(email='se@bonovela.app')
        ce = User.objects.get(email='ce@bonovela.app')
        everyone = list(bulk_email.eligible_authors(ce))
        # Only the Chief Editor gets the button.
        self.client.force_login(se)
        self.assertNotContains(self.client.get('/editorial/bulk-email/'), '?announce=1')
        self.client.force_login(ce)
        self.assertContains(self.client.get('/editorial/bulk-email/'), '?announce=1')
        page = self.client.get('/editorial/bulk-email/?announce=1')
        self.assertEqual(sorted(page.context['data']['authors']), sorted(str(a.pk) for a in everyone))  # all ticked
        form = {'subject': 'New contest', 'body': 'Our December contest is open.', 'announce': '1',
                'authors': [a.pk for a in everyone]}
        preview = self.client.post('/editorial/bulk-email/', {**form, 'action': 'preview'})
        self.assertContains(preview, f'Announce to {len(everyone)} author')
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post('/editorial/bulk-email/', {**form, 'action': 'send', 'token': preview.context['token']})
        bulk = BulkEmail.objects.get()
        self.assertTrue(bulk.is_announcement)
        self.assertEqual((bulk.status, len(mail.outbox)), (BulkEmail.STATUS_SENT, len(everyone)))
        notes = InboxMessage.objects.filter(kind='announcement', title='New contest')
        self.assertEqual(sorted(notes.values_list('user_id', flat=True)), sorted(a.pk for a in everyone))
        # An SE can't send one by forging the flag.
        self.client.force_login(se)
        self.client.post('/editorial/bulk-email/', {**form, 'subject': 'Forged', 'action': 'send', 'token': 'x1'})
        self.assertFalse(BulkEmail.objects.filter(subject='Forged', is_announcement=True).exists())



class ReassignAuthorsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=3, episodes=1, verbosity=0)

    def test_chief_editor_moves_some_then_all_of_an_editors_books(self):
        from apps.catalog.models import Story
        from apps.editorial.models import BookTransfer, TeamMessage
        from apps.engagement.models import InboxMessage
        se = User.objects.get(email='se@bonovela.app')
        ce = User.objects.get(email='ce@bonovela.app')
        other = User.objects.create_user(email='new.se@x.com', password='x_pass_123', role=User.ROLE_SE,
                                          pen_name='Second SE')
        books = list(Story.objects.filter(editor=se).order_by('pk'))
        self.assertGreater(len(books), 2)
        # SEs can't reach this page at all.
        self.client.force_login(se)
        self.assertNotEqual(self.client.get(f'/editorial/team/{se.pk}/').status_code, 200)
        self.client.force_login(ce)
        self.assertContains(self.client.get(f'/editorial/team/{se.pk}/'), 'Reassign authors')
        # Picked books only.
        picked = books[:2]
        self.client.post(f'/editorial/team/{se.pk}/', {'action': 'reassign', 'to_editor': other.pk, 'scope': 'picked',
                                                       'books': [b.pk for b in picked], 'note': 'Leave cover'})
        self.assertEqual(Story.objects.filter(editor=other).count(), 2)
        self.assertEqual(BookTransfer.objects.filter(from_editor=se, to_editor=other).count(), 2)
        self.assertTrue(TeamMessage.objects.filter(recipient=other, title='2 books reassigned to you').exists())
        self.assertTrue(TeamMessage.objects.filter(recipient=se, title__startswith='2 books moved').exists())
        self.assertTrue(InboxMessage.objects.filter(user=picked[0].author, kind='editor_changed').exists())
        # Then everything that's left.
        self.client.post(f'/editorial/team/{se.pk}/', {'action': 'reassign', 'to_editor': other.pk, 'scope': 'all'})
        self.assertFalse(Story.objects.filter(editor=se).exists())
        self.assertEqual(Story.objects.filter(editor=other).count(), len(books))
        # Nothing to move, or moving to the same editor, is refused.
        r = self.client.post(f'/editorial/team/{se.pk}/', {'action': 'reassign', 'to_editor': other.pk,
                                                           'scope': 'all'}, follow=True)
        self.assertContains(r, 'Choose at least one book')
        r = self.client.post(f'/editorial/team/{other.pk}/', {'action': 'reassign', 'to_editor': other.pk,
                                                              'scope': 'all'}, follow=True)
        self.assertEqual(Story.objects.filter(editor=other).count(), len(books))


class CoverChangeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=3, episodes=1, verbosity=0)

    def _image(self, w, h, fmt='PNG'):
        import io
        from PIL import Image
        from django.core.files.uploadedfile import SimpleUploadedFile
        buf = io.BytesIO()
        Image.new('RGB', (w, h), (120, 40, 160)).save(buf, fmt)
        return SimpleUploadedFile('cover.png', buf.getvalue(), 'image/png')

    def test_editor_changes_cover_author_notified_and_restorable(self):
        import tempfile
        from django.test import override_settings
        from apps.editorial.models import CoverChange
        se = User.objects.get(email='se@bonovela.app')
        se2 = User.objects.get(email='se2@bonovela.app')
        story = Story.objects.filter(editor=se).first()
        words, chapters = story.total_words, story.chapters.count()
        old_index = story.cover_index
        url = f'/editorial/books/{story.pk}/action/'
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            self.client.force_login(se)
            self.assertContains(self.client.get(f'/editorial/books/{story.pk}/'), 'Change Book Cover')
            r = self.client.post(url, {'action': 'change_cover', 'cover': self._image(600, 400), 'confirm': '1'},
                                 follow=True)
            self.assertContains(r, 'portrait')  # landscape refused
            r = self.client.post(url, {'action': 'change_cover', 'cover': self._image(600, 800)}, follow=True)
            self.assertContains(r, 'confirm')  # must preview + confirm
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(url, {'action': 'change_cover', 'cover': self._image(600, 800), 'confirm': '1',
                                       'text': 'Clearer title.'})
            story.refresh_from_db()
            self.assertTrue(story.cover.name.startswith('covers/'))
            self.assertEqual((story.total_words, story.chapters.count()), (words, chapters))
            note = InboxMessage.objects.get(user=story.author, kind='cover_changed')
            self.assertEqual(note.title, 'Your Book Cover Has Been Updated')
            self.assertIn('Clearer title.', note.body)
            self.assertEqual(note.email_status, InboxMessage.EMAIL_SENT)
            change = CoverChange.objects.get(story=story)
            self.assertEqual((change.editor, change.old_cover_index), (se, old_index))
            # Restore the previous cover.
            self.client.post(url, {'action': 'restore_cover', 'change': change.pk})
            story.refresh_from_db()
            self.assertEqual((story.cover.name or '', story.cover_index), (change.old_cover, old_index))
            # Another SE's book is off limits.
            from django.core.exceptions import PermissionDenied
            from apps.editorial import covers
            with self.assertRaises(PermissionDenied):
                covers.change_cover(se2, story, self._image(600, 800), confirmed=True)
