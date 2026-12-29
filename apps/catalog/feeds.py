"""Discover feed and rankings, shared by the API and the web.

Sections the Chief Editor promotes (Editor's Pick, Trending, \u2026) show the
promoted books first; anything left is filled from the catalogue. Category
tabs (Romance, Mafia, \u2026) and Short Stories are built from curated shelves.
"""

from datetime import timedelta

from django.db.models import Avg, Count, Prefetch, Q, Sum
from django.utils import timezone

from apps.editorial.models import Promotion, ShelfBook, ShelfCategory

from .models import Chapter, Story

PUBLISHED = Q(chapters__status=Chapter.STATUS_PUBLISHED)


def books():
    """App-visible stories with listing counters."""
    return (
        Story.objects.visible_in_app()
        .select_related('author', 'genre')
        .prefetch_related('tags')
        .annotate(
            chapter_count=Count('chapters', filter=PUBLISHED, distinct=True),
            word_count=Sum('chapters__word_count', filter=PUBLISHED),
            avg_stars=Avg('reviews__stars', filter=Q(reviews__is_hidden=False)),
        )
    )


def promoted(section: str, base):
    now = timezone.now()
    ids = Promotion.objects.filter(section=section, starts_at__lte=now, ends_at__gt=now).values_list('story_id', flat=True)
    return list(base.filter(id__in=ids))


def with_promoted(section: str, base, fallback, limit: int):
    """Promoted books first, then [fallback] until [limit]."""
    picked = promoted(section, base)
    seen = {b.id for b in picked}
    for b in fallback:
        if len(picked) >= limit:
            break
        if b.id not in seen:
            picked.append(b)
            seen.add(b.id)
    return picked[:limit]


def section(title: str, layout: str, items):
    return {'title': title, 'layout': layout, 'books': list(items)}


SHELF_SIZE = 8
# Rotated across a category's shelves so filled-in shelves don't all match.
FILL_ORDER = ['views', 'avg_stars', 'updated_at', 'views', 'created_at']
# Fill candidates per request, most-read first. Filtering happens in Python
# so a page of shelves costs a handful of queries, not several per shelf.
FILL_POOL = 300


# Which shelves show books promoted in each Promotion section (by shelf title).
PROMOTED_SHELVES = {
    'featured': {'popular', 'top picks'},
    'trending': {'trending'},
    'editors_pick': {"editor's choice", "editor's pick", "editor's picks"},
    'new_arrival': {'best newcomers', 'new arrivals', 'new arrival'},
}


def _promoted_by_shelf_title():
    """{lowercase shelf title: [story ids promoted there now]}."""
    now = timezone.now()
    out = {}
    for section, story_id in Promotion.objects.filter(starts_at__lte=now, ends_at__gt=now).order_by('starts_at') \
            .values_list('section', 'story_id'):
        for title in PROMOTED_SHELVES.get(section, ()):
            out.setdefault(title, [])
            if story_id not in out[title]:
                out[title].append(story_id)
    return out


def shelf_sections(categories, base):
    """{category: [section, \u2026]}. Each shelf shows the Chief Editor's approved
    picks in order, then books tagged like the shelf's name, then books from
    the category's genres (novels) or any short, up to SHELF_SIZE."""
    categories = list(categories.prefetch_related(
        'genres', Prefetch('shelves__entries', queryset=ShelfBook.objects.filter(status=ShelfBook.STATUS_APPROVED),
                           to_attr='approved')))
    shelves = [sh for cat in categories for sh in cat.shelves.all()]
    pool = list(base.order_by('-views')[:FILL_POOL])
    by_id = {b.id: b for b in pool}
    promoted = _promoted_by_shelf_title()
    missing = ({e.story_id for sh in shelves for e in sh.approved}
               | {i for sh in shelves for i in promoted.get(sh.title.strip().lower(), [])}) - by_id.keys()
    by_id.update({b.id: b for b in base.filter(id__in=missing)})

    def ranked(order):
        return sorted(pool, key=lambda b: getattr(b, order) or 0, reverse=True)

    out = {}
    for cat in categories:
        genre_ids = {g.id for g in cat.genres.all()}
        out[cat] = []
        shown = set()  # filled-in books aren't repeated across a category's shelves
        for i, shelf in enumerate(cat.shelves.all()):
            # Books promoted in this shelf's section come first, then the CE's picks.
            ids = promoted.get(shelf.title.strip().lower(), []) + [e.story_id for e in shelf.approved]
            picks = list({i: by_id[i] for i in ids if i in by_id}.values())
            seen = {b.id for b in picks}
            candidates = ranked(FILL_ORDER[i % len(FILL_ORDER)])
            tagged = [b for b in candidates if any(t.name == shelf.title for t in b.tags.all())]
            in_genre = [b for b in candidates if b.genre_id in genre_ids] if genre_ids else candidates
            # Books not on an earlier shelf of this category first; repeats only
            # when the catalogue is too small to fill the shelf otherwise.
            fill = tagged + in_genre
            for b in [b for b in fill if b.id not in shown] + [b for b in fill if b.id in shown]:
                if len(picks) >= SHELF_SIZE:
                    break
                if b.id not in seen:
                    picks.append(b)
                    seen.add(b.id)
            shown.update(b.id for b in picks)
            out[cat].append(section(shelf.title, shelf.layout, picks))
    return out


def short_collections():
    """Short Stories categories, each a list of shelf sections."""
    cats = shelf_sections(ShelfCategory.objects.filter(kind=ShelfCategory.KIND_SHORT), books().filter(is_short=True))
    return [{'title': cat.name, 'sections': sections} for cat, sections in cats.items()]


ENDLESS_PAGE = 20


def _tab(tab: str):
    """(category or None, the tab's books) \u2014 'Discover' is the old name of Hot."""
    tab = 'Hot' if tab == 'Discover' else tab
    novels = books().filter(is_short=False)
    if tab == 'Free':
        # The Free Reading Section: books with no Pay-to-Read chapters. Approved
        # Pay-to-Read books leave it and stay in the normal sections.
        novels = novels.filter(paid_from_chapter__isnull=True)
    cat = ShelfCategory.objects.filter(kind=ShelfCategory.KIND_NOVEL, name__iexact=tab).first()
    base = novels
    if cat and cat.genres.exists():
        base = novels.filter(genre__in=cat.genres.all())
    elif not cat and tab not in ('Hot', 'Free', 'New'):
        base = novels.filter(genre__name=tab)
    return tab, cat, novels, base


def endless_books(tab: str, first=()):
    """The tab's endless list: the last section's own picks first, then the
    rest of the tab's books, most-read first."""
    _, _, _, base = _tab(tab)
    seen = {b.id for b in first}
    rest = [b for b in base.order_by('-views', '-updated_at') if b.id not in seen]
    return list(first) + rest


def _last_picks(tab, cat, novels):
    """The curated picks that open a tab's endless list (none for tabs
    without shelves, whose fallback sections are partly random). Shelves get
    every novel: the CE may pick any book; empty spaces fill by genre."""
    if cat and cat.shelves.exists():
        return shelf_sections(ShelfCategory.objects.filter(pk=cat.pk), novels)[cat][-1]['books']
    return []


def discover_feed(tab: str):
    """Same tabs and section order as the app. A tab with curated shelves (the
    Chief Editor's App Shelves) shows them; the last section is the endless
    list (marked endless=True, first ENDLESS_PAGE books, more via
    discover_more)."""
    tab, cat, novels, base = _tab(tab)
    if cat and cat.shelves.exists():
        sections = shelf_sections(ShelfCategory.objects.filter(pk=cat.pk), novels)[cat]
        first = sections[-1]['books']
    else:
        sections, first = _fallback_sections(tab, novels, base), []
    if sections:
        last = sections[-1]
        last['books'] = endless_books(tab, first)[:ENDLESS_PAGE]
        last['endless'] = True
        last['tab'] = tab
        if last['layout'] not in ('detail_list', 'rated_list'):
            last['layout'] = 'detail_list'  # the endless list is always a long vertical list
    return sections


def discover_more(tab: str, offset: int, limit: int = ENDLESS_PAGE):
    """Next page of a tab's endless list: (books, next offset or None)."""
    name, cat, novels, _ = _tab(tab)
    everything = endless_books(name, _last_picks(name, cat, novels))
    page = everything[offset:offset + limit]
    return page, (offset + limit if offset + limit < len(everything) else None)


def _fallback_sections(tab, novels, base):
    """Tabs without curated shelves."""
    popular = novels.order_by('-views')
    fresh = novels.order_by('-updated_at')
    if tab == 'Hot':
        return [
            section('Top Picks', 'cover_grid', with_promoted('featured', novels, popular, 8)),
            section('Readers Love These', 'cover_row', novels.order_by('?')[:8]),
            section('Just Updated', 'detail_list', fresh[:6]),
        ]
    if tab == 'New':
        return [
            section('Best Newcomers', 'hero', with_promoted('new_arrival', novels, fresh, 6)),
            section('Trending', 'compact_grid', with_promoted('trending', novels, popular, 6)),
            section('Picks for You', 'rated_list', novels.order_by('?')[:5]),
        ]
    genre_books = base
    return [
        section('New Arrival', 'compact_grid', with_promoted('new_arrival', genre_books, genre_books.order_by('-updated_at'), 6)),
        section("Editor's Pick", 'hero', with_promoted('editors_pick', genre_books, genre_books.order_by('-avg_stars'), 8)),
        section('Completed', 'cover_row', genre_books.filter(status=Story.STATUS_COMPLETED)[:10]),
        section('Picks for You', 'rated_list', genre_books.order_by('?')[:10]),
    ]


RANK_TYPES = ['bestsellers', 'rising_stars', 'completed', 'hottest_new', 'readers_choice']


def ranking(rank_type: str, genre: str | None = None):
    qs = books().filter(is_short=False)
    if genre:
        qs = qs.filter(genre__name=genre)
    if rank_type == 'rising_stars':
        since = timezone.now() - timedelta(days=30)
        return qs.filter(created_at__gte=since).order_by('-views') or qs.order_by('-views')
    if rank_type == 'completed':
        return qs.filter(status=Story.STATUS_COMPLETED).order_by('-views')
    if rank_type == 'hottest_new':
        return qs.order_by('-updated_at')
    if rank_type == 'readers_choice':
        return qs.order_by('-avg_stars', '-views')
    return qs.order_by('-views')
