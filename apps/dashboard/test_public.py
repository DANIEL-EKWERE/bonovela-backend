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
        self.assertContains(ch2, 'Google Play')
        ch3 = self.client.get(f'{url}3/')
        self.assertContains(ch3, 'Download the app to unlock it')
        self.assertNotContains(ch3, self.story.chapters.get(number=3).content[:60])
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
        item = GiftItem.objects.order_by('price').first() or GiftItem.objects.create(name='Rose', emoji='🌹', price=10,
                                                                                     votes=1)
        r = self.client.post(f'{url}1/', {'action': 'gift', 'item': item.pk}, follow=True)
        self.assertContains(r, f'You need {item.price} coins')  # new accounts start with no coins
        reader.wallet.coins = 10_000
        reader.wallet.save()
        self.client.post(f'{url}1/', {'action': 'gift', 'item': item.pk})
        self.assertTrue(Gift.objects.filter(sender=reader, story=self.story).exists())
        # Unknown book → 404; the API gives the app the share link.
        self.assertEqual(self.client.get('/book/no-such-book/').status_code, 404)
        data = APIClient().get(f'/api/books/{self.story.pk}/').data
        self.assertTrue(data['share_url'].endswith(f'/book/{self.story.slug}/'))


@FEW
class PublicSiteTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=3, episodes=1, verbosity=0)

    def test_home_browse_rankings_and_protected_reader(self):
        page = self.client.get('/')
        self.assertEqual(page.status_code, 200)
        for text in ('Featured This Week', 'Recommended', 'New Releases', 'You Might Like', 'Write on Bonovela',
                     'Short Stories', 'Bestsellers', 'Top Rated', '/browse/', '/rankings/', '/signup/', '/terms/'):
            self.assertContains(page, text)
        top = Story.objects.visible_in_app().filter(is_short=False).exclude(slug='').order_by('-views').first()
        self.assertContains(page, f'/book/{top.slug}/')
        self.assertEqual(self.client.get(f'/?genre={top.genre.name}&sort=completed').status_code, 200)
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
        for text in ('class="protected"', 'user-select: none', "'copy', 'cut', 'contextmenu'", 'bonovela.com \\0000b7'):
            self.assertContains(chapter, text)
        # Signed-in users still go to their dashboard.
        self.client.force_login(top.author)
        self.assertEqual(self.client.get('/').status_code, 302)
