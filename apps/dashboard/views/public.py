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
from apps.wallet.models import GiftItem


def _story(slug):
    return get_object_or_404(Story.objects.visible_in_app().select_related('author', 'genre'), slug=slug)


def share_url(story):
    return settings.SITE_URL.rstrip('/') + reverse('dashboard:public_book', args=[story.slug])


def share_text(story):
    return ("I've found my next favourite read!\n"
            f'You should check out {story.display_title} on Bonovela! Every chapter brings something exciting, and '
            "I can't wait to see what happens next—Come discover this amazing story with me!\n"
            f'🔗 {share_url(story)}')


def book_context(request, story):
    chapters = list(story.published_chapters().order_by('number').only('id', 'number', 'title', 'story_id'))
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
    }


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
        return _comment(request, story, current, here + '#comments')
    i = chapters.index(current)
    prev_ch = chapters[i - 1] if i else None
    next_ch = chapters[i + 1] if i + 1 < len(chapters) else None
    locked = not current.is_free
    if not locked:
        from apps.catalog.views_count import count_view
        count_view(request, story)
    return render(request, 'web/chapter.html', {
        **book_context(request, story),
        'chapter': story.chapters.get(pk=current.pk) if not locked else current, 'locked': locked,
        'prev': prev_ch, 'next': next_ch, 'next_free': bool(next_ch and next_ch.is_free),
        'chapter_comments': story.reviews.filter(is_hidden=False, chapter=current).select_related('user')
        .prefetch_related('replies__user')[:50],
        'gifts': GiftItem.objects.all()[:8],
        'balance': (request.user.wallet.coins if request.user.is_authenticated and hasattr(request.user, 'wallet')
                    else None),
    })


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


def landing(request):
    """bonovela.com: featured carousel, genre + sort tabs over a book grid,
    the app download, Featured This Week, Recommended, Short Stories, an
    endless "You Might Like" feed and an invitation to write."""
    from apps.catalog.feeds import books, promoted
    listed = books().exclude(slug='')
    novels = listed.filter(is_short=False)
    tab = request.GET.get('genre', 'Hot')
    sort = request.GET.get('sort', 'popular') if request.GET.get('sort') in dict(SORTS) else 'popular'
    tab_books = novels if tab in ('Hot', '') else novels.filter(genre__name=tab)
    featured = promoted('featured', novels)[:5] or list(novels.order_by('-views')[:5])
    picks = promoted('editors_pick', novels)[:3]
    picks += [b for b in novels.order_by(F('avg_stars').desc(nulls_last=True), '-views')[:6] if b not in picks]
    return render(request, 'web/landing.html', {
        **_site(), 'tab': tab, 'sort': sort, 'sorts': SORTS,
        'featured': featured, 'grid': _rated(_sorted(tab_books, sort)[:16]), 'picks': _rated(picks[:3]),
        'completed': _rated(_sorted(novels, 'completed')[:6]),
        'new_releases': _rated(novels.order_by('-created_at')[:6]),
        'shorts': _rated(listed.filter(is_short=True).order_by('-views')[:6]),
    })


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
