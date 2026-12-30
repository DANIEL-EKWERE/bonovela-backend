from datetime import timedelta
from io import StringIO
from unittest import skip

from django.conf import settings
from django.core.management import call_command
from django.utils import timezone
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.catalog.models import Chapter, Genre, Story, Tag
from apps.editorial.models import ContractApplication
from apps.engagement.models import Report
from apps.users.models import User

# Tests seed only a few chapters per novel.
FEW_CHAPTERS = override_settings(BONOVELA={**settings.BONOVELA, 'MIN_LIVE_CHAPTERS': 1})

PASSWORD = 'bonovela1'


@FEW_CHAPTERS
class DashboardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=4, verbosity=0)

    def login(self, email):
        self.assertTrue(self.client.login(username=email, password=PASSWORD))
        return User.objects.get(email=email)

    def assertPages(self, urls):
        for url in urls:
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, f'{url} \u2192 {r.status_code}')

    # -- Routing --------------------------------------------------------------
    def test_login_page_and_role_redirects(self):
        self.assertEqual(self.client.get('/login/').status_code, 200)
        self.assertRedirects(self.client.get('/author/'), '/login/?next=/author/')
        self.login('author@bonovela.app')
        self.assertEqual(self.client.get('/').status_code, 200)  # authors browse the home page too
        self.client.logout()
        self.login('admin@bonovela.app')
        self.assertRedirects(self.client.get('/'), '/admin-panel/')

    def test_static_asset_urls_are_root_relative(self):
        self.assertEqual(settings.STATIC_URL, '/static/')
        page = self.client.get('/login/')
        self.assertContains(page, '/static/css/bonovela.css')
        self.assertContains(page, '/static/img/app_icon.png')

    def test_reader_sees_intro_and_can_become_author(self):
        reader = self.login('reader@bonovela.app')
        page = self.client.get('/author/')
        self.assertContains(page, 'Bonovela Author Policy')
        self.assertContains(page, 'STRICT ORIGINALITY')
        self.client.post('/author/become/')  # didn't tick "I agree"
        reader.refresh_from_db()
        self.assertEqual(reader.role, User.ROLE_READER)
        self.client.post('/author/become/', {'agree': 'on'})
        reader.refresh_from_db()
        self.assertEqual(reader.role, User.ROLE_AUTHOR)
        self.assertIsNotNone(reader.author_policy_agreed_at)
        self.assertContains(self.client.get('/author/policy/'), 'APPEALS')

    def test_non_admin_cannot_open_admin(self):
        self.login('author@bonovela.app')
        self.assertEqual(self.client.get('/admin-panel/').status_code, 403)

    def test_suspended_user_cannot_log_in(self):
        u = User.objects.get(email='reader@bonovela.app')
        u.is_suspended = True
        u.save()
        r = self.client.post('/login/', {'username': u.email, 'password': PASSWORD})
        self.assertRedirects(r, '/login/')
        self.assertNotIn('_auth_user_id', self.client.session)

    # -- Author Center --------------------------------------------------------
    def test_author_pages_render(self):
        author = self.login('author@bonovela.app')
        story = Story.objects.filter(author=author).first() or Story.objects.first()
        if story.author != author:
            story.author = author
            story.save()
        ch = story.chapters.first()
        self.assertPages([
            '/author/', '/author/stories/new/', f'/author/stories/{story.pk}/info/?step=1',
            f'/author/stories/{story.pk}/info/?step=2', f'/author/stories/{story.pk}/info/?step=3',
            f'/author/stories/{story.pk}/chapters/', f'/author/stories/{story.pk}/chapters/?tab=published',
            f'/author/stories/{story.pk}/chapters/?tab=trash', f'/author/stories/{story.pk}/chapters/new/',
            f'/author/stories/{story.pk}/chapters/{ch.pk}/', f'/author/stories/{story.pk}/stats/',
            f'/author/stories/{story.pk}/signing/', '/author/discover/', '/author/calendar/',
            '/author/comments/', '/author/income/',
        ])

    def test_author_creates_story_publishes_and_applies(self):
        self.login('author@bonovela.app')
        r = self.client.post('/author/stories/new/?step=1', {
            'title': 'Pink Moon', 'cover_index': 3, 'language': 'English', 'audience': 'female',
            'content_rating': '16+', 'action': 'next'})
        story = Story.objects.get(title='Pink Moon')
        self.assertRedirects(r, f'/author/stories/{story.pk}/info/?step=2')

        tag = Tag.objects.first()
        details = {'novel_type': 'original', 'is_short': '0', 'genre': Genre.objects.filter(is_active=True).first().pk,
                   'tags': [tag.pk], 'action': 'next'}
        r = self.client.post(f'/author/stories/{story.pk}/info/?step=2', {**details, 'synopsis': 'word ' * 49})
        self.assertContains(r, 'Synopsis must be 50\u2013300 words')  # too short
        retired = Genre.objects.get(name='Urban')
        r = self.client.post(f'/author/stories/{story.pk}/info/?step=2', {**details, 'genre': retired.pk,
                                                                         'synopsis': 'word ' * 60})
        self.assertEqual(r.status_code, 200)  # retired genres can't be picked
        r = self.client.post(f'/author/stories/{story.pk}/info/?step=2', {**details, 'synopsis': 'word ' * 60})
        self.assertRedirects(r, f'/author/stories/{story.pk}/info/?step=3')
        story.refresh_from_db()
        self.assertTrue(story.is_info_complete)
        self.assertNotContains(self.client.get(f'/author/stories/{story.pk}/info/?step=2'), 'Participate')

        # Chapters must be 600-2,000 words to go out; short ones stay as drafts.
        self.client.post(f'/author/stories/{story.pk}/chapters/new/', {
            'title': 'Too short', 'content': 'She ran. ' * 299, 'action': 'release'})
        self.assertEqual(story.chapters.get(title='Too short').status, Chapter.STATUS_DRAFT)
        r = self.client.post(f'/author/stories/{story.pk}/chapters/new/', {
            'title': 'Too long', 'content': 'word ' * 2001, 'action': 'save'})
        self.assertFalse(story.chapters.filter(title='Too long').exists())
        self.assertContains(r, 'Chapters must be 600\u20132,000 words')

        # The contract application only opens at 5,000 published words.
        self.client.post(f'/author/stories/{story.pk}/chapters/new/', {
            'title': 'Chapter 1', 'content': 'She ran. ' * 1000, 'action': 'release'})
        self.assertNotContains(self.client.get(f'/author/stories/{story.pk}/signing/'), 'Apply for Contract</a>')
        self.assertRedirects(self.client.get(f'/author/stories/{story.pk}/contract/'),
                             f'/author/stories/{story.pk}/signing/')
        for i in range(2):
            self.client.post(f'/author/stories/{story.pk}/chapters/new/', {
                'title': f'Chapter {i + 2}', 'content': 'She ran. ' * 1000, 'action': 'release'})
        self.assertEqual(story.chapters.filter(status=Chapter.STATUS_PUBLISHED).count(), 3)
        self.assertFalse(Story.objects.visible_in_app().filter(pk=story.pk).exists())

        # Draft -> trash -> restore
        self.client.post(f'/author/stories/{story.pk}/chapters/new/', {'title': 'Draft', 'content': 'Soon.', 'action': 'save'})
        draft = story.chapters.get(title='Draft')
        self.client.post(f'/author/stories/{story.pk}/chapters/{draft.pk}/trash/')
        draft.refresh_from_db()
        self.assertEqual(draft.status, Chapter.STATUS_TRASH)
        self.client.post(f'/author/stories/{story.pk}/chapters/{draft.pk}/restore/')
        draft.refresh_from_db()
        self.assertEqual(draft.status, Chapter.STATUS_DRAFT)

        self.assertContains(self.client.get(f'/author/stories/{story.pk}/signing/'), 'Apply for Contract</a>')
        from apps.editorial.testdata import application_data
        novels_se = User.objects.get(email='se@bonovela.app')
        shorts_se = User.objects.get(email='se5@bonovela.app')  # Short Stories desk
        page = self.client.get(f'/author/stories/{story.pk}/contract/')
        self.assertContains(page, novels_se.display_name)
        self.assertNotContains(page, shorts_se.display_name)
        # Under 18 without guardian details, and an editor from the wrong desk: sent back.
        r = self.client.post(f'/author/stories/{story.pk}/contract/',
                             application_data(shorts_se, is_minor='on'))
        self.assertContains(r, 'Required for authors under 18.')
        self.assertContains(r, 'Choose one of the listed editors.')
        self.assertFalse(story.applications.exists())
        r = self.client.post(f'/author/stories/{story.pk}/contract/', application_data(novels_se))
        self.assertRedirects(r, f'/author/stories/{story.pk}/signing/')
        app = story.applications.get()
        self.assertEqual((app.status, app.get_status_display()), (ContractApplication.STATUS_PENDING, 'Pending review'))
        self.assertEqual((app.legal_name, app.phone, app.contract_type), ('Ada Ngozi Okafor', '+2348012345678',
                                                                          'non_exclusive'))
        story.refresh_from_db()
        self.assertEqual(story.editor, novels_se)  # unassigned book goes to the chosen editor
        # ID photos are private: not under MEDIA_ROOT, only editors can open them.
        from django.conf import settings
        self.assertFalse(app.id_front.path.startswith(str(settings.MEDIA_ROOT)))
        url = f'/editorial/applications/{app.pk}/id/front/'
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(novels_se)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertContains(self.client.get(f'/editorial/submissions/{app.pk}/'), 'Ada Ngozi Okafor')

    def test_author_cannot_touch_others_story(self):
        self.login('author@bonovela.app')
        other = Story.objects.exclude(author__email='author@bonovela.app').first()
        self.assertEqual(self.client.get(f'/author/stories/{other.pk}/chapters/').status_code, 404)

    # -- Admin ----------------------------------------------------------------
    def test_admin_pages_render(self):
        self.login('admin@bonovela.app')
        Report.objects.create(reporter=User.objects.get(email='reader@bonovela.app'),
                              story=Story.objects.first(), reason='Spam')
        self.assertPages(['/admin-panel/', '/admin-panel/users/', '/admin-panel/users/?role=author&q=a',
                          '/admin-panel/books/', '/admin-panel/books/?f=live', '/admin-panel/books/?f=removed',
                          '/admin-panel/revenue/', '/admin-panel/revenue/?kind=unlock', '/admin-panel/reports/',
                          '/admin-panel/reports/?tab=resolved', '/admin-panel/store/'])

    def test_admin_actions(self):
        admin = self.login('admin@bonovela.app')
        reader = User.objects.get(email='reader@bonovela.app')
        self.client.post(f'/admin-panel/users/{reader.pk}/', {'action': 'suspend'})
        reader.refresh_from_db()
        self.assertTrue(reader.is_suspended)
        self.client.post(f'/admin-panel/users/{reader.pk}/', {'action': 'role', 'role': 'author'})
        reader.refresh_from_db()
        self.assertEqual(reader.role, User.ROLE_AUTHOR)

        # Can't demote yourself.
        self.client.post(f'/admin-panel/users/{admin.pk}/', {'action': 'role', 'role': 'reader'})
        admin.refresh_from_db()
        self.assertEqual(admin.role, User.ROLE_ADMIN)

        story = Story.objects.visible_in_app().first()
        self.client.post(f'/admin-panel/books/{story.pk}/', {'action': 'remove'})
        self.assertFalse(Story.objects.visible_in_app().filter(pk=story.pk).exists())

        report = Report.objects.create(reporter=reader, story=story, reason='Copied')
        self.client.post(f'/admin-panel/reports/{report.pk}/', {'action': 'resolve'})
        report.refresh_from_db()
        self.assertTrue(report.is_resolved)


    def test_payout_info_needs_bank_details_and_confirmation(self):
        from apps.wallet.models import PayoutMethod
        author = self.login('author@bonovela.app')
        r = self.client.get('/author/income/')
        self.assertContains(r, 'IMPORTANT NOTICE')
        self.assertNotContains(r, 'Signing Bonus')
        # The cards, in the order the client set; no Others or Short Story Subscription.
        labels = ['Profit Share', 'Completion Bonus', 'One-time Payment', 'Reward Share', 'Carry over',
                  'Available to withdraw', 'Withdrawal history']
        html = r.content.decode()
        self.assertEqual([html.index(f'<span>{x}</span>') for x in labels],
                         sorted(html.index(f'<span>{x}</span>') for x in labels))
        self.assertNotIn('<span>Others</span>', html)
        self.assertNotIn('<span>Short Story Subscription</span>', html)
        bank = {'method': 'bank', 'country': 'Nigeria', 'currency': 'USD', 'bank_name': 'FCMB',
                'swift_code': 'FCMBNGLA', 'account_detail': '1047547276', 'account_name': 'Joy Mercy Osemeke',
                'address': '12 Agbara Road', 'city': 'Lagos', 'state': 'Lagos', 'postal_code': '100001'}
        self.client.post('/author/income/', bank)  # not confirmed in the dialog
        self.client.post('/author/income/', {**bank, 'city': '', 'confirmed': 'True'})  # missing bank field
        self.assertFalse(PayoutMethod.objects.filter(author=author).exists())
        self.client.post('/author/income/', {**bank, 'confirmed': 'True'})
        self.assertEqual(PayoutMethod.objects.get(author=author).swift_code, 'FCMBNGLA')

    def test_novels_need_twenty_chapters_to_go_live(self):
        story = Story.objects.visible_in_app().filter(is_short=False).first()  # seeded with 4 chapters
        short = Story.objects.visible_in_app().filter(is_short=True).first()
        with override_settings(BONOVELA={**settings.BONOVELA, 'MIN_LIVE_CHAPTERS': 20}):
            self.assertFalse(Story.objects.visible_in_app().filter(pk=story.pk).exists())
            self.assertTrue(Story.objects.visible_in_app().filter(pk=short.pk).exists())

    def test_publish_scheduled_publishes_due_chapters_only(self):
        from io import StringIO
        story = Story.objects.visible_in_app().filter(is_short=False).first()
        due = Chapter.objects.create(story=story, number=900, content='word ' * 700,
                                     status=Chapter.STATUS_SCHEDULED, scheduled_for=timezone.now() - timedelta(minutes=1))
        later = Chapter.objects.create(story=story, number=901, content='word ' * 700,
                                       status=Chapter.STATUS_SCHEDULED, scheduled_for=timezone.now() + timedelta(hours=1))
        short = Chapter.objects.create(story=story, number=902, content='word ' * 100,
                                       status=Chapter.STATUS_SCHEDULED, scheduled_for=timezone.now() - timedelta(minutes=1))
        call_command('publish_scheduled', stdout=StringIO())
        for c in (due, later, short):
            c.refresh_from_db()
        self.assertEqual((due.status, later.status, short.status),
                         (Chapter.STATUS_PUBLISHED, Chapter.STATUS_SCHEDULED, Chapter.STATUS_DRAFT))
        self.assertTrue(story.author.inbox.filter(title__contains="902 wasn't published").exists())

@FEW_CHAPTERS
class EditorialDashboardTests(TestCase):
    """Senior Editor and Chief Editor workspaces (there is no AE level)."""

    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=12, episodes=4, verbosity=0)

    def setUp(self):
        self.se = User.objects.get(email='se@bonovela.app')
        self.se2 = User.objects.get(email='se2@bonovela.app')
        self.story = Story.objects.filter(editor=self.se, is_signed=True).first()
        self.story.is_signed = False
        self.story.save()
        self.app = ContractApplication.objects.create(story=self.story, message='Please sign me')

    def as_role(self, role):
        self.client.logout()
        self.assertTrue(self.client.login(username=f'{role}@bonovela.app', password=PASSWORD))
        return User.objects.get(email=f'{role}@bonovela.app')

    def get_ok(self, role, urls):
        for url in urls:
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, f'{role} {url} \u2192 {r.status_code}')

    def test_no_assistant_editor_role(self):
        self.assertNotIn('ae', dict(User.ROLE_CHOICES))
        self.assertEqual(User.EDITOR_ROLES, (User.ROLE_SE, User.ROLE_CE))
        self.assertNotIn('ae_approved', dict(ContractApplication.STATUS_CHOICES))

    def test_pages_render(self):
        from apps.editorial.models import CompletionApplication
        ch = self.story.chapters.first()
        comp = CompletionApplication.objects.first()
        common = ['/editorial/', '/editorial/authors/', '/editorial/authors/?f=at_risk', '/editorial/books/',
                  '/editorial/books/?f=at_risk', '/editorial/books/?f=completed', '/editorial/books/?f=unassigned',
                  '/editorial/submissions/', '/editorial/submissions/?tab=open', '/editorial/submissions/?tab=flagged',
                  f'/editorial/submissions/{self.app.pk}/', f'/editorial/submissions/{self.app.pk}/?chapter={ch.number}',
                  f'/editorial/books/{self.story.pk}/', f'/editorial/books/{self.story.pk}/?chapter={ch.number}',
                  f'/editorial/authors/{self.story.author_id}/', '/editorial/completion/', '/editorial/completion/?tab=done',
                  '/editorial/plagiarism/', f'/editorial/plagiarism/?book={self.story.pk}', '/editorial/duplicates/',
                  f'/editorial/duplicates/?book={self.story.pk}', '/editorial/duplicates/?scan=1',
                  '/editorial/recruitment/', '/editorial/recruitment/?stage=contracted', '/editorial/commission/',
                  '/editorial/escalations/', '/editorial/escalations/?tab=recs', '/editorial/messages/',
                  '/editorial/reports/', '/editorial/reports/?period=month', '/editorial/promotions/']
        chief = ['/editorial/team/', f'/editorial/team/{self.se.pk}/', '/editorial/performance/']
        for role in ('se', 'ce', 'admin'):
            self.as_role(role)
            self.get_ok(role, common + ([] if role == 'se' else chief))
        if comp:
            self.as_role('ce')
            self.get_ok('ce', [f'/editorial/completion/{comp.pk}/'])

    def test_application_chapter_request_returns_reader_panel_only(self):
        self.as_role('se')
        chapters = list(self.story.chapters.filter(status=Chapter.STATUS_PUBLISHED).order_by('number'))
        self.assertGreaterEqual(len(chapters), 3)
        url = f'/editorial/submissions/{self.app.pk}/?chapter={chapters[1].number}'

        response = self.client.get(url, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="chapterReader"')
        self.assertContains(response, chapters[1].display_title)
        self.assertContains(response, f'href="?chapter={chapters[0].number}"')
        self.assertContains(response, f'href="?chapter={chapters[2].number}"')
        self.assertNotContains(response, 'id="appGrid"')
        self.assertNotContains(response, '<!doctype html>')

    def test_se_scope_and_chief_only_pages(self):
        other_book = Story.objects.filter(editor=self.se2).first()
        self.as_role('se')
        for url in ('/editorial/team/', '/editorial/performance/', f'/editorial/team/{self.se2.pk}/'):
            self.assertEqual(self.client.get(url).status_code, 403, url)
        self.assertEqual(self.client.get(f'/editorial/books/{other_book.pk}/').status_code, 403)
        self.as_role('ce')
        self.assertEqual(self.client.get(f'/editorial/books/{other_book.pk}/').status_code, 200)

    def test_navigation(self):
        self.as_role('se')
        nav = [i['label'] for i in self.client.get('/editorial/').context['nav']]
        self.assertEqual(nav[:4], ['Overview', 'Authors & Accounts', 'Book Management', 'Submission History'])
        self.assertIn('Completion Requests', nav)
        self.assertNotIn('Senior Editors', nav)
        self.assertNotIn('Team Performance', nav)
        self.as_role('ce')
        nav = [i['label'] for i in self.client.get('/editorial/').context['nav']]
        self.assertIn('Senior Editors', nav)
        self.assertIn('Team Performance', nav)

    def test_signing_flow_se_then_ce(self):
        url = f'/editorial/submissions/{self.app.pk}/'
        # Another SE can't decide on a book that isn't theirs.
        self.as_role('se2')
        self.assertEqual(self.client.post(url, {'action': 'se_approve'}).status_code, 403)
        self.as_role('se')
        self.client.post(url, {'action': 'ce_contract'})  # only the CE sends contracts
        self.app.refresh_from_db()
        self.assertEqual(self.app.status, ContractApplication.STATUS_PENDING)
        # Step 1: the editor's [Info] email, in their name, replies to their email.
        from django.core import mail
        self.client.post(url, {'action': 'info'})
        self.app.refresh_from_db()
        self.assertEqual(self.app.info_sent_by, self.se)
        info = mail.outbox[-1]
        self.assertIn('via Bonovela <noreply@bonovela.com>', info.from_email)
        self.assertEqual(info.reply_to, [self.se.email])
        self.assertIn(f"I'm {self.se.get_full_name() or self.se.display_name}, your editor on Bonovela.", info.body)
        self.assertIn('over 60k in a month', info.body)
        from apps.engagement.models import InboxMessage
        self.assertTrue(InboxMessage.objects.filter(user=self.story.author,
                                                    title__startswith='About your Bonovela application').exists())
        self.client.post(url, {'action': 'se_approve', 'feedback': 'Strong hook'})
        self.app.refresh_from_db()
        self.assertEqual((self.app.status, self.app.se), (ContractApplication.STATUS_SE_APPROVED, self.se))
        self.as_role('ce')
        self.client.post(url, {'action': 'ce_contract', 'contract_type': 'exclusive', 'signing_bonus': '25.50'})
        self.app.refresh_from_db()
        self.assertEqual(self.app.signing_bonus_cents, 0)  # no signing bonus any more
        self.client.logout()
        self.client.force_login(self.story.author)
        url = f'/author/stories/{self.story.pk}/signing/'
        self.assertContains(self.client.get(url), 'sig-slot sig-author')
        self.client.post(url, {'action': 'sign', 'agree': 'on', 'signature_name': 'Somebody Else'})
        self.app.refresh_from_db()
        self.assertEqual(self.app.status, ContractApplication.STATUS_CONTRACT_SENT)  # must be the real name
        name = self.app.signer_name
        self.client.post(url, {'action': 'sign', 'agree': 'on', 'signature_name': f'  {name.upper()} ',
                               'signature_image': 'data:image/png;base64,iVBORw0KGgo='})
        self.app.refresh_from_db()
        self.assertEqual((self.app.status, self.app.author_signature_name), (ContractApplication.STATUS_AUTHOR_SIGNED,
                                                                             name.upper()))
        self.story.refresh_from_db()
        self.assertFalse(self.story.is_signed)  # waits for Bonovela's signature
        self.assertFalse(self.story.can_delete)
        ce = self.as_role('ce')
        self.assertContains(self.client.get('/editorial/contracts/?tab=countersign'), self.story.display_title)
        self.client.post('/editorial/contracts/', {'action': 'countersign', 'application': self.app.pk})
        self.app.refresh_from_db()
        self.story.refresh_from_db()
        self.assertTrue(self.story.is_signed)
        self.assertEqual(self.app.platform_signed_by, ce)
        from apps.editorial.models import ContractTemplate
        text = ContractTemplate.current().render(self.story, 'Exclusive', self.app)
        self.assertIn(f'[Signed electronically: {name.upper()}]', text)
        self.assertIn(f'[Signed electronically: {self.app.platform_signature_name}]', text)

    def test_contract_pdf_carries_legal_name(self):
        import io
        import tempfile

        from django.core.files.uploadedfile import SimpleUploadedFile
        from pypdf import PdfReader
        from reportlab.pdfgen import canvas

        from apps.editorial.models import ContractTemplate
        buf = io.BytesIO()
        c = canvas.Canvas(buf)
        c.drawString(72, 720, 'OUR PUBLISHING CONTRACT')
        c.showPage()
        c.save()
        self.story.author.pen_name = 'Moon Quill'
        self.story.author.save()
        self.app.first_name, self.app.surname = 'Ada', 'Okafor'
        self.app.status = ContractApplication.STATUS_CONTRACT_SENT
        self.app.save()
        with tempfile.TemporaryDirectory() as tmp, override_settings(PRIVATE_MEDIA_ROOT=tmp):
            self.as_role('ce')
            self.client.post('/editorial/contracts/?tab=template', {
                'action': 'template', 'body': ContractTemplate.current().body,
                'pdf': SimpleUploadedFile('contract.pdf', buf.getvalue(), 'application/pdf')})
            self.assertTrue(ContractTemplate.current().pdf)
            self.client.post('/editorial/contracts/?tab=template', {
                'action': 'template', 'body': ContractTemplate.current().body,
                'pdf': SimpleUploadedFile('contract.pdf', b'not a pdf', 'application/pdf')})
            self.assertEqual(ContractTemplate.current().version, 2)  # the bad upload was refused
            for url in (f'/editorial/contracts/{self.app.pk}/pdf/', '/editorial/contracts/0/pdf/'):
                self.assertEqual(self.client.get(url)['Content-Type'], 'application/pdf', url)
            self.client.force_login(self.story.author)
            r = self.client.get(f'/author/stories/{self.story.pk}/contract/pdf/')
            pdf = PdfReader(io.BytesIO(r.content))
            self.assertEqual(len(pdf.pages), 2)
            self.assertIn('OUR PUBLISHING CONTRACT', pdf.pages[0].extract_text())
            details = pdf.pages[1].extract_text()
            self.assertIn('Ada Okafor', details)
            self.assertIn('Moon Quill', details)  # the pen name, labelled as such
            self.assertContains(self.client.get(f'/author/stories/{self.story.pk}/signing/'), 'Open the full contract (PDF)')

    def test_assign_take_transfer_and_suspend_rules(self):
        from apps.editorial.models import Recommendation
        url = f'/editorial/books/{self.story.pk}/action/'
        self.as_role('se')
        # An SE can't hand a book to another SE directly...
        self.client.post(url, {'action': 'assign', 'editor': self.se2.pk})
        self.story.refresh_from_db()
        self.assertEqual(self.story.editor, self.se)
        # ...it becomes a recommendation the CE approves.
        self.client.post(url, {'action': 'recommend_transfer', 'editor': self.se2.pk, 'text': 'Genre fit'})
        rec = Recommendation.objects.get(kind='transfer_out', story=self.story)
        self.client.post(url, {'action': 'remove'})  # SEs can only recommend suspension
        self.story.refresh_from_db()
        self.assertFalse(self.story.is_removed)
        # An SE can take an unassigned book.
        free = Story.objects.filter(editor__isnull=True).exclude(status=Story.STATUS_DRAFT).first()
        self.client.post(f'/editorial/books/{free.pk}/action/', {'action': 'assign', 'editor': self.se.pk})
        free.refresh_from_db()
        self.assertEqual(free.editor, self.se)
        self.as_role('ce')
        self.client.post('/editorial/escalations/', {'action': 'approve', 'id': rec.pk, 'tab': 'recs'})
        self.story.refresh_from_db()
        self.assertEqual(self.story.editor, self.se2)
        self.client.post(url, {'action': 'remove'})
        self.story.refresh_from_db()
        self.assertTrue(self.story.is_removed)

    def test_chapter_review(self):
        ch = self.story.chapters.filter(status=Chapter.STATUS_PUBLISHED).last()
        Chapter.objects.filter(pk=ch.pk).update(review_status=Chapter.REVIEW_PENDING)
        url = f'/editorial/books/{self.story.pk}/action/'
        self.as_role('se')
        self.client.post(url, {'action': 'revise_chapter', 'chapter': ch.pk, 'text': 'Fix the typo'})
        ch.refresh_from_db()
        self.assertEqual((ch.status, ch.review_status), (Chapter.STATUS_REVISION, Chapter.REVIEW_FLAGGED))
        self.assertTrue(self.story.author.inbox.filter(title__contains=f'Chapter {ch.number}').exists())
        self.client.post(url, {'action': 'review_approve_all'})
        self.assertFalse(self.story.chapters.filter(status=Chapter.STATUS_PUBLISHED,
                                                    review_status=Chapter.REVIEW_PENDING).exists())

    def test_targets_and_messages(self):
        from apps.editorial.models import Target, TeamMessage
        self.as_role('ce')
        self.client.post('/editorial/performance/', {'editor': self.se.pk, 'recruitment': 7, 'contracts': 3})
        self.assertEqual(Target.objects.get(user=self.se, metric='recruitment', month__month=timezone.now().month).value, 7)
        self.client.post('/editorial/messages/', {'to': 'team', 'kind': 'announcement', 'title': 'Hi everyone', 'body': 'Go!'})
        self.as_role('se')
        self.assertContains(self.client.get('/editorial/messages/'), 'Hi everyone')
        self.assertEqual(self.client.post('/editorial/messages/', {'to': 'team', 'title': 'x', 'body': 'y'}).status_code, 403)
        ce = User.objects.get(email='ce@bonovela.app')
        self.client.post('/editorial/messages/', {'to': ce.pk, 'kind': 'message', 'title': 'Question', 'body': '?'})
        self.assertTrue(TeamMessage.objects.filter(sender=self.se, recipient=ce, title='Question').exists())

    def test_escalation_confidential(self):
        from apps.editorial.models import Escalation
        self.as_role('se')
        self.client.post('/editorial/escalations/', {'action': 'raise', 'category': 'misconduct',
                                                    'subject': 'Zq7 confidential case', 'body': 'x', 'confidential': 'on'})
        self.assertTrue(Escalation.objects.filter(subject='Zq7 confidential case', is_confidential=True).exists())
        self.as_role('se2')
        self.assertNotContains(self.client.get('/editorial/escalations/'), 'Zq7 confidential case')
        self.as_role('ce')
        self.assertContains(self.client.get('/editorial/escalations/'), 'Zq7 confidential case')

    def test_plagiarism_and_duplicates(self):
        from apps.editorial import similarity
        other = Story.objects.exclude(pk=self.story.pk).filter(editor=self.se, is_signed=True).first()
        original = ('The lighthouse keeper counted seventeen gulls on the broken pier before the storm swallowed '
                    'the harbour and the bells of Saint Ives rang out across the grey copper water at dawn. ') * 4
        self.story.chapters.create(number=900, title='Orig', content=original, status=Chapter.STATUS_PUBLISHED,
                                   published_at=timezone.now() - timedelta(days=3))
        other.chapters.create(number=900, title='Copy', content=original, status=Chapter.STATUS_PUBLISHED,
                              published_at=timezone.now())
        self.story.chapters.create(number=901, title='Again', content=original, status=Chapter.STATUS_PUBLISHED)
        report = similarity.plagiarism_report(other)
        row = next(r for r in report['rows'] if r['chapter'].number == 900)
        self.assertEqual(row['match'].story, self.story)
        self.assertFalse(row['ours_first'])
        dup = similarity.duplicate_report(self.story)
        self.assertEqual({dup['pairs'][0]['a'].number, dup['pairs'][0]['b'].number}, {900, 901})
        self.assertTrue(similarity.check_text(original)['rows'])
        clean = Story.objects.filter(is_signed=True).exclude(pk__in=[self.story.pk, other.pk]).first()
        self.assertFalse(similarity.plagiarism_report(clean)['rows'])
        self.as_role('se')
        self.assertContains(self.client.get(f'/editorial/plagiarism/?book={other.pk}'), self.story.title)

    def test_completion_review_flow(self):
        from unittest import mock
        from apps.editorial.models import CompletionApplication
        from apps.engagement.models import InboxMessage
        Story.objects.filter(pk=self.story.pk).update(status=Story.STATUS_ONGOING, is_signed=True, is_short=False)
        self.story.refresh_from_db()
        self.story.completion_applications.all().delete()  # seeded requests
        author = self.story.author
        url = f'/author/stories/{self.story.pk}/signing/'
        self.client.force_login(author)
        # A long story under 150,000 published words can't request completion yet.
        self.assertContains(self.client.get(url), 'Long stories can request completion from 150,000 published words')
        self.client.post(url, {'action': 'completion'})
        self.assertFalse(CompletionApplication.objects.filter(story=self.story).exists())
        with mock.patch('apps.editorial.completion.LONG_STORY_WORDS', self.story.total_words):
            self.assertContains(self.client.get(url), 'Request Completion')
            self.client.post(url, {'action': 'completion', 'message': 'Done!'})
        app = CompletionApplication.objects.get(story=self.story)
        self.assertTrue(InboxMessage.objects.filter(user=author, title='Long Story completion request submitted').exists())
        self.assertTrue(InboxMessage.objects.filter(user=self.se, kind='completion_requested').exists())
        self.as_role('se')
        listing = self.client.get('/editorial/completion/')
        for text in ('Long Story', 'published words', 'Approve Completion', 'Return for Revision'):
            self.assertContains(listing, text)
        self.client.post(f'/editorial/completion/{app.pk}/', {'action': 'analyse'})
        app.refresh_from_db()
        self.assertTrue(app.analysis['checks'])
        self.assertEqual(app.ai_review, '')  # no API key in tests
        # Returning needs feedback; chapters stay; the author may request again.
        chapters = self.story.chapters.count()
        self.client.post(f'/editorial/completion/{app.pk}/', {'action': 'changes', 'note': ''})
        app.refresh_from_db()
        self.assertEqual(app.status, CompletionApplication.STATUS_PENDING)
        self.client.post(f'/editorial/completion/{app.pk}/', {'action': 'changes', 'note': 'Tie up the subplot.'})
        app.refresh_from_db()
        self.assertEqual(app.status, CompletionApplication.STATUS_CHANGES)
        self.assertIn('Tie up the subplot.', InboxMessage.objects.get(user=author, kind='completion_returned').body)
        self.assertEqual(self.story.chapters.count(), chapters)
        with mock.patch('apps.editorial.completion.LONG_STORY_WORDS', self.story.total_words):
            self.client.force_login(author)
            self.assertContains(self.client.get(url), 'Completion Request Returned')
            self.client.post(url, {'action': 'completion'})
        again = CompletionApplication.objects.filter(story=self.story).first()
        self.assertNotEqual(again.pk, app.pk)
        # The SE approves: the book is Completed.
        self.as_role('se')
        self.client.post(f'/editorial/completion/{again.pk}/', {'action': 'approve'})
        again.refresh_from_db()
        self.story.refresh_from_db()
        self.assertEqual((again.status, self.story.status), (CompletionApplication.STATUS_APPROVED, Story.STATUS_COMPLETED))
        self.assertTrue(InboxMessage.objects.filter(user=author, kind='completion_approved').exists())
        self.client.force_login(author)
        self.assertContains(self.client.get(url), 'This book is already completed.')

    def test_short_story_completion_any_length_after_signing(self):
        from apps.editorial.models import CompletionApplication
        Story.objects.filter(pk=self.story.pk).update(status=Story.STATUS_ONGOING, is_signed=False, is_short=True)
        self.story.completion_applications.all().delete()  # seeded requests
        url = f'/author/stories/{self.story.pk}/signing/'
        self.client.force_login(self.story.author)
        self.client.post(url, {'action': 'completion'})
        self.assertFalse(self.story.completion_applications.exists())  # not signed yet
        Story.objects.filter(pk=self.story.pk).update(is_signed=True)
        self.client.post(url, {'action': 'completion'})
        self.assertEqual(self.story.completion_applications.get().status, CompletionApplication.STATUS_PENDING)

    def test_commission_booking(self):
        from apps.editorial import team
        from apps.wallet.models import AuthorEarning, Transaction
        reader = User.objects.get(email='reader@bonovela.app')
        last_month = (timezone.localdate().replace(day=1) - timedelta(days=1)).replace(day=15)
        tx = Transaction.objects.create(user=reader, kind=Transaction.KIND_UNLOCK, title='x', coins=-1000,
                                        story=self.story)
        Transaction.objects.filter(pk=tx.pk).update(created_at=timezone.make_aware(
            timezone.datetime.combine(last_month, timezone.datetime.min.time())))
        self.assertEqual(team.commission(self.se, last_month)['total'], 50)  # SE: 5% of 1000
        self.as_role('finance')
        self.client.post('/finance/payouts/commission/')
        self.client.post('/finance/payouts/commission/')  # idempotent
        self.assertEqual(AuthorEarning.objects.filter(author=self.se, type='editor_commission').count(), 1)


    def test_shelves_page_se_suggests_ce_approves_and_renames(self):
        from apps.editorial.models import Shelf, ShelfBook
        shelf = Shelf.objects.get(title='Love On Top')
        story = Story.objects.filter(editor=self.se, is_signed=True, is_short=False).first()
        self.as_role('se')
        self.assertEqual(self.client.get('/editorial/shelves/').status_code, 200)
        self.client.post('/editorial/shelves/?kind=novel', {'action': 'add', 'shelf': shelf.pk, 'story': story.pk})
        entry = ShelfBook.objects.get(shelf=shelf, story=story)
        self.assertEqual(entry.status, ShelfBook.STATUS_PENDING)
        self.client.post('/editorial/shelves/', {'action': 'rename', 'type': 'shelf', 'id': shelf.pk, 'name': 'Hacked'})
        self.as_role('ce')
        self.assertContains(self.client.get('/editorial/shelves/'), '1 waiting for approval')
        self.client.post('/editorial/shelves/', {'action': 'approve', 'entry': entry.pk})
        self.client.post('/editorial/shelves/', {'action': 'rename', 'type': 'shelf', 'id': shelf.pk,
                                                 'name': 'Love On Top', 'layout': 'cover_row'})
        entry.refresh_from_db()
        shelf.refresh_from_db()
        self.assertEqual(entry.status, ShelfBook.STATUS_APPROVED)
        self.assertEqual((shelf.title, shelf.layout), ('Love On Top', 'cover_row'))  # SE rename was refused
        self.assertEqual(self.client.get('/editorial/shelves/?kind=short').status_code, 200)

@FEW_CHAPTERS
class ResubmissionFlagTests(TestCase):
    """Books turned down by one editor and sent again are flagged."""

    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=4, episodes=2, verbosity=0)

    def as_role(self, role):
        self.client.logout()
        self.assertTrue(self.client.login(username=f'{role}@bonovela.app', password=PASSWORD))

    def test_seeded_resubmission_shows_flag_and_details(self):
        app = ContractApplication.objects.get(story__title='Bride of the Lantern Delta')
        self.assertEqual(app.prior_flag, ContractApplication.FLAG_REJECTED)
        self.as_role('se')
        self.assertContains(self.client.get('/editorial/submissions/?tab=flagged'), 'Bride of the Lantern Delta')
        self.assertContains(self.client.get('/editorial/'), 'Flagged submissions')
        r = self.client.get(f'/editorial/submissions/{app.pk}/')
        for text in ('Previously rejected', "'s team", 'SE: ', 'See more info', 'The Lantern Bride',
                     'Bisi (SE)', 'lift whole scenes', 'Shared IP address (102.89.34.17)', 'Opening chapters'):
            self.assertContains(r, text)
        self.assertContains(self.client.get(f'/editorial/books/{app.story_id}/'), 'See more info')
        self.assertContains(self.client.get(f'/editorial/authors/{app.story.author_id}/'), 'Also used by')

    def test_application_page_uses_saved_history_and_rechecks_on_request(self):
        from unittest import mock
        app = ContractApplication.objects.get(story__title='Bride of the Lantern Delta')
        self.as_role('ce')
        # Opening the page never runs the platform-wide comparison...
        with mock.patch('apps.editorial.history.find_prior', side_effect=AssertionError('ran on page view')):
            r = self.client.get(f'/editorial/submissions/{app.pk}/')
            self.assertContains(r, 'Previously rejected')
            self.assertContains(r, 'Re-check submission history')
            self.assertContains(self.client.get(f'/editorial/books/{app.story_id}/'), 'See more info')
        # ...the Re-check button does, and saves the result.
        ContractApplication.objects.filter(pk=app.pk).update(prior_flag='', prior_matches=[])
        r = self.client.post(f'/editorial/submissions/{app.pk}/', {'action': 'recheck'}, follow=True)
        self.assertContains(r, 'earlier rejection(s) match')
        app.refresh_from_db()
        self.assertEqual(app.prior_flag, ContractApplication.FLAG_REJECTED)

    def test_ip_recorded_on_signup_login_and_submit(self):
        from rest_framework.test import APIClient
        from apps.users.models import IPLog
        c = APIClient(REMOTE_ADDR='41.58.10.20')
        c.post('/api/auth/register/', {'email': 'ipt@x.com', 'password': 'pink_reads27', 'name': 'Ip'}, format='json')
        u = User.objects.get(email='ipt@x.com')
        self.assertEqual(IPLog.objects.get(user=u).first_event, 'signup')
        u.email_verified = True
        u.save(update_fields=['email_verified'])
        APIClient(REMOTE_ADDR='41.58.10.21').post('/api/auth/token/', {'email': 'ipt@x.com', 'password': 'pink_reads27'},
                                                  format='json')
        self.assertEqual(set(IPLog.objects.filter(user=u).values_list('ip', flat=True)), {'41.58.10.20', '41.58.10.21'})
        self.client.post('/login/', {'username': 'reader@bonovela.app', 'password': PASSWORD}, REMOTE_ADDR='41.58.10.22')
        self.assertTrue(IPLog.objects.filter(user__email='reader@bonovela.app', ip='41.58.10.22').exists())

    def test_rejection_then_new_account_same_ip_is_flagged(self):
        from apps.editorial import history
        from apps.users.models import IPLog
        se2 = User.objects.get(email='se2@bonovela.app')
        se = User.objects.get(email='se@bonovela.app')
        story = Story.objects.filter(editor=se2, is_signed=True).exclude(tags=None).first()
        Story.objects.filter(pk=story.pk).update(is_signed=False, synopsis=' '.join(['word'] * 40))
        story.refresh_from_db()
        # Author applies from the web (IP recorded), SE2 rejects.
        from django.test import RequestFactory
        request = RequestFactory().post('/', REMOTE_ADDR='197.210.5.9')
        app = history.submit(story, request)
        self.assertEqual(app.submitted_ip, '197.210.5.9')
        self.assertEqual(app.prior_flag, '')
        self.as_role('se2')
        self.client.post(f'/editorial/submissions/{app.pk}/', {'action': 'se_reject', 'feedback': 'Weak hook'})
        app.refresh_from_db()
        self.assertEqual((app.rejected_by, app.rejection_reason), (se2, 'Weak hook'))
        # Same author tries again with the same book: flagged.
        again = history.submit(story, message='Second try')
        self.assertEqual(again.prior_flag, ContractApplication.FLAG_REJECTED)
        self.assertEqual(again.prior_matches[0]['reasons'][0]['kind'], 'same_book')
        # A new account on the same IP resubmits the book (same title) to se's team: flagged as another team.
        other = User.objects.create_user(email='newpen@x.com', username='newpen', password=PASSWORD,
                                         role=User.ROLE_AUTHOR)
        IPLog.objects.create(user=other, ip='197.210.5.9', first_event='signup', last_event='signup')
        other_story = Story.objects.filter(editor=se).exclude(author=story.author).first()
        Story.objects.filter(pk=other_story.pk).update(author=other, title=story.title)
        other_story.refresh_from_db()
        fresh = history.submit(other_story)
        m = fresh.prior_matches[0]
        self.assertEqual(fresh.prior_flag, ContractApplication.FLAG_REJECTED)
        self.assertEqual(m['rejected_by'], se2.display_name)
        self.assertEqual(m['reason'], 'Weak hook')
        self.assertTrue(m['other_team'])
        self.assertIn('shared_ip', [r['kind'] for r in m['reasons']])

    def test_clean_submission_is_not_flagged(self):
        from apps.editorial import history
        story = Story.objects.filter(editor__email='se4@bonovela.app').first()
        self.assertEqual(history.submit(story).prior_flag, '')


@FEW_CHAPTERS
class NewDashboardTests(TestCase):
    """Drama Studio, Marketing and Finance."""

    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=2, episodes=8, demo_sales=True, verbosity=0)

    def as_role(self, role):
        self.client.logout()
        self.assertTrue(self.client.login(username=f'{role}@bonovela.app', password=PASSWORD))
        return User.objects.get(email=f'{role}@bonovela.app')

    def get_ok(self, *urls):
        for url in urls:
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, f'{url} \u2192 {r.status_code}')

    def test_role_redirects_and_access(self):
        for role, home in [('marketing', '/marketing/'), ('finance', '/finance/')]:
            self.as_role(role)
            self.assertRedirects(self.client.get('/'), home)
        self.as_role('finance')
        self.assertEqual(self.client.get('/marketing/').status_code, 403)
        self.assertEqual(self.client.get('/drama-studio/').status_code, 404)  # Drama Studio closed
        self.as_role('author')
        self.assertEqual(self.client.get('/finance/').status_code, 403)

    # -- Drama Studio (closed for now) ----------------------------------------
    def test_drama_studio_closed(self):
        self.client.logout()
        r = self.client.post('/login/', {'username': 'creator@bonovela.app', 'password': PASSWORD})
        self.assertRedirects(r, '/login/')
        self.assertNotIn('_auth_user_id', self.client.session)
        self.as_role('creator')  # a session from before the closure is signed out
        self.assertRedirects(self.client.get('/'), '/login/')
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertEqual(self.client.get('/drama-studio/').status_code, 404)

    @skip('Drama Studio is closed for now')
    def test_drama_pages_render(self):
        from apps.drama.models import Drama
        self.as_role('creator')
        d = Drama.objects.first()
        ep = d.episodes.first()
        self.get_ok('/drama-studio/', '/drama-studio/?f=live', '/drama-studio/new/', '/drama-studio/analytics/',
                    '/drama-studio/earnings/', f'/drama-studio/{d.pk}/', f'/drama-studio/{d.pk}/edit/',
                    f'/drama-studio/{d.pk}/stats/', f'/drama-studio/{d.pk}/episodes/new/',
                    f'/drama-studio/{d.pk}/episodes/{ep.pk}/')

    @skip('Drama Studio is closed for now')
    def test_creator_uploads_and_publishes(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from apps.drama.models import Drama, Episode
        self.as_role('creator')
        story = Story.objects.filter(is_signed=True).first()
        r = self.client.post('/drama-studio/new/', {'title': 'Pink Skies', 'cover_index': 2, 'story': story.pk,
                                                    'synopsis': 'A short drama.', 'tags': [Tag.objects.first().pk]})
        d = Drama.objects.get(title='Pink Skies')
        self.assertRedirects(r, f'/drama-studio/{d.pk}/')
        self.assertEqual(d.kind, Drama.KIND_ADAPTED)

        # Going live needs a published episode.
        self.client.post(f'/drama-studio/{d.pk}/action/', {'action': 'publish'})
        d.refresh_from_db()
        self.assertFalse(d.is_published)

        # Wrong file type is rejected; an mp4 is accepted.
        bad = SimpleUploadedFile('ep1.txt', b'hello', content_type='text/plain')
        self.client.post(f'/drama-studio/{d.pk}/episodes/new/', {'number': 1, 'video': bad, 'action': 'publish'})
        self.assertFalse(d.episodes.exists())
        video = SimpleUploadedFile('ep1.mp4', b'\x00\x00\x00\x18ftypmp42', content_type='video/mp4')
        self.client.post(f'/drama-studio/{d.pk}/episodes/new/', {'number': 1, 'title': 'Pilot', 'video': video,
                                                                 'duration_seconds': 75, 'action': 'publish'})
        ep = d.episodes.get()
        self.assertEqual(ep.status, Episode.STATUS_PUBLISHED)
        self.addCleanup(ep.video.delete, save=False)

        # Duplicate number is refused.
        self.client.post(f'/drama-studio/{d.pk}/episodes/new/', {'number': 1, 'video_url': 'https://cdn.x/e.mp4'})
        self.assertEqual(d.episodes.count(), 1)

        self.client.post(f'/drama-studio/{d.pk}/action/', {'action': 'publish'})
        d.refresh_from_db()
        self.assertTrue(d.is_published)

    @skip('Drama Studio is closed for now')
    def test_creator_cannot_edit_others_drama(self):
        from apps.drama.models import Drama
        other = User.objects.create_user(email='c2@x.com', username='c2', password=PASSWORD, role=User.ROLE_CREATOR)
        d = Drama.objects.create(creator=other, title='Theirs')
        self.as_role('creator')
        self.assertEqual(self.client.get(f'/drama-studio/{d.pk}/').status_code, 404)

    # -- Marketing ------------------------------------------------------------
    MARKETING_PAGES = [
        '/marketing/', '/marketing/?days=7', '/marketing/advertising/', '/marketing/ads/meta/', '/marketing/ads/google/',
        '/marketing/ads/tiktok/', '/marketing/ads/apple/?days=90', '/marketing/readers/',
        '/marketing/readers/?segment=never&q=read&source=organic', '/marketing/paying-readers/',
        '/marketing/non-paying-readers/', '/marketing/non-paying-readers/?segment=former', '/marketing/books/',
        '/marketing/promotions/', '/marketing/promotions/?status=active', '/marketing/discovery/',
        '/marketing/banners/', '/marketing/popups/', '/marketing/opening-screen/', '/marketing/notifications/',
        '/marketing/broadcasts/', '/marketing/promo-codes/', '/marketing/links/', '/marketing/funnel/',
        '/marketing/retention/', '/marketing/reports/', '/marketing/reports/?by=campaign',
        '/marketing/reports/?by=book', '/marketing/settings/', '/marketing/promotions/new/?kind=popups',
        '/marketing/promotions/new/?kind=opening', '/marketing/promotions/new/?kind=discovery',
    ] + [f'/marketing/settings/?tab={t}' for t in ('segments', 'caps', 'roles', 'events', 'audit')]

    def _import(self, rows):
        from django.core.files.uploadedfile import SimpleUploadedFile
        body = 'date,campaign_id,campaign_name,channel,book_id,budget,spend,impressions,clicks,installs,registrations,paying,revenue\n'
        body += '\n'.join(rows)
        return self.client.post('/marketing/ads/meta/', {'file': SimpleUploadedFile('r.csv', body.encode())})

    def test_marketing_pages_render_with_and_without_ad_data(self):
        from apps.marketing.models import AdCampaign, AdStat, Banner, MarketingMember
        manager = self.as_role('marketing')
        self.get_ok(*self.MARKETING_PAGES)  # empty: "not connected" everywhere
        self.assertContains(self.client.get('/marketing/'), 'Ad platforms not connected')
        self.assertEqual(MarketingMember.objects.get(user=manager).role, MarketingMember.ROLE_MANAGER)

        story = Story.objects.visible_in_app().first()
        day = timezone.localdate().isoformat()
        r = self._import([f'{day},meta-2026-0011,Rainy Night,Facebook,{story.book_code},7550,168.40,35120,880,170,120,12,296.50',
                          f'{day},META-2026-0012,Bad row,Instagram,BV-99999,1,1,1,1,1,1,1,1',
                          'yesterday,META-2026-0013,,,,,,,,,,,'])
        self.assertRedirects(r, '/marketing/ads/meta/')
        camp = AdCampaign.objects.get(code='META-2026-0011')
        self.assertEqual((camp.platform, camp.story, camp.budget_cents), ('meta', story, 755000))
        self.assertEqual(AdStat.objects.get(campaign=camp).spend_cents, 16840)
        self.assertEqual(AdCampaign.objects.count(), 1)  # bad book ID and bad date rejected
        self._import([f'{day},META-2026-0011,,,,,200,1,1,1,1,1,1'])  # re-import replaces the day
        self.assertEqual(AdStat.objects.get(campaign=camp).spend_cents, 20000)

        Banner.objects.create(title='Gala', placement='discover', story=story, label='Trending')
        self.get_ok(*self.MARKETING_PAGES, f'/marketing/books/?compare={story.pk}', '/marketing/ads/import-template.csv')
        page = self.client.get('/marketing/advertising/')
        self.assertContains(page, 'META-2026-0011')
        self.assertContains(page, '$200')
        reader = User.objects.get(email='reader@bonovela.app')
        self.assertContains(self.client.get(f'/marketing/readers/?reader=RD-{reader.public_id}'), 'Profile')
        csv = self.client.get('/marketing/reports/?by=platform&export=1')
        self.assertIn('Meta Ads,200.0', csv.content.decode())
        # Not on the marketing team: no access.
        self.as_role('reader')
        self.assertEqual(self.client.get('/marketing/').status_code, 403)

    def test_marketing_promotions_audiences_and_roles(self):
        from apps.marketing.models import Banner, MarketingAudit, MarketingMember
        self.as_role('marketing')
        story = Story.objects.visible_in_app().first()
        base = {'title': 'Never-paid pop-up', 'color_index': 1, 'placement': 'popup', 'target': 'story',
                'story': story.pk, 'audience': 'never', 'condition': 'chapter', 'order': 0,
                'starts_at': '2026-01-01T10:00', 'is_active': 'on'}
        self.assertRedirects(self.client.post('/marketing/promotions/new/?kind=popups', base), '/marketing/popups/')
        popup = Banner.objects.get(title='Never-paid pop-up')
        self.assertEqual((popup.audience, popup.condition, popup.status), ('never', 'chapter', 'active'))
        # Book promotions need a Book ID; a pop-up page can't create a Discover banner.
        self.client.post('/marketing/promotions/new/?kind=popups', {**base, 'title': 'No book', 'story': ''})
        self.client.post('/marketing/promotions/new/?kind=popups', {**base, 'title': 'Wrong', 'placement': 'discover'})
        self.assertFalse(Banner.objects.filter(title__in=['No book', 'Wrong']).exists())
        # An opening screen needs its full-screen image.
        self.client.post('/marketing/promotions/new/?kind=opening', {**base, 'title': 'Splash', 'placement': 'splash'})
        self.assertFalse(Banner.objects.filter(title='Splash').exists())

        # The API shows segment promotions only to readers in the segment.
        api = APIClient()
        self.assertEqual(api.get('/api/banners/?placement=popup').json(), [])  # signed out
        reader = User.objects.get(email='reader@bonovela.app')
        api.force_authenticate(reader)
        from apps.marketing import segments
        expected = [popup.pk] if segments.contains('never', reader) else []
        self.assertEqual([b['id'] for b in api.get('/api/banners/?placement=popup').json()], expected)
        api.post(f'/api/banners/{popup.pk}/click/')
        popup.refresh_from_db()
        self.assertEqual((popup.clicks, popup.book_opens), (1, 1))

        # Drafts stay out of the app until published; pause and delete are audited.
        self.client.post(f'/marketing/promotions/{popup.pk}/', {**base, 'is_draft': 'on'})
        popup.refresh_from_db()
        self.assertEqual(popup.status, 'draft')
        self.assertFalse(Banner.objects.live('popup').exists())
        self.client.post(f'/marketing/promotions/{popup.pk}/action/', {'action': 'publish'})
        self.client.post(f'/marketing/promotions/{popup.pk}/action/', {'action': 'toggle'})
        popup.refresh_from_db()
        self.assertEqual(popup.status, 'paused')
        # Discovery order arrows.
        Banner.objects.filter(placement='discover').delete()
        d1 = Banner.objects.create(title='D1', placement='discover', story=story, order=0)
        d2 = Banner.objects.create(title='D2', placement='discover', story=story, order=1)
        self.client.post('/marketing/discovery/', {'id': d2.pk, 'move': 'up'})
        self.assertEqual(list(Banner.objects.filter(placement='discover').order_by('order').values_list('pk', flat=True)),
                         [d2.pk, d1.pk])
        self.assertGreaterEqual(MarketingAudit.objects.filter(category='Promotion').count(), 5)

        # Roles: a Viewer reads but can't change promotions; an Analyst can import.
        viewer = User.objects.get(email='finance@bonovela.app')
        self.client.post('/marketing/settings/?tab=roles', {'action': 'add_member', 'email': viewer.email, 'role': 'viewer'})
        self.client.force_login(viewer)
        self.assertEqual(self.client.get('/marketing/discovery/').status_code, 200)
        self.assertEqual(self.client.post('/marketing/discovery/', {'id': d1.pk, 'move': 'up'}).status_code, 403)
        self.assertEqual(self.client.post('/marketing/promotions/new/', base).status_code, 403)
        self.assertEqual(self.client.get('/marketing/reports/?export=1').status_code, 403)
        MarketingMember.objects.filter(user=viewer).update(role='analyst')
        self.assertEqual(self.client.get('/marketing/reports/?export=1').status_code, 200)
        # Audit entries can't be edited.
        entry = MarketingAudit.objects.first()
        entry.action = 'x'
        with self.assertRaises(Exception):
            entry.save()

    def test_marketing_codes_broadcasts_and_settings(self):
        from apps.engagement.models import InboxMessage
        from apps.marketing.models import Broadcast, MarketingAudit, MarketingSettings, ReaderProfile
        from apps.wallet.models import CodeRedemption, RedeemCode
        self.as_role('marketing')
        reader = User.objects.get(email='reader@bonovela.app')
        api = APIClient()
        api.force_authenticate(reader)

        # Codes: server-side rules, rejections counted.
        self.client.post('/marketing/promo-codes/', {'code': 'fall25', 'reward': 'coins', 'bonus': 25, 'max_uses': 1, 'days': 10})
        self.client.post('/marketing/promo-codes/', {'code': 'naija3', 'reward': 'vouchers', 'bonus': 3, 'countries': 'Nigeria'})
        self.client.post('/marketing/promo-codes/', {'code': 'later', 'reward': 'coins', 'bonus': 5,
                                                     'starts_at': '2099-01-01T00:00'})
        self.assertEqual(api.post('/api/wallet/redeem/', {'code': 'fall25'}).json(), {'bonus': 25, 'vouchers': 0})
        self.assertEqual(api.post('/api/wallet/redeem/', {'code': 'fall25'}).status_code, 400)
        self.assertEqual(api.post('/api/wallet/redeem/', {'code': 'later'}).status_code, 400)
        self.assertEqual(api.post('/api/wallet/redeem/', {'code': 'naija3'}).json()['code'], 'ineligible')
        api.post('/api/auth/me/marketing/', {'country': 'Nigeria', 'source': 'tiktok', 'campaign': 'TTK-1',
                                             'platform': 'android', 'app_version': '1.0.4'}, format='json')
        self.assertEqual(api.post('/api/wallet/redeem/', {'code': 'naija3'}).json(), {'bonus': 0, 'vouchers': 3})
        self.assertEqual(RedeemCode.objects.get(code='FALL25').rejected, 1)
        self.assertEqual(CodeRedemption.objects.filter(user=reader).count(), 2)
        self.assertContains(self.client.get('/marketing/promo-codes/'), 'NAIJA3')
        # First touch is kept: a later report doesn't overwrite the source.
        api.post('/api/auth/me/marketing/', {'source': 'meta', 'campaign': 'META-9'}, format='json')
        self.assertEqual(ReaderProfile.objects.get(user=reader).source, 'tiktok')
        api.get('/api/auth/me/')
        self.assertTrue(reader.activity_days.exists())

        # Broadcasts: now, scheduled (sent by the cron job), cancelled.
        before = InboxMessage.objects.filter(user=reader).count()
        self.client.post('/marketing/broadcasts/', {'title': 'Hello', 'body': 'New dramas!', 'audience': 'readers',
                                                    'bonus': 5, 'channels': ['inapp', 'push']})
        b = Broadcast.objects.get(title='Hello')
        self.assertEqual((b.status, b.channels), ('sent', 'inapp,push'))
        self.assertEqual(InboxMessage.objects.filter(user=reader, broadcast=b).count(), 1)
        self.client.post('/marketing/broadcasts/', {'title': 'Later', 'body': 'Soon', 'audience': 'all',
                                                    'scheduled_at': '2099-01-01T10:00'})
        later = Broadcast.objects.get(title='Later')
        self.assertEqual((later.status, later.recipients), ('scheduled', 0))
        Broadcast.objects.filter(pk=later.pk).update(scheduled_at=timezone.now())
        call_command('publish_scheduled', stdout=StringIO())
        later.refresh_from_db()
        self.assertEqual(later.status, 'sent')
        self.assertEqual(InboxMessage.objects.filter(user=reader).count(), before + 2)
        # Notification promotions leave out readers without marketing consent.
        ReaderProfile.objects.filter(user=reader).update(marketing_consent=False)
        self.client.post('/marketing/notifications/', {'title': 'Push', 'body': 'Read on', 'audience': 'readers'})
        n = Broadcast.objects.get(title='Push')
        self.assertEqual(n.kind, 'notification')
        self.assertGreaterEqual(n.excluded, 1)
        self.assertFalse(InboxMessage.objects.filter(user=reader, broadcast=n).exists())
        self.assertContains(self.client.get('/marketing/broadcasts/'), 'BRC-')

        # Settings: segment rules and caps, audited; out-of-range values clamped.
        self.client.post('/marketing/settings/?tab=segments', {'action': 'segments', 'paying_lapse_days': '45',
                                                               'active_days': '7', 'inactive_days': '14', 'new_days': '7',
                                                               'stopped_chapters': '3'})
        self.client.post('/marketing/settings/?tab=caps', {'action': 'caps', 'popup_per_day': '2', 'splash_per_day': '1',
                                                           'push_per_week': '3', 'quiet_start': '99', 'quiet_end': '8'})
        cfg = MarketingSettings.current()
        self.assertEqual((cfg.paying_lapse_days, cfg.popup_per_day, cfg.quiet_start), (45, 2, 23))
        self.assertTrue(MarketingAudit.objects.filter(action__contains='30 \u2192 45').exists())
        self.client.post('/marketing/settings/', {'action': 'request', 'key': 'meta', 'account_id': 'act_1'})
        self.assertContains(self.client.get('/marketing/settings/'), 'act_1')
        self.assertContains(self.client.get('/marketing/ads/meta/'), 'Not connected')

    def test_campaign_link_and_public_book_page(self):
        from apps.marketing.models import CampaignLink, ReaderProfile
        self.as_role('marketing')
        story = Story.objects.visible_in_app().first()
        r = self.client.post('/marketing/links/', {'story': story.pk, 'source': 'meta', 'campaign': 'meta-2026-0011',
                                                   'preview': 5})
        link = CampaignLink.objects.get()
        self.assertEqual((link.campaign, link.preview), ('META-2026-0011', 5))
        self.assertContains(self.client.get(r.url), f'/b/{story.book_code}/?src=meta')
        self.client.logout()
        page = self.client.get(f'/b/{story.book_code}/?l={link.code}')
        self.assertContains(page, story.display_title)
        self.assertContains(page, 'Chapter 1')
        store = self.client.get(f'/b/{story.book_code}/store/?l={link.code}&os=android')
        self.assertIn('referrer=', store.url)
        self.assertIn(story.book_code, store.url.replace('%253D', '=').replace('%3D', '='))
        link.refresh_from_db()
        self.assertEqual((link.clicks, link.previews, link.store_visits), (1, 1, 1))
        self.assertEqual(self.client.get('/b/BV-99999/').status_code, 404)
        self.assertEqual(self.client.get('/b/nonsense/').status_code, 404)
        # The app reports the link after install: the reader is attributed to it.
        reader = User.objects.get(email='reader@bonovela.app')
        api = APIClient()
        api.force_authenticate(reader)
        api.post('/api/auth/me/marketing/', {'link': link.code}, format='json')
        p = ReaderProfile.objects.get(user=reader)
        self.assertEqual((p.link, p.source, p.campaign), (link, 'meta', 'META-2026-0011'))
        self.assertEqual(link.installs, 1)

    # -- Finance --------------------------------------------------------------
    def test_finance_stage_one_pages_settings_expenses_team_audit(self):
        from django.core.exceptions import PermissionDenied
        from apps.finance.models import AuditEntry, Expense, FinanceMember, FinanceSettings
        lead = self.as_role('finance')  # finance staff start as Finance Lead
        self.get_ok('/finance/', '/finance/expenses/', '/finance/settings/', '/finance/audit/', '/finance/team/',
                    '/finance/payouts/?tab=balances', '/finance/expenses/?month=2026-01')
        self.assertEqual(FinanceMember.objects.get(user=lead).role, FinanceMember.ROLE_LEAD)
        # Settings: Management only, every change audited.
        self.client.post('/finance/settings/', {'author_share_pct': '60', 'processing_fee_pct': '3',
                                                'minimum_payout_cents': '100', 'chargeback_reserve_pct': '5'})
        self.assertEqual(FinanceSettings.current().author_share_pct, 50)
        self.client.force_login(User.objects.get(email='admin@bonovela.app'))
        self.client.post('/finance/settings/', {'author_share_pct': '60', 'processing_fee_pct': '3',
                                                'minimum_payout_cents': '100', 'chargeback_reserve_pct': '5',
                                                'two_person_approval': 'on'})
        self.assertEqual(FinanceSettings.current().author_share_pct, 60)
        self.assertTrue(AuditEntry.objects.filter(action='Changed author share', detail='50% \u2192 60%').exists())
        self.client.post('/finance/settings/', {'author_share_pct': '160', 'processing_fee_pct': '3',
                                                'minimum_payout_cents': '100', 'chargeback_reserve_pct': '5'})
        self.assertEqual(FinanceSettings.current().author_share_pct, 60)  # out of range: refused
        # Expenses: add, show on the Treasury, pay, delete; all audited.
        self.client.post('/finance/expenses/', {'action': 'add', 'title': 'Northwind Cloud', 'category': 'Hosting',
                                                'amount': '4120', 'date': '2026-11-11', 'status': 'due'})
        e = Expense.objects.get(title='Northwind Cloud')
        self.assertEqual((e.amount_cents, e.status), (412000, 'due'))
        self.assertContains(self.client.get('/finance/expenses/?month=2026-11'), 'Northwind Cloud')
        self.get_ok('/finance/', '/finance/treasury/')
        self.client.post('/finance/expenses/', {'action': 'paid', 'expense': e.pk})
        e.refresh_from_db()
        self.assertEqual(e.status, 'paid')
        self.client.post('/finance/expenses/', {'action': 'delete', 'expense': e.pk})
        self.assertFalse(Expense.objects.exists())
        self.assertEqual(AuditEntry.objects.filter(category='Expense').count(), 3)
        # Team: add a Viewer, who can look but not act.
        viewer = User.objects.get(email='marketing@bonovela.app')
        self.client.post('/finance/team/', {'action': 'add', 'email': viewer.email, 'role': 'viewer'})
        self.client.force_login(viewer)
        self.assertEqual(self.client.get('/finance/expenses/').status_code, 200)
        self.client.post('/finance/expenses/', {'action': 'add', 'title': 'X', 'category': 'Other',
                                                'amount': '1', 'date': '2026-11-11'})
        self.assertFalse(Expense.objects.exists())
        self.assertEqual(self.client.get('/finance/team/').status_code, 200)
        # Not on the team: no access.
        self.client.force_login(User.objects.get(email='reader@bonovela.app'))
        self.assertEqual(self.client.get('/finance/').status_code, 403)
        # The log is append-only.
        entry = AuditEntry.objects.first()
        entry.detail = 'changed'
        with self.assertRaises(PermissionDenied):
            entry.save()
        with self.assertRaises(PermissionDenied):
            entry.delete()

    def test_finance_pages_and_csv(self):
        self.as_role('finance')
        self.get_ok('/finance/', '/finance/transactions/', '/finance/transactions/?category=top_up&status=succeeded&q=reader',
                    '/finance/balances/', '/finance/balances/?due=1', '/finance/payouts/?tab=balances',
                    '/finance/statements/', '/finance/reports/', '/finance/revenue/', '/finance/revenue/?month=2026-01',
                    '/finance/search/', '/finance/search/?q=reader', '/finance/search/?q=TX-1&type=Transaction')
        for url in ['/finance/transactions/?export=csv', '/finance/balances/?export=csv', '/finance/reports/?download=pl',
                    '/finance/reports/?download=tax', '/finance/revenue/?export=csv']:
            r = self.client.get(url)
            self.assertEqual(r['Content-Type'], 'text/csv', url)
            self.assertGreater(len(r.content.splitlines()), 1, url)
        self.assertRedirects(self.client.get('/finance/payouts/'), '/finance/approvals/')

    def test_finance_stage_two_revenue_search_reports_and_rules(self):
        from apps.catalog.models import Story
        from apps.finance.models import AuditEntry, Expense, FinanceSettings
        from apps.wallet import services as wallet
        from apps.wallet.models import AuthorEarning, Payout, Transaction
        reader = User.objects.get(email='reader@bonovela.app')
        Transaction.objects.create(user=reader, kind=Transaction.KIND_TOP_UP, title='Coin pack \u2014 1,200 coins',
                                   coins=1200, price_cents=1999)
        # Author share comes from Finance Settings.
        fs = FinanceSettings.current()
        fs.author_share_pct = 60
        fs.save()
        story = Story.objects.filter(is_signed=True).first()
        before = AuthorEarning.objects.filter(author=story.author).count()
        wallet._credit_author(story, 100, 'test')
        self.assertEqual(AuthorEarning.objects.filter(author=story.author).latest('pk').amount_cents, 60)
        self.assertEqual(AuthorEarning.objects.filter(author=story.author).count(), before + 1)

        self.as_role('finance')
        r = self.client.get('/finance/revenue/')
        self.assertContains(r, 'Reader spending')
        self.assertEqual(r.context['gross'] - r.context['fees'], r.context['net'])
        # Search finds a transaction by amount and a payout by ID.
        self.assertContains(self.client.get('/finance/search/?q=19.99'), 'Coin pack \u2014 1,200 coins')
        creator = User.objects.get(email='creator@bonovela.app')
        big = Payout.objects.create(author=creator, amount_cents=600000, period_end=timezone.localdate())
        self.assertContains(self.client.get(f'/finance/search/?q=PO-{big.pk}'), f'Payout to {creator.display_name}')
        Expense.objects.create(title='Northwind Cloud', category='Hosting', amount_cents=412000)
        self.assertContains(self.client.get('/finance/search/?q=northwind&type=Invoice'), 'Northwind Cloud')
        # Two-person approval: $1,000 or more needs two different approvers.
        url = f'/finance/approvals/{big.pk}/'
        self.client.post(url, {'action': 'approve', 'amount': '6000'})
        big.refresh_from_db()
        self.assertEqual((big.status, big.approved_by.email), (Payout.STATUS_PENDING, 'finance@bonovela.app'))
        self.client.post(url, {'action': 'approve', 'amount': '6000'})  # same person again
        big.refresh_from_db()
        self.assertEqual(big.status, Payout.STATUS_PENDING)
        self.client.force_login(User.objects.get(email='admin@bonovela.app'))
        self.client.post(url, {'action': 'approve', 'amount': '6000'})
        big.refresh_from_db()
        self.assertEqual((big.status, big.second_approved_by.email), (Payout.STATUS_APPROVED, 'admin@bonovela.app'))
        self.client.post(url, {'action': 'paid', 'reference': 'W-1'})
        big.refresh_from_db()
        self.assertEqual(big.status, Payout.STATUS_PAID)
        # Report downloads are audited.
        r = self.client.get('/finance/reports/?download=pl')
        self.assertEqual(r['Content-Type'], 'text/csv')
        self.assertIn(b'Net profit', r.content)
        self.assertTrue(AuditEntry.objects.filter(action='Downloaded report').exists())
        self.assertEqual(self.client.get('/finance/reports/?download=authors')['Content-Type'], 'text/csv')

    def test_finance_stage_three_desks(self):
        from datetime import timedelta as td
        from apps.catalog.models import Chapter, Story
        from apps.finance.models import (BonusAward, BonusProgram, FinanceSettings, ProcessorPayout, RefundCase,
                                         SubscriberRead, SubscriptionShare, SupportTicket)
        from apps.wallet import services as wallet
        from apps.wallet.models import AuthorEarning, Subscription, SubscriptionPlan, Transaction
        from rest_framework.test import APIClient
        reader = User.objects.get(email='reader@bonovela.app')
        plan = SubscriptionPlan.objects.order_by('days').first() or SubscriptionPlan.objects.create(
            name='Monthly', price_cents=999, days=30)
        now = timezone.now()
        Subscription.objects.create(user=reader, plan=plan, starts_at=now - td(days=1), ends_at=now + td(days=30))
        # A Plus reader opening a paid short-story chapter is a subscriber read.
        story = Story.objects.visible_in_app().filter(is_short=True).first()
        chapter = story.chapters.filter(status=Chapter.STATUS_PUBLISHED).order_by('number').last()
        story.paid_from_chapter = chapter.number  # Pay-to-Read approved from this chapter
        story.save(update_fields=['paid_from_chapter'])
        self.assertFalse(chapter.is_free, 'seed short story needs a paid chapter')
        api = APIClient()
        api.force_authenticate(reader)
        api.get(f'/api/books/{story.pk}/chapters/{chapter.number}/')
        api.get(f'/api/books/{story.pk}/chapters/{chapter.number}/')  # same month: counted once
        self.assertEqual(SubscriberRead.objects.filter(user=reader, chapter=chapter).count(), 1)

        self.as_role('finance')
        r = self.client.get('/finance/subscriptions/')
        self.assertGreater(r.context['pool']['pool'], 0)
        share = SubscriptionShare.objects.get(author=story.author)
        self.assertEqual(share.suggested_cents, r.context['pool']['pool'])  # only author with reads
        self.client.post('/finance/subscriptions/', {'action': 'approve', 'share': share.pk, 'amount': '1.50'})
        share.refresh_from_db()
        self.assertEqual((share.status, share.approved_cents), ('approved', 150))
        self.assertTrue(AuthorEarning.objects.filter(author=story.author, type='subscription_share',
                                                     amount_cents=150).exists())
        self.assertEqual(self.client.get('/finance/subscriptions/?export=csv')['Content-Type'], 'text/csv')

        # Refunds: small ones approve themselves when the setting is on; others are decided on the case page.
        fs = FinanceSettings.current()
        fs.auto_approve_small_refunds = True
        fs.save()
        self.client.post('/finance/refunds/', {'email': reader.email, 'amount': '2.99', 'reason': 'Bought twice',
                                               'kind': 'refund', 'processor': 'Google Play'})
        self.assertEqual(RefundCase.objects.get(amount_cents=299).status, 'refunded')
        wallet.credit_coins(reader, 500, 'test coins')
        self.client.post('/finance/refunds/', {'email': reader.email, 'amount': '19.99', 'reason': 'Accidental pack',
                                               'kind': 'refund', 'processor': 'Stripe'})
        case = RefundCase.objects.get(amount_cents=1999)
        self.assertContains(self.client.get(f'/finance/refunds/{case.pk}/'), 'test coins')
        before = wallet.wallet_for(reader).coins
        self.client.post(f'/finance/refunds/{case.pk}/', {'action': 'refund', 'amount': '19.99', 'coins': '500'})
        case.refresh_from_db()
        self.assertEqual((case.status, case.coins_removed), ('refunded', 500))
        self.assertEqual(wallet.wallet_for(reader).coins, before - 500)

        # Support: log a report, check payments, credit coins and Plus days.
        self.client.post('/finance/support/', {'action': 'new', 'email': reader.email, 'category': 'coins',
                                               'issue': 'not_delivered', 'message': 'Bought 1,000 coins, got nothing'})
        ticket = SupportTicket.objects.get()
        self.assertContains(self.client.get(f'/finance/support/?q={reader.email}'), 'Their latest payments')
        coins = wallet.wallet_for(reader).coins
        ends = reader.subscriptions.order_by('-ends_at').first().ends_at
        self.client.post('/finance/support/', {'action': 'credit', 'ticket': ticket.pk, 'coins': '1000', 'days': '7'})
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, 'resolved')
        self.assertEqual(wallet.wallet_for(reader).coins, coins + 1000)
        self.assertGreater(reader.subscriptions.order_by('-ends_at').first().ends_at, ends)
        self.assertTrue(reader.inbox.filter(title__contains='credited').exists())

        # Bonuses: author programmes pay into income, reader programmes pay coins.
        self.client.post('/finance/bonuses/', {'action': 'program', 'name': 'Top 10 Monthly Authors',
                                               'description': 'Cash bonus', 'audience': 'authors', 'budget': '15000'})
        prog = BonusProgram.objects.get()
        self.client.post('/finance/bonuses/', {'action': 'award', 'program': prog.pk, 'email': story.author.email,
                                               'amount': '2500', 'date': timezone.localdate().isoformat()})
        award = BonusAward.objects.get()
        self.client.post('/finance/bonuses/', {'action': 'pay', 'award': award.pk})
        award.refresh_from_db()
        self.assertEqual(award.status, 'paid')
        self.assertTrue(AuthorEarning.objects.filter(author=story.author, type='others', amount_cents=250000).exists())
        self.assertEqual(self.client.get('/finance/bonuses/').context['programs'][0].used, 250000)

        # Reconciliation: matched when the statement equals the ledger, otherwise resolve with a note.
        today = timezone.localdate().isoformat()
        self.client.post('/finance/reconciliation/', {'action': 'add', 'source': 'Bank', 'reference': 'WIRE-1',
                                                      'start': today, 'end': today, 'amount': '0'})
        self.assertEqual(ProcessorPayout.objects.get(reference='WIRE-1').status, 'matched')
        self.client.post('/finance/reconciliation/', {'action': 'add', 'source': 'Apple', 'reference': 'AAPL-1',
                                                      'start': today, 'end': today, 'amount': '12.00'})
        diff = ProcessorPayout.objects.get(reference='AAPL-1')
        self.assertEqual(diff.status, 'review')
        self.client.post('/finance/reconciliation/', {'payout': diff.pk, 'note': ''})
        diff.refresh_from_db()
        self.assertEqual(diff.status, 'review')  # needs an explanation
        self.client.post('/finance/reconciliation/', {'payout': diff.pk, 'note': 'Apple FX rounding'})
        diff.refresh_from_db()
        self.assertEqual(diff.status, 'resolved')
        self.get_ok('/finance/refunds/?tab=resolved', '/finance/support/?tab=resolved',
                    '/finance/subscriptions/?tab=subscriptions', '/finance/reconciliation/')

    def test_payout_flow(self):
        from apps.wallet.models import Payout, PayoutMethod
        creator = User.objects.get(email='creator@bonovela.app')
        PayoutMethod.objects.create(author=creator, method='paypal', account_name='Studio', account_detail='s@x.com')
        self.as_role('finance')
        self.client.post('/finance/payouts/generate/')
        payout = Payout.objects.get(author=creator)
        self.assertEqual(payout.status, Payout.STATUS_PENDING)
        self.assertIn('PayPal', payout.method)
        # Generating again doesn't double-pay: the pending amount is held.
        self.client.post('/finance/payouts/generate/')
        self.assertEqual(Payout.objects.filter(author=creator).count(), 1)

        url = f'/finance/approvals/{payout.pk}/'
        self.client.post(url, {'action': 'paid', 'reference': 'PP-123'})  # not approved yet
        payout.refresh_from_db()
        self.assertEqual(payout.status, Payout.STATUS_PENDING)
        self.client.post(url, {'action': 'approve', 'amount': f'{payout.requested_cents / 100:.2f}'})
        self.client.post(url, {'action': 'paid'})  # no reference
        payout.refresh_from_db()
        self.assertEqual(payout.status, Payout.STATUS_APPROVED)
        self.client.post(url, {'action': 'paid', 'reference': 'PP-123'})
        payout.refresh_from_db()
        self.assertEqual(payout.status, Payout.STATUS_PAID)
        self.assertTrue(creator.inbox.filter(title__startswith='Payment sent').exists())

    BANK = {'method': 'bank', 'country': 'Nigeria', 'currency': 'USD', 'bank_name': 'FCMB',
            'swift_code': 'FCMBNGLA', 'account_detail': '1047547276', 'account_name': 'Joy Mercy Osemeke',
            'address': 'Agbara Branch', 'city': 'Lagos', 'state': 'Edo', 'postal_code': '100001'}

    def test_author_withdrawal_minimum_monthly_limit_and_history(self):
        from apps.wallet.models import AuthorEarning, Payout
        author = User.objects.get(email='author@bonovela.app')
        Payout.objects.filter(author=author).delete()
        AuthorEarning.objects.filter(author=author).delete()
        from apps.wallet import income
        from apps.wallet.models import IncomeRelease
        IncomeRelease.objects.filter(author=author).delete()
        last_month = (timezone.localdate().replace(day=1) - timedelta(days=1)).replace(day=1)
        AuthorEarning.objects.create(author=author, type='profit_share', amount_cents=30000, period=last_month)
        income.release(author, 9000)  # Finance makes $90 available
        self.as_role('author')
        self.assertContains(self.client.get('/author/income/withdraw/'), 'You can withdraw once')
        self.client.post('/author/income/withdraw/', {**self.BANK, 'amount': '90', 'confirmed': 'True'})
        self.assertFalse(Payout.objects.filter(author=author).exists())  # under the $100 minimum
        income.release(author, 21000)  # $300 available, carry over $0
        self.client.post('/author/income/withdraw/', {**self.BANK, 'amount': '200'})  # not confirmed in the dialog
        self.assertFalse(Payout.objects.filter(author=author).exists())
        self.client.post('/author/income/withdraw/', {**self.BANK, 'amount': '400', 'confirmed': 'True'})  # > balance
        self.assertFalse(Payout.objects.filter(author=author).exists())
        r = self.client.post('/author/income/withdraw/', {**self.BANK, 'amount': '200', 'confirmed': 'True',
                                                         'intermediary_swift': 'FCMBNGLA', 'nickname': 'Reina'})
        self.assertRedirects(r, '/author/income/withdrawals/')
        w = Payout.objects.get(author=author)
        self.assertEqual((w.category, w.requested_cents, w.status), ('withdrawal', 20000, 'pending'))
        # Changing saved payment details waits for the Chief Editor.
        from apps.wallet.models import PayoutMethodChange
        self.assertEqual(PayoutMethodChange.objects.get(author=author, status='pending').data['nickname'], 'Reina')
        # One withdrawal a month.
        self.client.post('/author/income/withdraw/', {**self.BANK, 'amount': '100', 'confirmed': 'True'})
        self.assertEqual(Payout.objects.filter(author=author).count(), 1)
        page = self.client.get('/author/income/withdrawals/')
        self.assertContains(page, '$200.00')
        self.assertContains(page, 'Pending')
        self.assertContains(self.client.get(f'/author/income/withdrawals/?id={w.pk}'), 'Amount requested')
        # Finance pays $150 of it; the author sees it as successful.
        self.as_role('finance')
        self.assertContains(self.client.get('/finance/withdrawals/'), w.code)
        self.client.post(f'/finance/approvals/{w.pk}/', {'action': 'approve', 'amount': '150'})
        self.client.post(f'/finance/approvals/{w.pk}/', {'action': 'paid', 'reference': 'PSTK-TRF-1'})
        w.refresh_from_db()
        self.assertEqual((w.status, w.amount_cents, w.requested_cents), ('paid', 15000, 20000))
        self.as_role('author')
        self.assertContains(self.client.get('/author/income/withdrawals/'), 'Successful')
        self.assertContains(self.client.get('/author/income/'), '$150.00')  # $300 - $150 paid

    def test_finance_records_approvals_and_treasury(self):
        from apps.finance.models import AuditEntry, VerifiedBalance
        from apps.wallet.models import AuthorEarning, Payout, PayoutMethod, Transaction
        reader = User.objects.get(email='reader@bonovela.app')
        author = User.objects.get(email='author@bonovela.app')
        Transaction.objects.create(user=reader, kind='top_up', title='Coin package \u2014 500 coins', coins=500,
                                   price_cents=499, provider='google_play', reference='GPA.1')
        Transaction.objects.create(user=reader, kind='subscription', title='Premium Monthly', price_cents=799,
                                   provider='paystack', status='failed')
        PayoutMethod.objects.create(author=author, method='bank', account_name='Ada', account_detail='0123456789',
                                    bank_name='GTBank')
        AuthorEarning.objects.create(author=author, type='profit_share', amount_cents=50000)
        req = Payout.objects.create(author=author, amount_cents=40000, period_end=timezone.localdate())
        self.as_role('finance')
        code = f'RD-{reader.public_id}'
        self.get_ok('/finance/', '/finance/?days=7', '/finance/treasury/', '/finance/transactions/',
                    '/finance/readers/', f'/finance/readers/{code}/', '/finance/authors/', f'/finance/authors/AUT-{author.public_id}/',
                    '/finance/staff/', '/finance/coins/', '/finance/subscription-payments/', '/finance/gifts/',
                    '/finance/approvals/', f'/finance/approvals/?tab=all&open={req.pk}', '/finance/withdrawals/',
                    '/finance/readers/?q=reader', '/finance/transactions/?q=' + code)
        self.assertContains(self.client.get('/finance/coins/'), 'Google Play')
        self.assertContains(self.client.get('/finance/transactions/?status=failed'), 'Premium Monthly')
        self.assertEqual(self.client.get('/finance/readers/RD-x/').status_code, 404)
        csv = self.client.get('/finance/coins/?export=csv')
        self.assertIn('GPA.1', csv.content.decode())
        # Revenue: only succeeded payments count; store fee comes off.
        r = self.client.get('/finance/')
        self.assertGreaterEqual(r.context['p']['gross'], 499)
        # Partial approval, review, hold, confidential rejection.
        url = f'/finance/approvals/{req.pk}/'
        self.client.post(url, {'action': 'approve', 'amount': '500'})  # more than requested: refused
        req.refresh_from_db()
        self.assertEqual(req.status, 'pending')
        self.client.post(url, {'action': 'review'})
        self.client.post(url, {'action': 'hold'})
        req.refresh_from_db()
        self.assertEqual(req.status, 'hold')
        self.client.post(url, {'action': 'reject'})  # needs a reason
        req.refresh_from_db()
        self.assertEqual(req.status, 'hold')
        inbox_before = author.inbox.count()
        self.client.post(url, {'action': 'reject', 'note': 'Duplicate request'})
        req.refresh_from_db()
        self.assertEqual((req.status, req.rejection_reason), ('rejected', 'Duplicate request'))
        self.assertEqual(author.inbox.count(), inbox_before)  # nobody is told
        self.assertEqual(req.events.count(), 3)
        self.assertTrue(AuditEntry.objects.filter(reference=req.code, action__contains='confidential').exists())
        # Rejected money is back in the balance; the author never sees the rejection.
        from apps.wallet.services import available_to_withdraw
        from apps.wallet.models import IncomeRelease
        released = sum(r.amount_cents for r in IncomeRelease.objects.filter(author=author))
        held = sum(p.amount_cents for p in Payout.objects.filter(author=author, status__in=Payout.COMMITTED))
        self.assertEqual(available_to_withdraw(author), max(0, released - held))
        self.assertNotIn(req.pk, Payout.objects.filter(status__in=Payout.COMMITTED).values_list('pk', flat=True))
        self.as_role('author')
        self.assertNotContains(self.client.get('/author/income/withdrawals/'), req.code)
        # Treasury: settle the Google Play payments and verify a balance.
        self.as_role('finance')
        self.client.post('/finance/treasury/', {'action': 'settle', 'provider': 'google_play',
                                                'upto': timezone.localdate().isoformat(), 'settlement_ref': 'GP-1'})
        self.assertTrue(Transaction.objects.get(reference='GPA.1').settled_at)
        self.client.post('/finance/treasury/', {'action': 'verify', 'account': 'settled', 'amount': '4.24',
                                                'as_of': timezone.localdate().isoformat(), 'statement_ref': 'GTB-1'})
        self.assertEqual(VerifiedBalance.objects.get().cents, 424)
        page = self.client.get('/finance/treasury/')
        self.assertContains(page, 'GTB-1')
        self.assertContains(page, 'Settlement from Google Play')

    def test_contract_rejection_cooldown_and_approval_email(self):
        from datetime import timedelta as td
        from django.core import mail
        from apps.editorial import services as editorial
        from apps.editorial.models import ContractApplication
        story = Story.objects.filter(is_signed=False, author__email='author@bonovela.app').first() or \
            Story.objects.filter(is_signed=False).first()
        story.applications.all().delete()
        se, ce = User.objects.get(email='se@bonovela.app'), User.objects.get(email='ce@bonovela.app')
        # Rejected without a reason: the author sees the standard message and must wait 24 hours.
        app = ContractApplication.objects.create(story=story)
        editorial.se_decide(app, se, 'reject')
        app.refresh_from_db()
        self.assertEqual(app.feedback, ContractApplication.AUTO_REJECTION)
        self.assertEqual(app.author_view()['title'], 'Application Closed:')
        self.assertIsNotNone(story.contract_cooldown_until)
        self.assertFalse(story.can_apply_for_contract)
        self.client.force_login(story.author)
        page = self.client.get('/author/')
        self.assertContains(page, 'Rejected')
        self.assertContains(page, 'improve its pacing')
        ContractApplication.objects.filter(pk=app.pk).update(rejected_at=timezone.now() - td(hours=25))
        self.assertIsNone(story.contract_cooldown_until)
        # Applied -> "under review"; contract sent -> email with the book details.
        app2 = ContractApplication.objects.create(story=story)
        self.assertIn('support@bonovela.com', app2.author_view()['message'])
        editorial.se_decide(app2, se, 'approve')
        with self.captureOnCommitCallbacks(execute=True):
            editorial.ce_send_contract(app2, ce)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Congratulations', mail.outbox[0].subject)
        html = mail.outbox[0].alternatives[0][0]
        self.assertIn(story.display_title, html)
        self.assertIn('bonovela-logo', html)
        self.assertEqual(app2.author_view()['title'], 'Contract sent to your email')
        self.assertContains(self.client.get('/author/'), 'Contract sent to your email')

    def test_chapter_formatting_keeps_every_word(self):
        story = Story.objects.first()
        messy = '  First   line\r\n\r\n\r\n\r\nshe said it was\nraining.\u00a0\u00a0Then\t he left.\n\n\n  "Wait," she called.\n"No."'
        ch = Chapter.objects.create(story=story, number=999, content=messy)
        self.assertEqual(ch.content, 'First line\n\nshe said it was raining. Then he left.\n\n"Wait," she called.\n\n"No."')
        self.assertEqual(ch.content.split(), messy.split())

    def test_author_income_update_flow(self):
        """Finance approves earnings; month-end leftovers become Carry over;
        Finance releases part of it; the author withdraws it."""
        from apps.wallet import income
        from apps.wallet.models import AuthorEarning, IncomeRelease, Payout, PayoutMethod
        from apps.wallet import services as wallet
        story = Story.objects.filter(is_removed=False).first()
        author = story.author
        AuthorEarning.objects.filter(author=author).delete()
        Payout.objects.filter(author=author).delete()
        IncomeRelease.objects.filter(author=author).delete()
        Story.objects.filter(pk=story.pk).update(is_signed=True, status=Story.STATUS_COMPLETED)
        story.refresh_from_db()
        # Reader spending creates one pending Profit Share line per book per month.
        reader = User.objects.get(email='reader@bonovela.app')
        wallet.credit_coins(reader, 500, 'test')
        wallet._credit_author(story, 100, 'Unlock')
        wallet._credit_author(story, 100, 'Unlock')
        line = AuthorEarning.objects.get(author=author, type='profit_share')
        self.assertEqual(line.status, 'pending')
        self.assertEqual(line.amount_cents, 2 * line.amount_cents // 2)
        self.client.force_login(author)
        self.assertNotContains(self.client.get('/author/income/profit_share/'), story.display_title)
        # Finance: pages, approve, reject needs a reason.
        self.as_role('finance')
        for tab in ('profit', 'completion', 'onetime', 'rewards', 'available'):
            self.get_ok(f'/finance/income/?tab={tab}')
        self.assertContains(self.client.get('/finance/income/?tab=completion'), 'UPDATE COMPLETION BONUS')
        self.client.post('/finance/income/?tab=profit', {'action': 'reject', 'id': line.pk})
        line.refresh_from_db()
        self.assertEqual(line.status, 'pending')
        self.client.post('/finance/income/?tab=profit', {'action': 'approve', 'id': line.pk})
        line.refresh_from_db()
        self.assertEqual(line.status, 'approved')
        # Completion Bonus: fixed $40, once per book.
        self.client.post('/finance/income/?tab=completion', {'action': 'completion', 'story': story.pk})
        self.client.post('/finance/income/?tab=completion', {'action': 'completion', 'story': story.pk})
        bonuses = AuthorEarning.objects.filter(story=story, type='completion')
        self.assertEqual([b.amount_cents for b in bonuses], [4000])
        # One-time payment needs a reason; amount is free.
        self.client.post('/finance/income/?tab=onetime', {'action': 'onetime', 'author': f'AUT-{author.public_id}', 'amount': '25'})
        self.assertFalse(AuthorEarning.objects.filter(author=author, type='one_time').exists())
        self.client.post('/finance/income/?tab=onetime', {'action': 'onetime', 'author': f'AUT-{author.public_id}',
                                                          'amount': '25.50', 'reason': 'Contest prize'})
        self.assertEqual(AuthorEarning.objects.get(author=author, type='one_time').amount_cents, 2550)
        # The author sees this month's sections and the books behind them.
        self.client.force_login(author)
        page = self.client.get('/author/income/')
        self.assertContains(page, '$40.00')
        detail = self.client.get('/author/income/profit_share/')
        self.assertContains(detail, story.display_title)
        self.assertContains(detail, story.book_code)
        self.assertContains(detail, 'Long Story' if not story.is_short else 'Short Story')
        # Next month everything unwithdrawn is Carry over. The client's example: $109 -> release $100.
        AuthorEarning.objects.filter(author=author).delete()
        last = (timezone.localdate().replace(day=1) - timedelta(days=1)).replace(day=1)
        AuthorEarning.objects.create(author=author, type='profit_share', amount_cents=10900, period=last)
        self.assertEqual(income.balances(author)['carry_over'], 10900)
        self.as_role('finance')
        self.client.post('/finance/income/?tab=available', {'action': 'release', 'author': f'AUT-{author.public_id}', 'amount': '200'})
        self.assertEqual(income.balances(author)['available'], 0)  # more than Carry over: refused
        self.client.post('/finance/income/?tab=available', {'action': 'release', 'author': f'AUT-{author.public_id}', 'amount': '100'})
        b = income.balances(author)
        self.assertEqual((b['carry_over'], b['available']), (900, 10000))
        self.assertContains(self.client.get(f'/finance/income/?tab=available&q=AUT-{author.public_id}'), '$9.00')
        # Withdrawing the full $100: Available $0, Pending withdrawal $100.
        PayoutMethod.objects.update_or_create(author=author, defaults={'method': 'paypal', 'account_name': 'A',
                                                                       'account_detail': 'a@x.com'})
        w = wallet.place_withdrawal(author, 10000, author.payout_method)
        b = income.balances(author)
        self.assertEqual((b['available'], b['pending_withdrawal']), (0, 10000))
        # Rejected by Finance: the $100 is available again, the record stays.
        Payout.objects.filter(pk=w.pk).update(status='rejected')
        b = income.balances(author)
        self.assertEqual((b['available'], b['pending_withdrawal']), (10000, 0))
        self.assertTrue(Payout.objects.filter(pk=w.pk).exists())

    def test_pay_to_read_application_and_editor_choice(self):
        from django.test import override_settings
        from apps.catalog import feeds
        from apps.editorial.models import PayToReadApplication
        from django.db.models import Count, Q
        story = (Story.objects.filter(is_short=False, is_removed=False)
                 .annotate(n=Count('chapters', filter=Q(chapters__status='published'))).order_by('-n').first())
        self.assertGreaterEqual(story.n, 3)
        Story.objects.filter(pk=story.pk).update(is_signed=True, editor=User.objects.get(email='se@bonovela.app'))
        story.refresh_from_db()
        chapters = list(story.published_chapters().order_by('number'))
        # Free until approved, whatever the chapter number.
        self.assertTrue(all(c.is_free for c in chapters))
        self.client.force_login(story.author)
        with override_settings(BONOVELA={**settings.BONOVELA, 'PAY_TO_READ_MIN_WORDS': 10 ** 7}):
            self.client.post(f'/author/stories/{story.pk}/pay-to-read/', {'chapter': 2})
            self.assertFalse(PayToReadApplication.objects.exists())  # not 30,000 words yet
        with override_settings(BONOVELA={**settings.BONOVELA, 'PAY_TO_READ_MIN_WORDS': 1, 'MIN_LIVE_CHAPTERS': 1}):
            # Pay-to-Read lives on the book's page (Monetization), not as a card on the Stories list.
            self.assertNotContains(self.client.get('/author/'), 'Apply for Pay-to-Read')
            self.assertContains(self.client.get(f'/author/stories/{story.pk}/chapters/'), 'Eligible')
            r = self.client.post(f'/author/stories/{story.pk}/pay-to-read/', {'chapter': 3, 'message': 'Please'},
                                 follow=True)
            app = PayToReadApplication.objects.filter(story=story).first()
            self.assertIsNotNone(app, [str(m) for m in r.context['messages']])
            self.assertEqual((app.status, app.requested_from), ('pending', 3))
            self.assertContains(self.client.get(f'/author/stories/{story.pk}/chapters/'), 'Pending review')
            free_books = [b['books'] for b in feeds.discover_feed('Free')]
            # The editor picks chapter 2 instead.
            self.as_role('se')
            self.assertContains(self.client.get('/editorial/pay-to-read/'), story.display_title)
            self.client.post('/editorial/pay-to-read/', {'application': app.pk, 'action': 'approve', 'chapter': 2})
        app.refresh_from_db()
        story.refresh_from_db()
        self.assertEqual((app.status, app.approved_from, story.paid_from_chapter), ('approved', 2, 2))
        c1, c2 = chapters[0], chapters[1]
        c1.refresh_from_db(), c2.refresh_from_db()
        self.assertTrue(c1.is_free)
        self.assertFalse(c2.is_free)
        self.assertTrue(story.author.inbox.filter(title='Pay-to-Read Approved!', body__contains='chapter 2').exists())
        # It leaves the Free Reading Section.
        with override_settings(BONOVELA={**settings.BONOVELA, 'MIN_LIVE_CHAPTERS': 1}):
            ids = {b.id for sec in feeds.discover_feed('Free') for b in sec['books']}
        self.assertNotIn(story.pk, ids)

    def test_chief_editor_workspace(self):
        from apps.editorial.models import AuthorAppeal, ContractApplication, ContractTemplate
        from apps.wallet.models import PayoutMethod, PayoutMethodChange
        from apps.wallet.services import save_payout_method
        pages = ['/editorial/contracts/', '/editorial/contracts/?tab=sent', '/editorial/contracts/?tab=template',
                 '/editorial/publishing/', '/editorial/publishing/?tab=live', '/editorial/payment-changes/',
                 '/editorial/duplicate-accounts/', '/editorial/ip-monitoring/?q=1', '/editorial/complaints/',
                 '/editorial/complaints/?tab=appeals', '/editorial/discovery-intelligence/', '/editorial/restore/']
        self.as_role('se')
        for url in pages:
            self.assertEqual(self.client.get(url).status_code, 403, url)  # Chief Editor only
        self.as_role('ce')
        self.get_ok(*pages)
        # Contract template: CE edits it (new version); authors see it when signing.
        self.client.post('/editorial/contracts/?tab=template', {'action': 'template',
                                                               'body': 'NEW TERMS for {book_title} by {author_name}. ' * 3})
        self.assertEqual(ContractTemplate.current().version, 2)
        # CE sends a contract straight from review (helping an editor).
        story = Story.objects.filter(is_signed=False).first()
        story.applications.all().delete()
        app = ContractApplication.objects.create(story=story)
        self.client.post('/editorial/contracts/', {'action': 'send', 'application': app.pk, 'contract_type': 'non_exclusive'})
        app.refresh_from_db()
        self.assertEqual(app.status, 'contract_sent')
        self.client.force_login(story.author)
        self.assertContains(self.client.get(f'/author/stories/{story.pk}/signing/'), f'NEW TERMS for {story.display_title}')
        self.client.post(f'/author/stories/{story.pk}/signing/', {'action': 'sign', 'agree': '1',
                                                                 'signature_name': app.signer_name})
        self.as_role('ce')
        self.client.post('/editorial/contracts/', {'action': 'countersign', 'application': app.pk})
        story.refresh_from_db()
        self.assertTrue(story.is_signed)
        self.assertFalse(story.in_app)  # signed books wait for the CE
        self.assertFalse(Story.objects.visible_in_app().filter(pk=story.pk).exists())
        # App Publishing Control.
        self.as_role('ce')
        self.assertContains(self.client.get(f'/editorial/publishing/?book={story.pk}'), story.display_title)
        self.client.post('/editorial/publishing/', {'story': story.pk, 'action': 'publish'})
        story.refresh_from_db()
        self.assertTrue(story.in_app)
        # Payment details: first save is direct; a change waits for the CE.
        author = story.author
        PayoutMethod.objects.filter(author=author).delete()
        details = {'method': 'paypal', 'account_name': 'Ada', 'account_detail': 'ada@x.com'}
        self.assertEqual(save_payout_method(author, details), 'saved')
        self.assertEqual(save_payout_method(author, {**details, 'account_detail': 'new@x.com'}), 'pending')
        self.assertEqual(PayoutMethod.objects.get(author=author).account_detail, 'ada@x.com')
        change = PayoutMethodChange.objects.get(author=author, status='pending')
        self.assertContains(self.client.get(f'/editorial/payment-changes/?id={change.pk}'), 'new@x.com')
        self.client.post('/editorial/payment-changes/', {'change': change.pk, 'action': 'approve'})
        self.assertEqual(PayoutMethod.objects.get(author=author).account_detail, 'new@x.com')
        # Appeals: the author appeals, the CE decides.
        self.client.force_login(author)
        self.client.post('/author/appeal/', {'subject': 'Rejection', 'message': 'Please look at my book again, thanks.'})
        appeal = AuthorAppeal.objects.get(author=author)
        self.as_role('ce')
        self.client.post('/editorial/complaints/?tab=appeals', {'appeal': appeal.pk, 'action': 'uphold', 'response': 'OK'})
        appeal.refresh_from_db()
        self.assertEqual(appeal.status, 'upheld')
        # Restore Centre brings a removed book back.
        Story.objects.filter(pk=story.pk).update(is_removed=True)
        self.client.post('/editorial/restore/', {'kind': 'book', 'id': story.pk})
        story.refresh_from_db()
        self.assertFalse(story.is_removed)

    def test_banner_builder_design_opens_its_book(self):
        import json
        from apps.marketing.models import Banner
        self.as_role('marketing')
        story = Story.objects.visible_in_app().first()
        self.assertContains(self.client.get('/marketing/promotions/new/?kind=popups'), 'Banner builder')
        design = {'bg': {'type': 'gradient', 'c1': '#7A1F33', 'c2': '#2B1E20', 'overlay': 10},
                  'cover': {'show': True, 'w': 46, 'x': 50, 'y': 34},
                  'headline': {'color': '#FFFFFF', 'size': 22, 'weight': 700, 'font': 'serif', 'align': 'center', 'x': 50, 'y': 66},
                  'body': {'color': '#EEEEEE', 'size': 13, 'weight': 400, 'font': 'sans', 'align': 'center', 'x': 50, 'y': 76},
                  'button': {'text': 'Read Now', 'bg': '#B8242F', 'color': '#FFFFFF', 'style': 'pill', 'size': 15, 'x': 50, 'y': 88}}
        base = {'title': 'Moon Goddess granted me the King', 'subtitle': 'My Royal Mate', 'color_index': 0,
                'placement': 'popup', 'audience': 'all', 'condition': 'open', 'order': 0,
                'starts_at': '2026-01-01T10:00', 'is_active': 'on', 'design': json.dumps(design)}
        # A designed promotion must open a book.
        self.client.post('/marketing/promotions/new/?kind=popups', {**base, 'target': 'url', 'url': 'https://x.com'})
        self.assertFalse(Banner.objects.filter(title=base['title']).exists())
        self.client.post('/marketing/promotions/new/?kind=popups', {**base, 'target': 'story', 'story': story.pk})
        b = Banner.objects.get(title=base['title'])
        self.assertEqual(b.design['button']['text'], 'Read Now')
        row = next(r for r in APIClient().get('/api/banners/?placement=popup').json() if r['id'] == b.pk)
        self.assertEqual((row['design']['headline']['font'], row['story_id'], row['target']), ('serif', story.pk, 'story'))
        self.assertIn('cover_url', row)
        # A plain banner (builder off) still saves with no design.
        self.client.post(f'/marketing/promotions/{b.pk}/', {**base, 'design': '', 'target': 'story', 'story': story.pk})
        b.refresh_from_db()
        self.assertEqual(b.design, {})

    def test_banner_builder_design(self):
        import json
        from rest_framework.test import APIClient as Api
        from apps.marketing.models import Banner
        self.as_role('marketing')
        story = Story.objects.visible_in_app().first()
        self.assertContains(self.client.get('/marketing/promotions/new/?kind=popups'), 'Banner builder')
        design = {'bg': {'type': 'gradient', 'c1': '#7A1F33', 'c2': '#2B1E20', 'overlay': 10},
                  'cover': {'show': True, 'w': 46, 'x': 50, 'y': 34},
                  'headline': {'color': '#FFFFFF', 'size': 22, 'x': 50, 'y': 66},
                  'button': {'text': 'Read Now', 'bg': '#B8242F', 'x': 50, 'y': 88}}
        base = {'title': 'Moon Goddess granted me the King', 'color_index': 0, 'placement': 'popup', 'audience': 'all',
                'condition': 'open', 'order': 0, 'starts_at': '2026-01-01T10:00', 'is_active': 'on',
                'design': json.dumps(design)}
        # A designed promotion must open a book.
        self.client.post('/marketing/promotions/new/?kind=popups', {**base, 'target': 'store'})
        self.assertFalse(Banner.objects.filter(title=base['title']).exists())
        self.client.post('/marketing/promotions/new/?kind=popups', {**base, 'target': 'story', 'story': story.pk})
        b = Banner.objects.get(title=base['title'])
        self.assertEqual(b.design['button']['text'], 'Read Now')
        row = next(r for r in Api().get('/api/banners/?placement=popup').json() if r['id'] == b.pk)
        self.assertEqual((row['design']['cover']['w'], row['story_id']), (46, story.pk))
        self.assertIn('cover_url', row)

    def test_signed_out_visitors_are_sent_to_login(self):
        self.client.logout()
        for url in ('/author/', '/author/income/', '/author/income/profit_share/', '/author/income/withdraw/',
                    '/author/income/withdrawals/', '/author/appeal/', '/finance/', '/finance/income/',
                    '/marketing/', '/editorial/', '/editorial/contracts/'):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 302, url)
            self.assertIn('/login/', r.url, url)

    def test_rejected_before_flag_same_book_only(self):
        from datetime import timedelta as td
        from apps.editorial import services as editorial
        from apps.editorial.history import submit
        from apps.editorial.models import ContractApplication
        se = User.objects.get(email='se@bonovela.app')
        author = User.objects.create_user(email='flagme@x.com', username='flagme', password=PASSWORD,
                                          role=User.ROLE_AUTHOR)
        genre = Genre.objects.first()
        book = Story.objects.create(author=author, title='The Wolf Queen', genre=genre, status=Story.STATUS_ONGOING)
        other = Story.objects.create(author=author, title='Desert Rain Diaries', genre=genre, status=Story.STATUS_ONGOING)
        Chapter.objects.create(story=book, number=1, content='moonlight pack alpha howl ' * 300, status='published')
        Chapter.objects.create(story=other, number=1, content='camel sand oasis market trader ' * 300, status='published')
        # Rejected twice; the third application of the same book is flagged.
        for _ in range(2):
            app = submit(book)
            editorial.se_decide(app, se, 'reject')
            ContractApplication.objects.filter(pk=app.pk).update(rejected_at=timezone.now() - td(days=2))
        third = submit(book)
        self.assertEqual(third.prior_flag, ContractApplication.FLAG_REJECTED)
        self.assertEqual(sum(1 for m in third.prior_matches if m['reasons'][0]['kind'] == 'same_book'), 2)
        # A different book from the same author is not "rejected before".
        new = submit(other)
        self.assertEqual(new.prior_flag, '')
        # A local proxy IP never counts as shared.
        from apps.editorial.history import _public
        self.assertFalse(_public('127.0.0.1'))
        self.assertTrue(_public('102.89.34.17'))

    def test_ids_are_searchable_everywhere(self):
        from rest_framework.test import APIClient as Api
        reader = User.objects.get(email='reader@bonovela.app')
        rd = f'RD-{reader.public_id}'
        self.as_role('finance')
        for q in (rd, rd.lower(), reader.public_id, reader.public_id.lower(), reader.email):
            self.assertContains(self.client.get(f'/finance/readers/?q={q}'), reader.email, msg_prefix=q)
        self.assertContains(self.client.get(f'/finance/search/?q={rd}'), reader.email)
        self.as_role('marketing')
        self.assertContains(self.client.get(f'/marketing/readers/?q={rd}'), rd)
        story = Story.objects.visible_in_app().first()
        self.as_role('ce')
        found = self.client.get(f'/editorial/authors/?q=AUT-{story.author.public_id}').context['authors']
        self.assertEqual([a.pk for a in found], [story.author_id])
        self.assertContains(self.client.get(f'/editorial/authors/?q=AUT-{story.author.public_id}'), f'AUT-{story.author.public_id}')
        self.assertContains(self.client.get(f'/editorial/authors/{story.author_id}/'), f'AUT-{story.author.public_id}')
        self.as_role('admin')
        for q in (rd, f'AUT-{story.author.public_id}'):
            self.assertContains(self.client.get(f'/admin-panel/users/?q={q}'), q, msg_prefix=q)
        self.as_role('ce')
        api = Api()
        api.force_authenticate(reader)
        me = api.get('/api/auth/me/').json()
        self.assertEqual(me['reader_id'], rd)
        ids = [b['id'] for b in api.get(f'/api/books/?q=AUT-{story.author.public_id}').json()['results']]
        self.assertIn(story.pk, ids)
        ids = [b['id'] for b in api.get(f'/api/books/?q={story.book_code}').json()['results']]
        self.assertEqual(ids, [story.pk])



def _prose(seed, words=700):
    """Distinct readable text: every seed gives different sentences."""
    import random
    rng = random.Random(seed)
    vocab = ('river lantern harbour quiet market silver letter promise winter garden window stranger '
             'morning violin shadow orchard tide ribbon candle station whisper bridge meadow sparrow ember '
             'velvet compass thunder lagoon marble saffron willow beacon').split()
    return ' '.join(rng.choice(vocab) + ('.' if i % 12 == 11 else '') for i in range(words))


class AuthorCorrectionsTests(TestCase):
    """Author home/profile, Content Integrity, returning applicants, signed-book edits."""

    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=2, verbosity=0)

    def setUp(self):
        from apps.editorial import similarity
        similarity.refresh_index()

    def new_author(self, email, pen):
        u = User.objects.create_user(username=email, email=email, password=PASSWORD, role=User.ROLE_AUTHOR,
                                     pen_name=pen, email_verified=True)
        return u

    def book(self, author, title, chapters=8, seed=0, short=False):
        genre = Genre.objects.filter(is_active=True).first()
        s = Story.objects.create(author=author, title=title, synopsis=' '.join(['word'] * 60), cover_index=1,
                                 audience='female', content_rating='16+', genre=genre, is_short=short,
                                 status=Story.STATUS_ONGOING)
        s.tags.set(Tag.objects.all()[:1])
        for n in range(1, chapters + 1):
            Chapter.objects.create(story=s, number=n, content=_prose(f'{seed}-{n}'), status=Chapter.STATUS_PUBLISHED,
                                   published_at=timezone.now() - timedelta(days=30 - n))
        return s

    def test_author_home_profile_and_unique_ids(self):
        a = self.new_author('home@x.com', 'Dianna')
        b = self.new_author('home2@x.com', 'Reina')
        r = self.client.post('/login/', {'username': 'home@x.com', 'password': PASSWORD})
        self.assertRedirects(r, '/', fetch_redirect_response=False)  # signing in lands on the home page
        self.assertContains(self.client.get('/author/'), 'My profile')
        r = self.client.get('/author/home/')
        for text in ('Welcome back, Dianna!', f'ID AUT-{a.public_id}', 'My Stories', 'Create new Story', 'My Income',
                     'Withdrawal History'):
            self.assertContains(r, text)
        self.assertNotContains(r, 'Special Offers')
        # Random, unique and not the account number, so IDs can't be guessed.
        self.assertNotEqual(a.public_id, b.public_id)
        self.assertRegex(a.public_id, r'^[23456789ABCDEFGHJKMNPQRSTUVWXYZ]{8}$')
        self.assertNotIn(str(a.pk), a.public_id)
        from apps.users.ids import find
        self.assertIsNone(find(f'AUT-{a.pk}'))  # the old number-based IDs no longer work
        self.assertEqual(find(f'aut-{a.public_id.lower()}'), a)
        # Email and Author ID can't be changed from the profile.
        self.client.post('/author/profile/', {'pen_name': 'Dianna R', 'about': 'Hi', 'email': 'new@x.com'})
        a.refresh_from_db()
        self.assertEqual((a.pen_name, a.email), ('Dianna R', 'home@x.com'))
        self.assertContains(self.client.get('/author/'), 'New Story')

    def test_duplicate_chapter_is_not_published(self):
        a = self.new_author('dup@x.com', 'Dup')
        s = self.book(a, 'Dup Book', chapters=2, seed='dup')
        first = s.chapters.get(number=1)
        copy = Chapter.objects.create(story=s, number=3, content=first.content)
        self.client.force_login(a)
        self.client.post(f'/author/stories/{s.pk}/chapters/{copy.pk}/publish/')
        copy.refresh_from_db()
        self.assertEqual(copy.status, Chapter.STATUS_DRAFT)
        self.assertEqual((copy.integrity['kind'], copy.integrity['source']['chapter_number']), ('duplicate', 1))
        r = self.client.get(f'/author/stories/{s.pk}/chapters/')
        self.assertContains(r, 'Duplicate content: Chapter 3 was not published')
        self.assertContains(r, 'Correction required')
        # Rewritten as new writing, it publishes and the flag clears.
        copy.content = _prose('fresh')
        copy.save()
        self.client.post(f'/author/stories/{s.pk}/chapters/{copy.pk}/publish/')
        copy.refresh_from_db()
        self.assertEqual((copy.status, copy.integrity), (Chapter.STATUS_PUBLISHED, {}))
        # The app gets the full report.
        dup = Chapter.objects.create(story=s, number=4, content=first.content)
        api = APIClient()
        api.force_authenticate(a)
        r = api.post(f'/api/author/stories/{s.pk}/chapters/{dup.pk}/publish/')
        self.assertEqual((r.status_code, r.data['code']), (400, 'duplicate'))
        self.assertTrue(r.data['duplicate']['passage'])

    def test_originality_scan_blocks_copied_book(self):
        from apps.editorial import similarity
        original = self.book(self.new_author('orig@x.com', 'Orig'), 'The Original', seed='orig')
        thief = self.new_author('copy@x.com', 'Copy')
        copied = self.book(thief, 'The Copy', seed='copy')
        ch = copied.chapters.get(number=2)
        ch.content, ch.published_at = original.chapters.get(number=5).content, timezone.now()
        ch.save()
        similarity.refresh_index()
        self.client.force_login(thief)
        r = self.client.get(f'/author/stories/{copied.pk}/signing/')
        self.assertContains(r, 'Originality screening failed')
        self.assertContains(r, '&#x201c;The Original&#x201d;, Chapter 5')
        self.assertRedirects(self.client.get(f'/author/stories/{copied.pk}/contract/'),
                             f'/author/stories/{copied.pk}/signing/')
        api = APIClient()
        api.force_authenticate(thief)
        self.assertFalse(api.get(f'/api/author/stories/{copied.pk}/originality/').data['passed'])
        # The original author isn't blocked by the copy.
        self.client.force_login(original.author)
        self.assertContains(self.client.get(f'/author/stories/{original.pk}/signing/'), 'Originality screening passed')

    def test_one_permanent_editor_per_desk(self):
        from apps.editorial import services as editorial
        from apps.editorial.forms import editors_for
        from apps.editorial.testdata import application_data
        a = self.new_author('desk@x.com', 'Desk')
        api = APIClient()
        api.force_authenticate(a)
        long1, short1 = self.book(a, 'Long One', seed='d1'), self.book(a, 'Short One', seed='d2', short=True)
        novels, shorts = editors_for(long1).first(), editors_for(short1).first()
        self.assertEqual((novels.desk, shorts.desk), (User.DESK_NOVELS, User.DESK_SHORTS))

        def apply(story, data):
            r = api.post(f'/api/author/stories/{story.pk}/application/', data, format='multipart')
            self.assertEqual(r.status_code, 201, r.data)
            app = ContractApplication.objects.get(story=story)
            editorial.se_decide(app, app.chosen_editor, 'reject')  # frees the author to apply again
            return app

        book_only = {'signed_elsewhere': 'no', 'character_details': 'Bea, 30.', 'outline': 'Bea bakes.',
                     'confirm': 'on'}
        self.assertEqual(apply(long1, application_data(novels, signed_elsewhere='no')).chosen_editor, novels)
        # First short story: the long-story editor doesn't carry over; the author picks a Short Stories editor.
        profile = api.get(f'/api/author/stories/{short1.pk}/application-profile/').data
        self.assertIsNone(profile['editor'])
        self.assertEqual({e['id'] for e in profile['editors']}, set(editors_for(short1).values_list('pk', flat=True)))
        self.client.force_login(a)
        self.assertContains(self.client.get(f'/author/stories/{short1.pk}/contract/'), 'name="chosen_editor"')
        self.assertEqual(apply(short1, {**book_only, 'chosen_editor': shorts.pk}).chosen_editor, shorts)
        # From then on each kind of book goes to the editor chosen for it.
        short2, long2 = self.book(a, 'Short Two', seed='d3', short=True), self.book(a, 'Long Two', seed='d4')
        self.assertEqual(api.get(f'/api/author/stories/{short2.pk}/application-profile/').data['editor']['id'],
                         shorts.pk)
        self.assertContains(self.client.get(f'/author/stories/{long2.pk}/contract/'), 'your Long Story editor')
        self.assertEqual(apply(short2, book_only).chosen_editor, shorts)
        self.assertEqual(apply(long2, book_only).chosen_editor, novels)

    def test_returning_author_keeps_details_and_editor(self):
        from apps.editorial.forms import editors_for
        from apps.editorial.testdata import application_data
        a = self.new_author('ret@x.com', 'Ret')
        first = self.book(a, 'First Book', seed='r1')
        editor = editors_for(first).first()
        api = APIClient()
        api.force_authenticate(a)
        r = api.post(f'/api/author/stories/{first.pk}/application/',
                     application_data(editor, signed_elsewhere='yes', previous_book_link=''), format='multipart')
        self.assertEqual(r.status_code, 400)
        self.assertIn('previous_book_link', r.data['errors'])
        r = api.post(f'/api/author/stories/{first.pk}/application/', application_data(editor, signed_elsewhere='no'),
                     format='multipart')
        self.assertEqual(r.status_code, 201, r.data)
        first_app = ContractApplication.objects.get(story=first)
        from apps.editorial import services as editorial
        editorial.se_decide(first_app, editor, 'reject')
        # A second book: only the book information is asked for.
        second = self.book(a, 'Second Book', seed='r2')
        profile = api.get(f'/api/author/stories/{second.pk}/application-profile/').data
        self.assertEqual((profile['saved']['first_name'], profile['editor']['id']), ('Ada', editor.pk))
        r = api.post(f'/api/author/stories/{second.pk}/application/', {
            'signed_elsewhere': 'yes', 'previous_book_link': 'https://example.com/book/1',
            'chosen_editor': editors_for(second).last().pk,  # ignored: the editor is permanent
            'character_details': 'Bea, 30.', 'outline': 'Bea opens a bakery.', 'confirm': 'on'}, format='multipart')
        self.assertEqual(r.status_code, 201, r.data)
        app = ContractApplication.objects.get(story=second)
        self.assertEqual((app.legal_name, app.phone, app.chosen_editor, app.signed_elsewhere),
                         (first_app.legal_name, first_app.phone, editor, True))
        self.assertEqual(app.id_front.name, first_app.id_front.name)
        self.client.force_login(a)
        third = self.book(a, 'Third Book', seed='r3')
        r = self.client.get(f'/author/stories/{third.pk}/contract/')
        self.assertContains(r, 'Your personal information was saved with your first application')
        self.assertContains(r, 'assigned to you permanently')
        self.assertNotContains(r, 'name="first_name"')
        self.assertContains(r, 'Has this book been signed on another platform?')

    def test_signed_book_edits_wait_for_the_senior_editor(self):
        a = self.new_author('signed@x.com', 'Signed')
        s = self.book(a, 'Signed Book', seed='sg')
        se = User.objects.filter(role=User.ROLE_SE).first()
        Story.objects.filter(pk=s.pk).update(is_signed=True, signed_at=timezone.now(), editor=se)
        s.refresh_from_db()
        self.assertFalse(s.can_delete)
        self.client.force_login(a)
        data = {'novel_type': s.novel_type, 'is_short': '0', 'genre': s.genre_id,
                'tags': list(s.tags.values_list('pk', flat=True)), 'synopsis': ' '.join(['changed'] * 60)}
        self.client.post(f'/author/stories/{s.pk}/info/?step=2', data)
        s.refresh_from_db()
        self.assertNotIn('changed', s.synopsis)  # unchanged until approved
        rev = s.revisions.get(status='pending')
        self.assertEqual(list(rev.data), ['synopsis'])
        api = APIClient()
        api.force_authenticate(a)
        r = api.patch(f'/api/author/stories/{s.pk}/', {'title': 'New Title'}, format='json')
        self.assertEqual((r.status_code, r.data['pending_review']), (202, True))
        rev.refresh_from_db()
        self.assertEqual(set(rev.data), {'synopsis', 'title'})  # merged into one review
        self.client.force_login(se)
        self.assertContains(self.client.get('/editorial/chapter-edits/?kind=book'), 'New Title')
        self.client.post('/editorial/chapter-edits/?kind=book', {'revision': rev.pk, 'action': 'approve'})
        s.refresh_from_db()
        self.assertEqual(s.title, 'New Title')
        self.assertIn('changed', s.synopsis)

    def test_signed_chapter_edit_goes_to_review_only_when_released(self):
        from apps.catalog.models import ChapterRevision
        a = self.new_author('edits@x.com', 'Edits')
        s = self.book(a, 'Edited Book', seed='ed')
        se = User.objects.filter(role=User.ROLE_SE).first()
        Story.objects.filter(pk=s.pk).update(is_signed=True, signed_at=timezone.now(), editor=se)
        ch = s.chapters.get(number=3)
        url = f'/author/stories/{s.pk}/chapters/{ch.pk}/'
        self.client.force_login(a)
        # Open and leave without changing anything: nothing is created.
        self.client.post(url, {'title': ch.title, 'content': ch.content, 'action': 'save'})
        self.assertFalse(ChapterRevision.objects.filter(chapter=ch).exists())
        self.assertNotContains(self.client.get(f'/author/stories/{s.pk}/chapters/?tab=published'), 'Edit in review')
        # A real change, then Save & Exit: kept unsent, the editor sees nothing.
        changed = ch.content + ' A new closing line.'
        self.client.post(url, {'title': ch.title, 'content': changed, 'action': 'save'})
        rev = ChapterRevision.objects.get(chapter=ch)
        self.assertEqual(rev.status, 'draft')
        page = self.client.get(f'/author/stories/{s.pk}/chapters/?tab=published')
        self.assertContains(page, 'Edit not sent')
        self.assertNotContains(page, 'Edit in review')
        self.assertContains(self.client.get(url), 'A new closing line.')  # the edit continues
        ch.refresh_from_db()
        self.assertNotIn('A new closing line.', ch.content)  # live text unchanged
        self.client.force_login(se)
        self.assertNotContains(self.client.get('/editorial/chapter-edits/'), 'Edited Book')
        # Release sends it.
        self.client.force_login(a)
        self.client.post(url, {'title': ch.title, 'content': changed, 'action': 'release'})
        rev.refresh_from_db()
        self.assertEqual(rev.status, 'pending')
        self.assertContains(self.client.get(f'/author/stories/{s.pk}/chapters/?tab=published'), 'Edit in review')
        self.client.force_login(se)
        self.assertContains(self.client.get('/editorial/chapter-edits/'), 'Edited Book')
        # The app: unchanged saves create nothing; only submit_for_review sends.
        other = s.chapters.get(number=4)
        api = APIClient()
        api.force_authenticate(a)
        path = f'/api/author/stories/{s.pk}/chapters/{other.pk}/'
        api.patch(path, {'title': other.title, 'content': other.content}, format='json')
        self.assertFalse(ChapterRevision.objects.filter(chapter=other).exists())
        r = api.patch(path, {'content': other.content + ' More.'}, format='json')
        self.assertEqual((r.status_code, r.data['edit']['status']), (200, 'draft'))
        r = api.patch(path, {'content': other.content + ' More.', 'submit_for_review': True}, format='json')
        self.assertEqual((r.status_code, r.data['edit']['status']), (202, 'pending'))


class SignupTests(TestCase):
    def test_signup_creates_reader_and_sends_activation(self):
        from django.core import mail
        login = self.client.get('/login/')
        self.assertContains(login, '/signup/')
        self.assertNotContains(login, 'Author Center \u00b7 Editorial \u00b7 Admin')
        self.assertContains(login, 'Show password')  # the eye toggle on password fields
        self.assertContains(self.client.get('/signup/'), 'Show password')
        form = {'first_name': 'Ada', 'last_name': 'Okafor', 'pen_name': 'Moon Quill', 'email': 'Ada@Example.com',
                'password': 'Quill_2026x', 'password2': 'Quill_2026x', 'agree': '1'}
        for url in ('/terms/', '/privacy/'):
            self.assertEqual(self.client.get(url).status_code, 200, url)
        self.assertContains(self.client.post('/signup/', {**form, 'agree': ''}), 'Please accept the Terms')
        r = self.client.post('/signup/', {**form, 'password2': 'other123'})
        self.assertContains(r, 'The passwords do not match.')
        self.assertContains(self.client.post('/signup/', {**form, 'password': 'short', 'password2': 'short'}),
                            '6\u201318 characters')
        r = self.client.post('/signup/', form)
        self.assertContains(r, 'Check your email')
        user = User.objects.get(email='ada@example.com')
        self.assertEqual((user.get_full_name(), user.pen_name, user.role), ('Ada Okafor', 'Moon Quill', 'reader'))
        self.assertEqual(len(mail.outbox), 1)
        self.assertContains(self.client.post('/signup/', form), 'already signed up')


class LogoutTests(TestCase):
    def test_every_area_offers_logout_on_mobile(self):
        pages = {User.ROLE_AUTHOR: '/author/', User.ROLE_SE: '/editorial/', User.ROLE_CE: '/editorial/'}
        for role, url in pages.items():
            user = User.objects.create_user(email=f'{role}@example.com', password='Quill_2026x', role=role,
                                            email_verified=True)
            self.client.force_login(user)
            html = self.client.get(url, follow=True).content.decode()
            # Desktop sidebar, mobile account menu and the More sheet.
            self.assertGreaterEqual(html.count('action="/logout/"'), 3, role)
            self.client.post('/logout/')
            self.assertEqual(self.client.get(url).status_code, 302, role)  # signed out


class AdminEditUserTests(TestCase):
    def test_admin_edits_names_pen_name_and_email(self):
        admin = User.objects.create_user(email='boss@example.com', password='Quill_2026x', role=User.ROLE_ADMIN)
        author = User.objects.create_user(email='ada@example.com', password='Quill_2026x', role=User.ROLE_AUTHOR,
                                          pen_name='Old Pen', email_verified=True)
        User.objects.create_user(email='taken@example.com', password='Quill_2026x')
        url = f'/admin-panel/users/{author.pk}/'
        form = {'action': 'edit', 'first_name': 'Ada', 'last_name': ' Okafor ', 'pen_name': 'Moon  Quill',
                'email': 'ada@example.com', 'about': 'Writes romance.'}
        self.client.force_login(author)
        self.assertEqual(self.client.post(url, form).status_code, 403)  # admins only
        self.client.force_login(admin)
        self.assertContains(self.client.get('/admin-panel/users/'), 'data-edit-user')
        self.client.post(url, form)
        author.refresh_from_db()
        self.assertEqual((author.get_full_name(), author.pen_name, author.about, author.email_verified),
                         ('Ada Okafor', 'Moon Quill', 'Writes romance.', True))
        self.client.post(url, {**form, 'email': 'TAKEN@example.com'})
        self.client.post(url, {**form, 'pen_name': ''})
        author.refresh_from_db()
        self.assertEqual((author.email, author.pen_name), ('ada@example.com', 'Moon Quill'))  # both refused
        self.client.post(url, {**form, 'email': 'New@Example.com'})
        author.refresh_from_db()
        self.assertEqual((author.email, author.email_verified), ('new@example.com', False))
