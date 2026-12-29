from django import template
from django.utils.safestring import mark_safe

register = template.Library()


@register.filter
def money(cents):
    """2100 \u2192 $21.00"""
    cents = int(cents or 0)
    sign = '-' if cents < 0 else ''
    cents = abs(cents)
    return f'{sign}${cents // 100:,}.{cents % 100:02d}'


@register.filter
def money0(cents):
    """5905800 \u2192 $59,058 (whole dollars, for headline figures)"""
    cents = int(cents or 0)
    return f"{'-' if cents < 0 else ''}${round(abs(cents) / 100):,}"


@register.filter
def dollars(cents):
    """1999 \u2192 19.99 (for form inputs)"""
    cents = int(cents or 0)
    return f'{cents / 100:.2f}'


@register.filter
def signed(cents):
    """1482040 \u2192 +$14,820.40 \u00b7 -324000 \u2192 \u2212$3,240.00"""
    cents = int(cents or 0)
    return f"{'+' if cents >= 0 else '\u2212'}${abs(cents) // 100:,}.{abs(cents) % 100:02d}"


@register.filter
def compact(n):
    n = int(n or 0)
    if n >= 1_000_000:
        return f'{n / 1_000_000:.1f}'.rstrip('0').rstrip('.') + 'M'
    if n >= 1000:
        return f'{n / 1000:.1f}'.rstrip('0').rstrip('.') + 'K'
    return str(n)


@register.filter
def stars(n):
    n = int(n or 0)
    return mark_safe('<span class="stars">' + '\u2605' * n + '<span style="opacity:.25">' + '\u2605' * (5 - n) + '</span></span>')


@register.inclusion_tag('dashboard/partials/cover.html')
def cover(story, width=84, title=None):
    return {
        'story': story,
        'has_cover': story.has_available_cover,
        'width': width,
        'title': title if title is not None else story.display_title,
    }


@register.filter
def get_item(d, key):
    return d.get(key) if hasattr(d, 'get') else None


@register.filter
def pct(value, places=1):
    """12.345 \u2192 '12.3%'; None \u2192 '\u2014'."""
    if value is None:
        return '\u2014'
    return f'{value:.{places}f}%'


@register.filter
def roas(value):
    return f'{value:.2f}\u00d7'


@register.filter
def cents(value):
    """Cost ratios in cents \u2192 '$1.35'."""
    return f'${(value or 0) / 100:,.2f}'


@register.filter
def sub_from(value, total):
    """{{ 44|sub_from:100 }} \u2192 56."""
    return total - value


@register.filter
def mask_email(email):
    """reader@example.com \u2192 re\u2022\u2022\u2022@example.com (marketing sees no full emails)."""
    name, _, domain = (email or '').partition('@')
    return f'{name[:2]}\u2022\u2022\u2022@{domain}' if domain else (email or '\u2014')


def _user(value):
    """A user, or the user with this account number."""
    if hasattr(value, 'public_id'):
        return value
    from apps.users.models import User
    return User.objects.filter(pk=value).first()


@register.filter
def rd(user):
    """Reader ID, shared by Finance and Marketing: RD-7K3M9QX2."""
    from apps.users.ids import reader_id
    u = _user(user)
    return reader_id(u) if u else ''


@register.filter
def aut(user):
    from apps.users.ids import author_id
    u = _user(user)
    return author_id(u) if u else ''


@register.filter
def stf(user):
    from apps.users.ids import staff_id
    u = _user(user)
    return staff_id(u) if u else ''


@register.filter
def payee(user):
    """AUT- for authors, STF- for staff."""
    from apps.users.ids import code_of
    u = _user(user)
    if not u:
        return ''
    return f"{'STF' if u.role in ('se', 'ce', 'marketing', 'finance') else 'AUT'}-{code_of(u)}"


@register.filter
def ago(when):
    """'1 day', '3 hours', 'just now': like the app's Fmt.ago."""
    from django.utils import timezone
    if not when:
        return ''
    secs = max(0, (timezone.now() - when).total_seconds())
    for size, name in ((86400 * 365, 'year'), (86400 * 30, 'month'), (86400, 'day'), (3600, 'hour'), (60, 'minute')):
        if secs >= size:
            n = int(secs // size)
            return f'{n} {name}{"s" if n != 1 else ""} ago'
    return 'just now'
