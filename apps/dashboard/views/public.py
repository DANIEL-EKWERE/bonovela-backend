"""Public website: the shareable book page (bonovela.com/book/<slug>) and the
reader for the free chapters, with chapter comments, replies and gifts. At
the end of the free chapters readers are asked to download the app."""

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.db.models import Avg, F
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
    avg = story.reviews.filter(is_hidden=False).aggregate(a=Avg('stars'))['a']
    return {
        'story': story, 'chapters': chapters, 'free': [c for c in chapters if c.is_free],
        'rating': round((avg or 4.5) * 2, 1), 'tags': list(story.tags.all()),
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
        Story.objects.filter(pk=story.pk).update(views=F('views') + 1)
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
