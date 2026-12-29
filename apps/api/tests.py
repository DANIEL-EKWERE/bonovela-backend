import re

from django.conf import settings
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from rest_framework.test import APIClient

from apps.catalog.models import Chapter, Story, Tag
from apps.editorial import services as editorial
from apps.editorial.models import ContractApplication, Promotion, PromotionRequest
from apps.users.models import User
from apps.wallet.models import GiftItem, Wallet

# Tests seed only a few chapters per novel.
FEW_CHAPTERS = override_settings(BONOVELA={**settings.BONOVELA, 'MIN_LIVE_CHAPTERS': 1})


def give_bonus(user, amount):
    from apps.wallet.services import grant_bonus
    grant_bonus(user, amount, 'Test bonus', days=7)


@FEW_CHAPTERS
class BonovelaAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=12, verbosity=0)

    def login(self, email='reader@bonovela.app', password='bonovela1'):
        client = APIClient()
        r = client.post('/api/auth/token/', {'email': email, 'password': password}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + r.data['access'])
        return client

    # -- Reader flows ---------------------------------------------------------
    def test_register_gives_starter_wallet(self):
        c = APIClient()
        r = c.post('/api/auth/register/', {'email': 'new@x.com', 'password': 'pink_reads27', 'name': 'New'}, format='json')
        self.assertEqual(r.status_code, 201, r.content)
        self.assertTrue(r.data['verify_email'])
        self.assertNotIn('access', r.data)
        # Signing in is blocked until the emailed activation link is opened.
        r = c.post('/api/auth/token/', {'email': 'new@x.com', 'password': 'pink_reads27'}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (403, 'unverified'))
        self.assertFalse(c.post('/api/auth/email-status/', {'email': 'new@x.com'}, format='json').data['verified'])
        from django.core import mail
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn('noreply@bonovela.com', mail.outbox[0].from_email)
        path = '/' + re.search(r'https?://\S+?/(verify-email/\S+/)', mail.outbox[0].body).group(1)
        self.assertContains(Client().get(path), 'activated')
        self.assertTrue(c.post('/api/auth/email-status/', {'email': 'new@x.com'}, format='json').data['verified'])
        r = c.post('/api/auth/token/', {'email': 'new@x.com', 'password': 'pink_reads27'}, format='json')
        c.credentials(HTTP_AUTHORIZATION='Bearer ' + r.data['access'])
        w = c.get('/api/wallet/').data
        self.assertEqual((w['coins'], w['bonus']), (0, 0))  # no welcome coins or bonus
        self.assertEqual(c.get('/api/inbox/').data['unread'], 1)

    def test_notifications_and_email_tasks_pay_once_when_ready(self):
        c = self.login()
        r = c.post('/api/rewards/tasks/notifications/')
        self.assertEqual((r.status_code, r.data['code']), (400, 'not_ready'))
        c.post('/api/auth/me/marketing/', {'platform': 'android', 'push_consent': True}, format='json')
        self.assertEqual(c.post('/api/rewards/tasks/notifications/').data['bonus'], 10)
        self.assertEqual(c.post('/api/rewards/tasks/notifications/').status_code, 400)

        User.objects.filter(email='reader@bonovela.app').update(email_verified=False)
        r = c.post('/api/rewards/tasks/verify_email/')
        self.assertEqual((r.status_code, r.data['code']), (400, 'not_ready'))
        User.objects.filter(email='reader@bonovela.app').update(email_verified=True)
        self.assertEqual(c.post('/api/rewards/tasks/verify_email/').data['bonus'], 20)
        self.assertEqual(c.post('/api/rewards/tasks/verify_email/').status_code, 400)
        tasks = c.get('/api/rewards/').data['one_time_tasks']
        self.assertTrue(tasks['notifications']['done'] and tasks['verify_email']['done'])

    def test_password_reset_link_sets_new_password(self):
        from django.core import mail
        r = APIClient().post('/api/auth/password-reset/', {'email': 'reader@bonovela.app'}, format='json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(APIClient().post('/api/auth/password-reset/', {'email': 'nobody@x.com'}, format='json').status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        path = '/' + re.search(r'https?://\S+?/(reset/\S+/)', mail.outbox[0].body).group(1)
        page = Client().get(path, follow=True)
        self.assertEqual(page.status_code, 200)
        Client().post(page.redirect_chain[-1][0] if page.redirect_chain else path,
                      {'new_password1': 'fresh_pages31', 'new_password2': 'fresh_pages31'})
        self.login('reader@bonovela.app', 'fresh_pages31')

    def test_register_enforces_password_rules(self):
        r = APIClient().post('/api/auth/register/', {'email': 'a@x.com', 'password': 'abc-def'}, format='json')
        self.assertEqual(r.status_code, 400)

    def test_romance_discover_sections(self):
        sections = APIClient().get('/api/books/discover/?tab=Romance').data
        self.assertEqual([s['title'] for s in sections],
                         ['Love On Top', 'Dark Romance', 'Burning In Love', 'Taming The Playboy'])
        self.assertEqual(sections[0]['layout'], 'cover_grid')

    def test_shelf_picks_need_ce_approval_and_come_first(self):
        from apps.editorial.models import Shelf, ShelfBook
        shelf = Shelf.objects.get(title='Dark Romance', category__name='Romance')  # Mafia has one too
        story = Story.objects.visible_in_app().filter(is_short=False).exclude(genre__name='Romance').first()
        se = User.objects.get(email='se@bonovela.app')
        ce = User.objects.get(email='ce@bonovela.app')

        def shelf_ids():
            data = APIClient().get('/api/books/discover/?tab=Romance').data
            return [b['id'] for b in next(s for s in data if s['title'] == 'Dark Romance')['books']]

        entry = editorial.add_to_shelf(se, shelf, story)
        self.assertEqual(entry.status, ShelfBook.STATUS_PENDING)
        self.assertNotIn(story.id, shelf_ids())
        editorial.decide_shelf_book(ce, entry, approve=True)
        self.assertEqual(shelf_ids()[0], story.id)

    def test_free_tab_sections(self):
        sections = APIClient().get('/api/books/discover/?tab=Free').data
        self.assertEqual([s['title'] for s in sections], ['Free Reads', 'Free For Now', 'Top Free'])
        self.assertEqual(sections[1]['layout'], 'paged_list')
        self.assertTrue(sections[-1]['endless'])
        # Earlier shelves don't crowd out later ones, and repeats come last.
        self.assertTrue(all(s['books'] for s in sections))
        first = {b['id'] for b in sections[0]['books']}
        second = [b['id'] for b in sections[1]['books']]
        fresh = [i for i in second if i not in first]
        self.assertEqual(second[:len(fresh)], fresh)

    def test_shelf_feeds_use_few_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from apps.catalog import feeds
        with CaptureQueriesContext(connection) as q:
            cats = feeds.short_collections()
        self.assertEqual(len(cats), 5)
        self.assertLess(len(q), 12)  # not several per shelf (16 shelves)
        with CaptureQueriesContext(connection) as q:
            feeds.discover_feed('Mafia')
        self.assertLess(len(q), 16)  # fixed per tab (promotions, endless list), not per shelf

    def test_tag_shelves_top_up_from_the_category_genre(self):
        mafia = APIClient().get('/api/books/discover/?tab=Mafia').data
        dark = next(s for s in mafia if s['title'] == 'Dark Romance')
        mafia_books = Story.objects.visible_in_app().filter(genre__name='Mafia', is_short=False).count()
        self.assertGreaterEqual(len(dark['books']), min(8, mafia_books))

    def test_reader_support_report(self):
        c = self.login()
        self.assertEqual(c.post('/api/support/', {'message': ''}, format='json').status_code, 400)
        r = c.post('/api/support/', {'category': 'coins', 'message': 'Paid for 1,000 coins, got nothing',
                                     'payment_ref': 'GPA.1234'}, format='json')
        self.assertEqual((r.status_code, r.data[0]['status']), (201, 'open'))
        from apps.finance.models import SupportTicket
        self.assertEqual(SupportTicket.objects.get().payment_ref, 'GPA.1234')

    def test_geo_lists(self):
        countries = APIClient().get('/api/geo/countries/').data
        self.assertIn({'code': 'NG', 'name': 'Nigeria', 'dial': '+234'}, countries)
        self.assertGreater(len(countries), 240)
        self.assertIn('Lagos', [s['name'] for s in APIClient().get('/api/geo/countries/NG/states/').data])

    def test_payout_method_needs_confirmation_and_bank_details(self):
        c = self.login('author@bonovela.app')
        bank = {'method': 'bank', 'country': 'Nigeria', 'currency': 'USD', 'bank_name': 'FCMB',
                'swift_code': 'FCMBNGLA', 'account_detail': '1047547276', 'account_name': 'Ada Okafor',
                'address': '12 Allen Avenue', 'city': 'Lagos', 'state': 'Lagos', 'postal_code': '100001'}
        self.assertEqual(c.put('/api/author/payout-method/', bank, format='json').status_code, 400)  # not confirmed
        r = c.put('/api/author/payout-method/', {**bank, 'city': '', 'confirmed': True}, format='json')
        self.assertIn('city', r.data['errors'])
        r = c.put('/api/author/payout-method/', {**bank, 'confirmed': True}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(c.get('/api/author/payout-method/').data['swift_code'], 'FCMBNGLA')

    def test_income_has_available_to_withdraw_not_mab(self):
        data = self.login('author@bonovela.app').get('/api/author/income/').data
        self.assertIn('available_cents', data)
        self.assertNotIn('attendance', [t['type'] for t in data['types']])
        self.assertEqual([t['type'] for t in data['types']],
                         ['profit_share', 'completion', 'one_time', 'reward_share', 'carry_over'])
        self.assertIn('minimum_cents', data['withdraw'])

    def test_author_withdrawals_api(self):
        from apps.wallet.models import AuthorEarning, Payout
        c = self.login('author@bonovela.app')
        from apps.users.models import User
        author = User.objects.get(email='author@bonovela.app')
        Payout.objects.filter(author=author).delete()
        from datetime import timedelta
        from django.utils import timezone
        from apps.wallet import income
        last_month = (timezone.localdate().replace(day=1) - timedelta(days=1)).replace(day=1)
        AuthorEarning.objects.create(author=author, type='profit_share', amount_cents=30000, period=last_month)
        income.release(author, 30000)
        bank = {'method': 'bank', 'country': 'Nigeria', 'currency': 'USD', 'bank_name': 'FCMB',
                'swift_code': 'FCMBNGLA', 'account_detail': '1047547276', 'account_name': 'Joy Mercy Osemeke',
                'address': 'Agbara Branch', 'city': 'Lagos', 'state': 'Edo', 'postal_code': '100001'}
        r = c.post('/api/author/withdrawals/', {**bank, 'amount_cents': 5000, 'confirmed': True}, format='json')
        self.assertEqual(r.status_code, 400)  # under the minimum
        r = c.post('/api/author/withdrawals/', {**bank, 'amount_cents': 20000}, format='json')
        self.assertEqual(r.status_code, 400)  # not confirmed
        r = c.post('/api/author/withdrawals/', {**bank, 'amount_cents': 20000, 'confirmed': True}, format='json')
        self.assertEqual((r.status_code, r.data['status']), (201, 'Pending'))
        r = c.post('/api/author/withdrawals/', {**bank, 'amount_cents': 10000, 'confirmed': True}, format='json')
        self.assertEqual(r.data['code'], 'withdrawal')  # one a month
        data = c.get('/api/author/withdrawals/').data
        self.assertEqual(len(data['withdrawals']), 1)
        self.assertTrue(data['rules']['placed_this_month'])

    def test_short_collections(self):
        data = APIClient().get('/api/shorts/collections/').data
        self.assertEqual(data[0]['title'], 'Love at First Sight')
        self.assertEqual([s['title'] for s in data[0]['sections']], ['Love at First Sight', 'Love in Bed', 'Heart in Bloom'])
        self.assertTrue(all(b['is_short'] for b in data[0]['sections'][0]['books']))

    def test_book_fields_match_app_model(self):
        book = APIClient().get('/api/books/').data['results'][0]
        for key in ('id', 'title', 'author', 'synopsis', 'genre', 'tags', 'cover_url', 'rating', 'views',
                    'chapter_count', 'word_count', 'is_completed', 'is_short', 'age_rating', 'updated_at'):
            self.assertIn(key, book)

    def test_locked_chapter_unlock_spends_bonus_first(self):
        c = self.login()
        reader = User.objects.get(email='reader@bonovela.app')
        Wallet.objects.filter(user=reader).update(coins=60)
        reader.bonus_batches.all().delete()
        give_bonus(reader, 20)
        story = Story.objects.filter(is_short=False).first()
        Story.objects.filter(pk=story.pk).update(paid_from_chapter=11)  # approved Pay-to-Read from chapter 11
        story.chapters.filter(number__gte=11).update(word_count=650)  # 600-899 words: 18 coins
        locked = c.get(f'/api/books/{story.id}/chapters/11/').data
        self.assertTrue(locked['is_locked'])
        self.assertEqual(locked['content'], '')
        r = c.post(f'/api/books/{story.id}/chapters/11/unlock/')
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.data['is_locked'])
        self.assertTrue(r.data['content'])
        w = c.get('/api/wallet/').data
        self.assertEqual((w['coins'], w['bonus']), (60, 2))  # 18 coins: all from the 20 bonus

    def test_insufficient_balance_is_402(self):
        c = self.login()
        Wallet.objects.filter(user__email='reader@bonovela.app').update(coins=0)
        reader = User.objects.get(email='reader@bonovela.app')
        reader.bonus_batches.all().delete()
        give_bonus(reader, 20)
        story = Story.objects.filter(is_short=False).first()
        Story.objects.filter(pk=story.pk).update(paid_from_chapter=11)
        story.chapters.filter(number__gte=11).update(word_count=650)  # 18 coins each
        c.post(f'/api/books/{story.id}/chapters/11/unlock/')  # uses remaining bonus 20 -> 2
        r = c.post(f'/api/books/{story.id}/chapters/12/unlock/')
        self.assertEqual(r.status_code, 402)
        self.assertEqual((r.data['price'], r.data['needed']), (18, 16))

    def test_gift_sends_votes(self):
        c = self.login()
        story = Story.objects.first()
        donut = GiftItem.objects.get(name='Donut')
        Wallet.objects.filter(user__email='reader@bonovela.app').update(coins=500)
        self.assertEqual(c.post(f'/api/books/{story.id}/gift/', {'item': donut.id}).status_code, 201)
        self.assertEqual(c.get(f'/api/books/{story.id}/').data['votes'], 1)
        # Supporters counts readers, not gifts: a second gift from the same reader doesn't add one.
        self.assertEqual(c.get(f'/api/books/{story.id}/').data['supporters'], 1)
        c.post(f'/api/books/{story.id}/gift/', {'item': donut.id})
        self.assertEqual(c.get(f'/api/books/{story.id}/').data['supporters'], 1)

    def test_book_views_count_each_reader_once(self):
        story = Story.objects.visible_in_app().first()
        start = Story.objects.get(pk=story.pk).views
        c = self.login()
        self.assertEqual(c.get(f'/api/books/{story.id}/').data['views'], start + 1)
        self.assertEqual(c.get(f'/api/books/{story.id}/').data['views'], start + 1)  # same reader again
        guest = APIClient(HTTP_X_DEVICE_ID='phone-1')
        guest.get(f'/api/books/{story.id}/')
        guest.get(f'/api/books/{story.id}/')
        self.assertEqual(Story.objects.get(pk=story.pk).views, start + 2)  # one more device, once

    def test_check_in_once_per_day(self):
        c = self.login()
        self.assertEqual(c.post('/api/rewards/check-in/').data['bonus'], 5)
        self.assertEqual(c.post('/api/rewards/check-in/').status_code, 400)

    def test_onboarding_fills_shelf(self):
        c = self.login()
        c.post('/api/auth/onboarding/', {'reader_type': 'female'}, format='json')
        lib = c.get('/api/library/').data
        self.assertEqual(len(lib), 9)
        self.assertTrue(all(b['is_recommended'] for b in lib))

    # -- Author -> editorial -> app ---------------------------------------------
    def test_author_story_signing_flow(self):
        c = self.login('author@bonovela.app')
        r = c.post('/api/author/stories/', {
            'title': 'Love and Lies', 'cover_index': 2, 'audience': 'female', 'content_rating': '16+',
            'genre': 'Romance', 'tags': ['Contemporary', 'Divorce'], 'synopsis': ' '.join(['word'] * 60),
            'language': 'English',
        }, format='json')
        self.assertEqual(r.status_code, 201, r.content)
        sid = r.data['id']
        self.assertTrue(r.data['is_info_complete'])
        self.assertFalse(r.data['can_apply_for_contract'])
        # Chapters: drafts may be short, nothing over 2,000 words, publishing needs 600+.
        short = c.post(f'/api/author/stories/{sid}/chapters/', {'title': 'S', 'content': 'text ' * 100}, format='json').data
        self.assertEqual(c.post(f'/api/author/stories/{sid}/chapters/{short["id"]}/publish/').data['code'],
                         'chapter_length')
        self.assertEqual(c.post(f'/api/author/stories/{sid}/chapters/', {'title': 'L', 'content': 'text ' * 2001},
                                format='json').status_code, 400)
        self.assertEqual(c.post(f'/api/author/stories/{sid}/application/', {}).status_code, 400)  # < 5,000 words
        for _ in range(3):
            ch = c.post(f'/api/author/stories/{sid}/chapters/', {'title': 'T', 'content': 'text ' * 1800}, format='json').data
            self.assertEqual(c.post(f'/api/author/stories/{sid}/chapters/{ch["id"]}/publish/').status_code, 200)

        # Unsigned books don't show in the app.
        self.assertEqual(APIClient().get(f'/api/books/{sid}/').status_code, 404)

        from apps.editorial.testdata import application_data
        editors = c.get(f'/api/author/stories/{sid}/editors/').data
        self.assertNotIn(User.objects.get(email='se5@bonovela.app').id, [e['id'] for e in editors])  # shorts desk
        se = User.objects.get(pk=editors[0]['id'])
        r = c.post(f'/api/author/stories/{sid}/application/', application_data(se, house_number=''), format='multipart')
        self.assertEqual((r.status_code, r.data['step']), (400, 2))
        r = c.post(f'/api/author/stories/{sid}/application/', application_data(se), format='multipart')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['status_label'], 'Pending review')
        app = ContractApplication.objects.get(story_id=sid)
        editorial.se_decide(app, User.objects.get(email='se@bonovela.app'), 'approve')
        editorial.ce_send_contract(app, User.objects.get(email='ce@bonovela.app'), signing_bonus_cents=5000)
        r = c.post(f'/api/author/stories/{sid}/sign/', {'signature_name': 'Not Me'}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (400, 'signature'))
        signer = c.get(f'/api/author/stories/{sid}/application/').data['signer_name']
        r = c.post(f'/api/author/stories/{sid}/sign/', {'signature_name': signer}, format='json')
        self.assertEqual((r.status_code, r.data['status']), (200, 'author_signed'))
        self.assertIn(f'[Signed electronically: {signer}]', r.data['contract_text'])
        self.assertFalse(Story.objects.get(pk=sid).is_signed)
        app.refresh_from_db()
        editorial.countersign(app, User.objects.get(email='ce@bonovela.app'))
        self.assertTrue(Story.objects.get(pk=sid).is_signed)

        # Signed books reach the app once the Chief Editor publishes them.
        self.assertEqual(APIClient().get(f'/api/books/{sid}/').status_code, 404)
        editorial.publish_in_app(User.objects.get(email='ce@bonovela.app'), Story.objects.get(pk=sid))
        self.assertEqual(APIClient().get(f'/api/books/{sid}/').status_code, 200)
        self.assertEqual(c.get('/api/author/income/').data['month_cents'], 5000)

    def test_endless_list_pages_without_repeats(self):
        sections = APIClient().get('/api/books/discover/?tab=Hot').data
        last = sections[-1]
        self.assertTrue(last['endless'])
        seen = [b['id'] for b in last['books']]
        offset = last['next_offset']
        while offset is not None:
            page = APIClient().get(f'/api/books/discover/more/?tab=Hot&offset={offset}').data
            seen += [b['id'] for b in page['books']]
            offset = page['next_offset']
        self.assertEqual(len(seen), len(set(seen)))
        self.assertGreater(len(seen), len(last['books']) - 1)

    def test_se_cannot_promote_directly_ce_approves_request(self):
        se = User.objects.get(email='se@bonovela.app')
        ce = User.objects.get(email='ce@bonovela.app')
        story = Story.objects.filter(editor=se, is_signed=True).first()
        from django.core.exceptions import PermissionDenied
        from django.utils import timezone
        today = timezone.localdate()
        with self.assertRaises(PermissionDenied):
            editorial.promote(se, story, 'editors_pick', today, today)
        req = editorial.request_promotion(se, story, ['editors_pick', 'trending'], today,
                                          today + timezone.timedelta(days=6), 'Strong reads')
        editorial.decide_promotion(ce, req, approve=True)
        self.assertEqual(Promotion.objects.filter(story=story).count(), 2)
        self.assertEqual(req.status, PromotionRequest.STATUS_APPROVED)
        # Promoted books lead the matching shelves: Editor's Choice (New tab), Trending (Hot tab).
        new = APIClient().get('/api/books/discover/?tab=New').data
        self.assertEqual(next(s for s in new if s['title'] == "Editor's Choice")['books'][0]['id'], story.id)
        hot = APIClient().get('/api/books/discover/?tab=Hot').data
        self.assertEqual(next(s for s in hot if s['title'] == 'Trending')['books'][0]['id'], story.id)


@FEW_CHAPTERS
class DramaAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_bonovela', chapters=2, episodes=8, verbosity=0)

    def login(self, email='reader@bonovela.app'):
        client = APIClient()
        r = client.post('/api/auth/token/', {'email': email, 'password': 'bonovela1'}, format='json')
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + r.data['access'])
        return client

    def test_all_dramas_list(self):
        data = APIClient().get('/api/dramas/?all=1').data
        self.assertIsInstance(data, list)
        self.assertTrue(data and 'episode_count' in data[0])

    def test_feed_sections(self):
        r = APIClient().get('/api/dramas/')
        self.assertEqual([s['title'] for s in r.data['sections']],
                         ['Popular Picks', 'New Release', 'You May Also Like', 'Trending'])
        first = r.data['sections'][0]['dramas'][0]
        self.assertIn(first['kind'], ('drama', 'adapted'))
        self.assertEqual(first['episode_count'], 8)

    def test_locked_episode_unlock_and_creator_share(self):
        from apps.drama.models import Drama
        from apps.wallet.models import AuthorEarning
        d = Drama.objects.first()
        anon = APIClient().get(f'/api/dramas/{d.pk}/episodes/6/').data
        self.assertTrue(anon['is_locked'])
        self.assertEqual(anon['video_url'], '')
        self.assertFalse(APIClient().get(f'/api/dramas/{d.pk}/episodes/1/').data['is_locked'])

        c = self.login()
        Wallet.objects.filter(user__email='reader@bonovela.app').update(coins=100)  # accounts start with no coins
        coins = c.get('/api/wallet/').data['coins']
        r = c.post(f'/api/dramas/{d.pk}/episodes/6/unlock/')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(r.data['is_locked'])
        w = c.get('/api/wallet/').data
        self.assertEqual(coins, w['coins'] + w['bonus'] + 10)  # 10 coins spent overall
        self.assertTrue(AuthorEarning.objects.filter(author=d.creator, note__contains='EP 6').exists())
        # Unlocking twice doesn't charge again.
        c.post(f'/api/dramas/{d.pk}/episodes/6/unlock/')
        w2 = c.get('/api/wallet/').data
        self.assertEqual((w['coins'], w['bonus']), (w2['coins'], w2['bonus']))

    def test_save_and_banners(self):
        from apps.drama.models import Drama
        d = Drama.objects.first()
        c = self.login()
        c.post(f'/api/dramas/{d.pk}/save/')
        self.assertEqual([x['id'] for x in c.get('/api/dramas/saved/').data], [d.pk])
        self.assertTrue(c.get(f'/api/dramas/{d.pk}/').data['is_saved'])
        banners = APIClient().get('/api/banners/?placement=discover').data
        self.assertTrue(banners)
        APIClient().post(f'/api/banners/{banners[0]["id"]}/click/')
        from apps.marketing.models import Banner
        self.assertEqual(Banner.objects.get(pk=banners[0]['id']).clicks, 1)

    def test_become_author_needs_policy_agreement(self):
        from apps.users.models import User
        c = self.login('reader@bonovela.app')
        self.assertGreater(len(c.get('/api/author-policy/').data['blocks']), 50)
        self.assertEqual(c.post('/api/auth/become-author/', {}, format='json').data['code'], 'policy')
        self.assertEqual(User.objects.get(email='reader@bonovela.app').role, User.ROLE_READER)
        c.post('/api/auth/become-author/', {'agree': True}, format='json')
        self.assertEqual(User.objects.get(email='reader@bonovela.app').role, User.ROLE_AUTHOR)


class HotTabTests(TestCase):
    def test_hot_tab_and_old_discover_name_give_the_same_feed(self):
        from apps.catalog import feeds
        titles = lambda tab: [s['title'] for s in feeds.discover_feed(tab)]  # noqa: E731
        self.assertEqual(titles('Hot'), ['Popular', 'Trending', 'Recommend'])  # the specified Hot sections
        self.assertEqual(titles('Discover'), titles('Hot'))  # app versions before the rename
        self.assertEqual(self.client.get('/api/books/discover/').status_code, 200)

    def test_specified_tabs_short_groups_and_endless_list(self):
        from apps.catalog import feeds
        from apps.editorial.models import ShelfCategory
        expected = {
            'Free': ['Free Reads', 'Free For Now', 'Top Free'],
            'New': ['Top Picks', "Editor's Choice", 'Readers Choice'],
            'Werewolf': ['Best Newcomers', "Luna's Revenge", 'Completed', 'Rising Stars'],
            'Romance': ['Love On Top', 'Dark Romance', 'Burning In Love', 'Taming The Playboy'],
            'LGBTQ+': ['Heart Without Limit [BL & GL]', 'MM Romance', 'Forbidden Desire', 'Unwanted Pleasure'],
        }
        for tab, titles in expected.items():
            self.assertEqual([s['title'] for s in feeds.discover_feed(tab)], titles, tab)
        self.assertEqual(list(ShelfCategory.objects.filter(kind='short').values_list('name', flat=True)[:5]),
                         ['Love at First Sight', 'A Kiss to Remember', 'Werewolf Revenge', 'Beautifully Dangerous',
                          'Enchanted Heart'])
        last = feeds.discover_feed('Hot')[-1]
        self.assertEqual((last['endless'], last['tab']), (True, 'Hot'))
        for tab in ('Hot', 'Free', 'New', 'Werewolf', 'Romance', 'Mafia', 'Fantasy'):
            self.assertIn(feeds.discover_feed(tab)[-1]['layout'], ('detail_list', 'rated_list'), tab)

