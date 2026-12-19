"""Final corrections (Dec 2026): the Discover tabs and Short Stories groups,
with their sections and layouts, as Bonovela specified them. The last
section of each Discover tab is the endless list. Books the Chief Editor put
on a section whose name is kept stay on it; Mafia, Fantasy and any category
the Chief Editor created stay as they are."""

from django.db import migrations
from django.db.models import F
from django.utils.text import slugify

NOVEL_TABS = [  # (tab, genres that fill empty sections, [(section, layout)])
    ('Hot', [], [('Popular', 'cover_grid'), ('Trending', 'paged_list'), ('Recommend', 'detail_list')]),
    ('Free', [], [('Free Reads', 'cover_grid'), ('Free For Now', 'paged_list'), ('Top Free', 'detail_list')]),
    ('New', [], [('Top Picks', 'compact_grid'), ("Editor's Choice", 'cover_row'), ('Readers Choice', 'detail_list')]),
    ('Werewolf', ['Werewolf'], [('Best Newcomers', 'cover_grid'), ("Luna's Revenge", 'hero'),
                                ('Completed', 'cover_grid'), ('Rising Stars', 'detail_list')]),
    ('Romance', ['Romance'], [('Love On Top', 'cover_grid'), ('Dark Romance', 'cover_row'),
                              ('Burning In Love', 'paged_list'), ('Taming The Playboy', 'detail_list')]),
    ('LGBTQ+', ['LGBTQ+', 'MM Romance'], [('Heart Without Limit [BL & GL]', 'hero'), ('MM Romance', 'cover_row'),
                                          ('Forbidden Desire', 'rated_list'), ('Unwanted Pleasure', 'detail_list')]),
]
SHORT_GROUPS = [
    ('Love at First Sight', [('Love at First Sight', 'cover_grid'), ('Love in Bed', 'hero'),
                             ('Heart in Bloom', 'rated_list')]),
    ('A Kiss to Remember', [('A Kiss to Remember', 'cover_grid'), ('Family Drama', 'cover_grid'),
                            ('Dangerous Affair', 'paged_list'), ('Sweet Revenge', 'detail_list')]),
    ('Werewolf Revenge', [('Werewolf Revenge', 'detail_list'), ('Bitter Love', 'cover_row'),
                          ("Luna's Awakening", 'detail_list')]),
    ('Beautifully Dangerous', [('Beautifully Dangerous', 'cover_row'), ('Love Me Like a Villain', 'paged_list'),
                               ('Transmigrated', 'detail_list')]),
    ('Enchanted Heart', [('Enchanted Heart', 'cover_grid'), ('The Secret I Kept', 'compact_grid'),
                         ('Curse Heart', 'detail_list')]),
]
# The Short Stories groups the app launched with (migration 0007), replaced here.
OLD_SHORT_DEFAULTS = ['Love at First Sight', 'Family Drama', 'Forbidden Desires', 'Mafia & Dangerous Love',
                      'Fantasy & Magic', 'Secrets, Drama & Revenge']


def _set_shelves(Shelf, cat, sections):
    keep = {s.title.strip().lower(): s for s in cat.shelves.all()}
    wanted = []
    for i, (title, layout) in enumerate(sections):
        shelf = keep.pop(title.lower(), None)
        if shelf:
            shelf.title, shelf.layout, shelf.order = title, layout, i
            shelf.save()
        else:
            shelf = Shelf.objects.create(category=cat, title=title, layout=layout, order=i)
        wanted.append(shelf.pk)
    cat.shelves.exclude(pk__in=wanted).delete()


def apply(apps, schema_editor):
    Genre = apps.get_model('catalog', 'Genre')
    ShelfCategory = apps.get_model('editorial', 'ShelfCategory')
    Shelf = apps.get_model('editorial', 'Shelf')

    for i, (name, genres, sections) in enumerate(NOVEL_TABS):
        cat = ShelfCategory.objects.filter(kind='novel', name__iexact=name).first()
        if not cat:
            ShelfCategory.objects.filter(kind='novel', order__gte=i).update(order=F('order') + 1)
            cat = ShelfCategory.objects.create(kind='novel', name=name, order=i)
        for g in genres:
            genre, _ = Genre.objects.get_or_create(name=g, defaults={'slug': slugify(g)})
            cat.genres.add(genre)
        _set_shelves(Shelf, cat, sections)

    names = [n for n, _ in SHORT_GROUPS]
    ShelfCategory.objects.filter(kind='short', name__in=OLD_SHORT_DEFAULTS).exclude(name__in=names).delete()
    for i, (name, sections) in enumerate(SHORT_GROUPS):
        cat = ShelfCategory.objects.filter(kind='short', name__iexact=name).first()
        if cat:
            cat.order = i
            cat.save()
        else:
            cat = ShelfCategory.objects.create(kind='short', name=name, order=i)
        _set_shelves(Shelf, cat, sections)
    # Categories the Chief Editor added stay, after the specified ones.
    for j, cat in enumerate(ShelfCategory.objects.filter(kind='short').exclude(name__in=names).order_by('order')):
        cat.order = len(names) + j
        cat.save()


class Migration(migrations.Migration):

    dependencies = [
        ('editorial', '0020_cover_changes'),
        ('catalog', '0001_initial'),
    ]

    operations = [migrations.RunPython(apply, migrations.RunPython.noop)]
