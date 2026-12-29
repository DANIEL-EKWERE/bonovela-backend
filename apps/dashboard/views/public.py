"""Public website: the shareable book page (bonovela.com/book/<slug>) and the
reader for the free chapters, with chapter comments, replies and gifts. At
the end of the free chapters readers are asked to download the app."""

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.db.models import Avg, F, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from apps.catalog.models import Story
from apps.engagement.models import Review, ReviewReply
from apps.wallet.models import ChapterUnlock, GiftItem


def _story(slug):
    return get_object_or_404(Story.objects.visible_in_app().select_related('author', 'genre'), slug=slug)


def share_url(story):
    return settings.SITE_URL.rstrip('/') + reverse('dashboard:public_book', args=[story.slug])


def share_text(story):
    return ("I've found my next favourite read!\n"
            f'You should check out {story.display_title} on Bonovela! Every chapter brings something exciting, and '
            "I can't wait to see what happens next\u2014Come discover this amazing story with me!\n"
            f'\U0001f517 {share_url(story)}')


def book_context(request, story):
    chapters = list(story.published_chapters().order_by('number').only('id', 'number', 'title', 'story_id'))
    for c in chapters:
        c.story = story  # is_free reads the story; no query per chapter
    author = story.author
    return {
        'story': story, 'chapters': chapters, 'free': [c for c in chapters if c.is_free],
        'tags': list(story.tags.all()),
        'words': story.published_chapters().aggregate(n=Sum('word_count'))['n'] or 0,
        'age': story.content_rating or '16+',
        'author_followers': author.follower_set.count(),
        'author_stories': Story.objects.visible_in_app().filter(author=author).count(),
        'comments': story.reviews.filter(is_hidden=False, chapter__isnull=True).select_related('user')
        .prefetch_related('replies__user')[:10],
        'share_text': share_text(story), 'share_url': share_url(story),
        'play': settings.BONOVELA['PLAY_STORE_URL'], 'appstore': settings.BONOVELA['APP_STORE_URL'],
        **_reader_state(request.user, story),
        'unlocked_ids': set(ChapterUnlock.objects.filter(user=request.user, chapter__story=story)
                            .values_list('chapter_id', flat=True)) if request.user.is_authenticated else set(),
    }


def visitor_code(ip):
    """A short code for a signed-out reader, from their IP address. Shown in
    the chapter watermark so a leaked screenshot can be traced: the same IP
    always gives the same code (support can work it out from an IP)."""
    import hashlib
    return 'V-' + hashlib.sha256(f'{settings.SECRET_KEY}:visitor:{ip}'.encode()).hexdigest()[:6].upper()


def watermark(request):
    """Who is reading, for the chapter watermark: Reader ID or visitor code, and the date."""
    from django.utils import timezone

    from apps.users.ids import reader_id
    from apps.users.ip import client_ip
    who = reader_id(request.user) if request.user.is_authenticated else visitor_code(client_ip(request) or '')
    return f'{who} {timezone.localdate():%d %b %Y}'


def _reader_state(user, story):
    """On the shelf? Which chapter is this reader on? (signed-in readers)"""
    if not user.is_authenticated:
        return {'on_shelf': False, 'at_chapter': None}
    from apps.engagement.models import LibraryEntry, ReadingProgress
    progress = ReadingProgress.objects.filter(user=user, story=story).first()
    return {'on_shelf': LibraryEntry.objects.filter(user=user, story=story).exists(),
            'at_chapter': progress.chapter_number if progress else None}


def book_page(request, slug):
    story = _story(slug)
    if request.method == 'POST':
        return _comment(request, story, None, reverse('dashboard:public_book', args=[slug]) + '#comments')
    return render(request, 'web/book.html', book_context(request, story))


def read_chapter(request, slug, number):
    story = _story(slug)
    chapters = list(story.published_chapters().order_by('number').only('id', 'number', 'title', 'story_id'))
    current = next((c for c in chapters if c.number == number), None)
    if not current:
        return redirect('dashboard:public_book', slug)
    here = reverse('dashboard:public_chapter', args=[slug, number])
    if request.method == 'POST':
        if request.POST.get('action') == 'gift':
            return _gift(request, story, here + '#gift')
        if request.POST.get('action') == 'unlock':
            return _unlock(request, story, current, here)
        return _comment(request, story, current, here + '#comments')
    i = chapters.index(current)
    prev_ch = chapters[i - 1] if i else None
    next_ch = chapters[i + 1] if i + 1 < len(chapters) else None
    from apps.wallet.services import can_read
    locked = not can_read(request.user, current)
    if not locked:
        from apps.catalog.views_count import count_view
        count_view(request, story)
        if request.user.is_authenticated:
            from apps.engagement.models import ReadingProgress
            ReadingProgress.objects.update_or_create(user=request.user, story=story,
                                                     defaults={'chapter_number': current.number})
    unlock = _unlock_offer(request.user, story.chapters.get(pk=current.pk)) if locked else None
    return render(request, 'web/chapter.html', {
        **book_context(request, story), 'watermark': watermark(request), 'unlock': unlock,
        'chapter': story.chapters.get(pk=current.pk) if not locked else current, 'locked': locked,
        'prev': prev_ch, 'next': next_ch, 'next_free': bool(next_ch and can_read(request.user, next_ch)),
        'chapter_comments': story.reviews.filter(is_hidden=False, chapter=current).select_related('user')
        .prefetch_related('replies__user')[:50],
        'gifts': GiftItem.objects.all()[:8],
        'balance': (request.user.wallet.coins if request.user.is_authenticated and hasattr(request.user, 'wallet')
                    else None),
    })


def _unlock_offer(user, chapter):
    """What a locked chapter costs and whether this reader can pay for it now."""
    from apps.wallet import services
    price = chapter.price
    balance = (services.wallet_for(user).coins + services.bonus_balance(user)) if user.is_authenticated else 0
    return {'price': price, 'balance': balance, 'enough': price is not None and balance >= price,
            'needed': max(0, (price or 0) - balance), 'short': chapter.story.is_short}


def _unlock(request, story, current, back):
    """Unlock a chapter with coins (then bonus), exactly as in the app."""
    from django.core.exceptions import ValidationError

    from apps.wallet import services
    if not request.user.is_authenticated:
        from urllib.parse import urlencode
        messages.error(request, 'Sign in or create a free account to unlock chapters.')
        return redirect(f"{reverse('dashboard:login')}?{urlencode({'next': back})}")
    chapter = story.chapters.get(pk=current.pk)
    try:
        with transaction.atomic():
            services.unlock_chapter(request.user, chapter)
        messages.success(request, f'Chapter {chapter.number} unlocked. Enjoy!')
    except services.InsufficientBalance:
        offer = _unlock_offer(request.user, chapter)
        messages.error(request, f'You need {offer["needed"]} more coins. Top up to keep reading.')
    except ValidationError as e:
        messages.error(request, e.messages[0])
    return redirect(back)


def _login_needed(request, back):
    messages.error(request, 'Sign in or create a free account to comment and send gifts.')
    from urllib.parse import urlencode
    return redirect(f"{reverse('dashboard:login')}?{urlencode({'next': back})}")


def _comment(request, story, chapter, back):
    if not request.user.is_authenticated:
        return _login_needed(request, back)
    text = request.POST.get('text', '').strip()[:2000]
    if not text:
        messages.error(request, 'Write something first.')
    elif request.POST.get('reply_to', '').isdigit():
        review = get_object_or_404(Review, pk=request.POST['reply_to'], story=story, is_hidden=False)
        ReviewReply.objects.create(review=review, user=request.user, text=text[:1000])
        messages.success(request, 'Reply posted.')
    else:
        stars = request.POST.get('stars', '5')
        Review.objects.create(user=request.user, story=story, chapter=chapter, text=text,
                              stars=int(stars) if stars.isdigit() and 1 <= int(stars) <= 5 else 5)
        messages.success(request, 'Comment posted.')
    return redirect(back)


def _gift(request, story, back):
    from apps.wallet.services import InsufficientBalance, send_gift
    if not request.user.is_authenticated:
        return _login_needed(request, back)
    item = get_object_or_404(GiftItem, pk=request.POST.get('item'))
    if story.author_id == request.user.pk:
        messages.error(request, "You can't send a gift to your own book.")
        return redirect(back)
    try:
        with transaction.atomic():
            send_gift(request.user, story, item)
        messages.success(request, f'{item.emoji} {item.name} sent to {story.author.display_name}. Thank you!')
    except InsufficientBalance:
        messages.error(request, f'You need {item.price} coins for {item.name}. Top up in the Bonovela app.')
    return redirect(back)


SORTS = [('popular', 'Popular'), ('bestsellers', 'Bestsellers'), ('top_rated', 'Top Rated'), ('completed', 'Completed')]


def _site():
    """What every public page's header and footer need."""
    from apps.catalog.models import Genre
    genres = list(Genre.objects.filter(is_active=True, show_in_app=True).order_by('name'))
    return {'genres': genres, 'play': settings.BONOVELA['PLAY_STORE_URL'],
            'appstore': settings.BONOVELA['APP_STORE_URL']}


def _rated(items):
    """Ratings out of 10, as the app shows them."""
    items = list(items)
    for b in items:
        b.rating = round((getattr(b, 'avg_stars', None) or 4.5) * 2, 1)
    return items


def _sorted(qs, sort):
    from apps.catalog.models import Story
    if sort == 'bestsellers':
        return qs.order_by('-word_count', '-views')  # most-read long books first
    if sort == 'top_rated':
        return qs.order_by(F('avg_stars').desc(nulls_last=True), '-views')
    if sort == 'completed':
        return qs.filter(status=Story.STATUS_COMPLETED).order_by('-views')
    return qs.order_by('-views')


# The same Discover tabs as the app (Hot, Free, New, then the genres), plus
# Short Stories, which the app has as its own tab.
DISCOVER_TABS = ['Hot', 'Free', 'New', 'Werewolf', 'Romance', 'Mafia']


def _discover_sections(tab, cat=''):
    """(sections, short categories, current short category) for a tab, with
    the books the web can link to (they need a slug)."""
    from apps.catalog.feeds import discover_feed, short_collections
    cats, current = [], ''
    if tab == 'Short':
        cats = short_collections()
        chosen = next((c for c in cats if c['title'] == cat), cats[0] if cats else None)
        sections, current = (chosen['sections'], chosen['title']) if chosen else ([], '')
    else:
        sections = discover_feed(tab)
    out = []
    for s in sections:
        s = {**s, 'books': _rated(b for b in s['books'] if b.slug)}
        if s['books']:
            out.append(s)
    return out, [c['title'] for c in cats], current


def landing(request):
    """bonovela.com: the app's Discover screen. The same tabs, shelves and
    shelf layouts as the app (cover grid, cover row, hero, ranked grid,
    detail and rated lists); each tab ends in the endless list."""
    from apps.catalog.feeds import books, promoted
    tab = request.GET.get('tab', 'Hot')
    tab = tab if tab in DISCOVER_TABS + ['Short'] else 'Hot'
    sections, short_cats, short_cat = _discover_sections(tab, request.GET.get('cat', ''))
    featured = []
    if tab == 'Hot':
        novels = books().exclude(slug='').filter(is_short=False)
        featured = promoted('featured', novels)[:5] or list(novels.order_by('-views')[:5])
    for i, s in enumerate(sections):
        s['index'] = i
    return render(request, 'web/landing.html', {
        **_site(), 'tab': tab, 'tabs': DISCOVER_TABS, 'sections': sections, 'featured': featured,
        'short_cats': short_cats, 'short_cat': short_cat,
    })


def discover_section(request):
    """A shelf's "More": every book of one Discover section."""
    from django.http import Http404
    tab = request.GET.get('tab', 'Hot')
    if tab not in DISCOVER_TABS + ['Short']:
        raise Http404
    sections, _, cat = _discover_sections(tab, request.GET.get('cat', ''))
    i = request.GET.get('i', '')
    if not i.isdigit() or int(i) >= len(sections):
        raise Http404
    section = sections[int(i)]
    return render(request, 'web/section.html', {**_site(), 'section': section, 'tab': tab, 'cat': cat})


def writers(request):
    """Writer benefits (was the "Write on Bonovela" part of the home page)."""
    return render(request, 'web/writers.html', _site())


def browse(request):
    """Browse & search: words in the title, author or tags; genre; novels or
    Short Stories; sorted like the home page."""
    from django.core.paginator import Paginator
    from django.db.models import Q

    from apps.catalog.feeds import books
    qs = books().exclude(slug='')
    q = request.GET.get('q', '').strip()[:80]
    if q:
        qs = qs.filter(Q(title__icontains=q) | Q(author__pen_name__icontains=q) | Q(tags__name__icontains=q)
                       | Q(synopsis__icontains=q)).distinct()
    genre = request.GET.get('genre', '')
    if genre:
        qs = qs.filter(genre__name=genre)
    kind = request.GET.get('kind', '')
    if kind in ('novels', 'shorts'):
        qs = qs.filter(is_short=kind == 'shorts')
    sort = request.GET.get('sort', 'popular') if request.GET.get('sort') in dict(SORTS) else 'popular'
    page = Paginator(_sorted(qs, sort), 24).get_page(request.GET.get('page'))
    page.object_list = _rated(page.object_list)
    return render(request, 'web/browse.html', {**_site(), 'page': page, 'q': q, 'genre': genre, 'kind': kind,
                                               'sort': sort, 'sorts': SORTS})


def rankings(request):
    """Numbered rankings, the same lists as the app's Rank tab."""
    from apps.catalog.feeds import RANK_TYPES, ranking
    names = {'bestsellers': 'Bestsellers', 'rising_stars': 'Rising Stars', 'completed': 'Completed',
             'hottest_new': 'Hottest New', 'readers_choice': "Readers' Choice"}
    kind = request.GET.get('type', 'bestsellers')
    kind = kind if kind in RANK_TYPES else 'bestsellers'
    genre = request.GET.get('genre') or None
    rows = _rated([b for b in ranking(kind, genre)[:60] if b.slug][:50])
    return render(request, 'web/rankings.html', {**_site(), 'rows': rows, 'kind': kind, 'genre': genre or '',
                                                 'types': [(k, names[k]) for k in RANK_TYPES]})
