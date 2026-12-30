"""Public website: shareable book page and free-chapter reader."""

from django.conf import settings
from django.core.management import call_command
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.catalog.models import Story
from apps.engagement.models import Review, ReviewReply
from apps.users.models import User
from apps.wallet.models import Gift, GiftItem

FEW = override_settings(BONOVELA={**settings.BONOVELA, 'MIN_LIVE_CHAPTERS': 1})


@FEW
class PublicBookTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=4, episodes=1, verbosity=0)

    def setUp(self):
        self.story = Story.objects.visible_in_app().filter(is_short=False).first()
        Story.objects.filter(pk=self.story.pk).update(paid_from_chapter=3)
        self.story.refresh_from_db()

    def test_book_page_reader_comments_gift_and_share(self):
        url = f'/book/{self.story.slug}/'
        page = self.client.get(url)
        for text in (self.story.display_title, 'Read Now', 'Synopsis', "I&#x27;ve found my next favourite read!",
                     f'bonovela.com/book/{self.story.slug}', 'var(--lp)'):
            self.assertContains(page, text)
        # Free chapters read on the web with Previous/Next; the first paid one asks for the app.
        ch1 = self.client.get(f'{url}1/')
        self.assertContains(ch1, 'Next Chapter')
        self.assertContains(ch1, f'href="/book/{self.story.slug}/2/"')
        ch2 = self.client.get(f'{url}2/')
        self.assertContains(ch2, "You've read all the free chapters!")
        self.assertContains(ch2, 'Continue to Chapter 3')
        paid = self.story.chapters.get(number=3)  # a full-length paid chapter (600-2,000 words) has a price
        paid.content = ' '.join(['word'] * 800)
        paid.save()
        ch3 = self.client.get(f'{url}3/')
        self.assertContains(ch3, 'Unlock this chapter for')
        self.assertContains(ch3, 'Sign in to unlock')
        self.assertNotContains(ch3, self.story.chapters.get(number=3).content[:60])
        # Readers unlock paid chapters with their coins right here, like in the app.
        from apps.wallet.models import ChapterUnlock, Wallet
        buyer = User.objects.create_user(email='buyer@example.com', password='Quill_2026x', email_verified=True)
        self.client.force_login(buyer)
        Wallet.objects.get_or_create(user=buyer)
        self.assertContains(self.client.get(f'{url}3/'), 'Top up')
        r = self.client.post(f'{url}3/', {'action': 'unlock'}, follow=True)
        self.assertContains(r, 'more coins')
        price = self.story.chapters.get(number=3).price
        Wallet.objects.filter(user=buyer).update(coins=price + 5)
        r = self.client.post(f'{url}3/', {'action': 'unlock'}, follow=True)
        self.assertContains(r, 'Chapter 3 unlocked')
        self.assertFalse(r.context['locked'])
        self.client.post(f'{url}3/', {'action': 'unlock'})  # a second press doesn't charge again
        self.assertEqual(Wallet.objects.get(user=buyer).coins, 5)
        self.assertEqual(ChapterUnlock.objects.filter(user=buyer, chapter__story=self.story).count(), 1)
        self.client.logout()
        # Share: no message printed on the page, just the buttons.
        self.assertNotContains(self.client.get(url), 'id="shareText"')
        # Commenting needs an account.
        r = self.client.post(f'{url}1/', {'text': 'Love it'})
        self.assertEqual(r['Location'], '/login/?next=' + f'{url}1/#comments'.replace('/', '%2F').replace('#', '%23'))
        reader = User.objects.create_user(email='rd@example.com', password='Quill_2026x', email_verified=True)
        self.client.force_login(reader)
        self.client.post(f'{url}1/', {'text': 'Love it', 'stars': '4'})
        review = Review.objects.get(user=reader)
        self.assertEqual((review.chapter.number, review.stars), (1, 4))
        self.client.post(f'{url}1/', {'text': 'Same!', 'reply_to': review.pk})
        self.assertTrue(ReviewReply.objects.filter(review=review, text='Same!').exists())
        self.assertContains(self.client.get(f'{url}1/'), 'Same!')
        # Gift to the author with coins.
        item = GiftItem.objects.order_by('price').first() or GiftItem.objects.create(name='Rose', emoji='\U0001f339', price=10,
                                                                                     votes=1)
        r = self.client.post(f'{url}1/', {'action': 'gift', 'item': item.pk}, follow=True)
        self.assertContains(r, f'You need {item.price} coins')  # new accounts start with no coins
        reader.wallet.coins = 10_000
        reader.wallet.save()
        self.client.post(f'{url}1/', {'action': 'gift', 'item': item.pk})
        self.assertTrue(Gift.objects.filter(sender=reader, story=self.story).exists())
        # Unknown book -> 404; the API gives the app the share link.
        self.assertEqual(self.client.get('/book/no-such-book/').status_code, 404)
        data = APIClient().get(f'/api/books/{self.story.pk}/').data
        self.assertTrue(data['share_url'].endswith(f'/book/{self.story.slug}/'))


@FEW
class PublicSiteTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=3, episodes=1, verbosity=0)

    def test_home_browse_rankings_and_protected_reader(self):
        # The home page mirrors the app's Discover: same tabs, same shelves in the same order.
        page = self.client.get('/')
        self.assertEqual(page.status_code, 200)
        for text in ('?tab=Hot', '?tab=Free', '?tab=New', '?tab=Werewolf', '?tab=Romance', '?tab=Mafia', '?tab=Short',
                     'id="endless"', '/browse/', '/rankings/', '/signup/', '/terms/', '/writers/'):
            self.assertContains(page, text)
        for tab in ('Hot', 'Free', 'New', 'Werewolf', 'Romance', 'Mafia', 'Short'):
            r = self.client.get('/', {'tab': tab})
            self.assertEqual(r.status_code, 200)
            if tab != 'Short':
                app = [x['title'] for x in APIClient().get('/api/books/discover/', {'tab': tab}).data if x['books']]
                self.assertEqual([x['title'] for x in r.context['sections']], app)
        top = Story.objects.visible_in_app().filter(is_short=False).exclude(slug='').order_by('-views').first()
        self.assertContains(page, f'/book/{top.slug}/')
        more = self.client.get('/discover/section/', {'tab': 'Hot', 'i': 0})
        self.assertEqual(more.status_code, 200)
        self.assertEqual(self.client.get('/discover/section/', {'tab': 'Hot', 'i': 99}).status_code, 404)
        self.assertContains(self.client.get('/writers/'), 'Write on Bonovela')
        # Browse & search.
        found = self.client.get('/browse/', {'q': top.title[:8]})
        self.assertContains(found, f'/book/{top.slug}/')
        self.assertContains(self.client.get('/browse/?kind=shorts'), 'Short Stories')
        # Rankings, numbered.
        ranks = self.client.get('/rankings/?type=bestsellers')
        self.assertContains(ranks, 'Rankings')
        self.assertContains(ranks, 'class="n top"')
        # The reader can't select, copy or print chapters and carries a watermark.
        chapter = self.client.get(f'/book/{top.slug}/1/')
        for text in ('class="protected"', 'user-select: none', "'copy', 'cut', 'contextmenu'", '>bonovela.com<'):
            self.assertContains(chapter, text)
        # The watermark says who is reading: a visitor code when signed out, the Reader ID when signed in.
        self.assertRegex(chapter.context['watermark'], r'^V-[0-9A-F]{6} \d{2} \w{3} \d{4}$')
        self.client.force_login(User.objects.get(email='reader@bonovela.app'))
        self.assertTrue(self.client.get(f'/book/{top.slug}/1/').context['watermark'].startswith('RD-'))
        self.client.logout()
        # Authors get the home page too; staff still go to their dashboards.
        self.client.force_login(top.author)
        self.assertEqual(self.client.get('/').status_code, 200)
        self.client.force_login(User.objects.get(email='ce@bonovela.app'))
        self.assertEqual(self.client.get('/').status_code, 302)


@FEW
class ReaderWebTests(TestCase):
    """Readers have their app profile on the website too."""

    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=3, episodes=1, verbosity=0)

    def test_reader_home_profile_library_progress_and_unlocked_chapters(self):
        from apps.engagement.models import InboxMessage, LibraryEntry, ReadingProgress
        from apps.wallet.models import ChapterUnlock
        reader = User.objects.get(email='reader@bonovela.app')
        self.client.force_login(reader)
        home = self.client.get('/')  # readers get Discover, not the Author dashboard
        self.assertEqual(home.status_code, 200)
        self.assertContains(home, 'id="endless"')
        self.assertContains(home, '/me/')
        story = Story.objects.visible_in_app().filter(is_short=False).exclude(slug='').first()
        LibraryEntry.objects.filter(user=reader, story=story).delete()
        self.client.post(f'/book/{story.slug}/shelf/')
        self.assertTrue(LibraryEntry.objects.filter(user=reader, story=story).exists())
        self.assertContains(self.client.get(f'/book/{story.slug}/'), 'In Library')
        # Reading on the web keeps the place, shown as Continue.
        self.client.get(f'/book/{story.slug}/1/')
        self.assertEqual(ReadingProgress.objects.get(user=reader, story=story).chapter_number, 1)
        self.assertContains(self.client.get(f'/book/{story.slug}/'), 'Continue')
        self.assertContains(self.client.get('/me/library/'), f'/book/{story.slug}/')
        self.assertContains(self.client.get('/me/library/?tab=history'), f'/book/{story.slug}/')
        # Profile like the app's: Reader ID, wallet, membership, menu.
        me = self.client.get('/me/')
        for text in ('Reader ID: RD-', 'My Wallet', 'Short Story Membership', 'Earn Rewards', 'Vouchers', 'Inbox'):
            self.assertContains(me, text)
        InboxMessage.objects.create(user=reader, title='Hello reader', body='Welcome')
        self.assertContains(self.client.get('/me/notifications/'), 'Hello reader')
        self.assertFalse(InboxMessage.objects.filter(user=reader, is_read=False).exists())
        self.client.post('/me/settings/', {'pen_name': 'Night Reader', 'first_name': 'Ada', 'last_name': 'Obi',
                                           'about': 'I read at night.'})
        reader.refresh_from_db()
        self.assertEqual((reader.pen_name, reader.about), ('Night Reader', 'I read at night.'))
        # A chapter unlocked in the app opens on the web too.
        paid = story.chapters.filter(status='published').order_by('number').last()
        story.paid_from_chapter = paid.number
        story.save(update_fields=['paid_from_chapter'])
        self.assertContains(self.client.get(f'/book/{story.slug}/{paid.number}/'), 'Get the app')
        ChapterUnlock.objects.create(user=reader, chapter=paid, coins_paid=10)
        self.assertEqual(self.client.get(f'/book/{story.slug}/{paid.number}/').context['locked'], False)
        # Signed out, the profile asks to sign in.
        self.client.logout()
        self.assertEqual(self.client.get('/me/').status_code, 302)
        # Authors browse the home page like everyone else, with Author Center in the menu;
        # signing in takes them back where they were, or to the home page.
        author = User.objects.filter(role=User.ROLE_AUTHOR).first()
        author.set_password('Quill_2026x')
        author.email_verified = True
        author.save()
        r = self.client.post('/login/', {'username': author.email, 'password': 'Quill_2026x'})
        self.assertRedirects(r, '/', fetch_redirect_response=False)
        home = self.client.get('/')
        self.assertEqual(home.status_code, 200)
        self.assertContains(home, 'id="endless"')
        self.assertContains(home, 'Author Center')
        self.client.logout()
        r = self.client.post('/login/?next=/book/x/', {'username': author.email, 'password': 'Quill_2026x'})
        self.assertRedirects(r, '/book/x/', fetch_redirect_response=False)
        self.client.logout()
        # The header's Sign in link remembers the page you were on.
        page = self.client.get(f'/book/{story.slug}/')
        self.assertContains(page, '/login/?next=')
        self.assertContains(self.client.get('/?tab=Romance'), '/login/?next=/%3Ftab%3DRomance')
