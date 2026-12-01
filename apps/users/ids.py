"""One set of IDs for readers, authors and staff, shown in the app and
searchable in every staff dashboard:

    Reader ID   RD-7K3M9QX2
    Author ID   AUT-7K3M9QX2
    Staff ID    STF-7K3M9QX2

The code after the prefix is random and unique per account (User.public_id),
so IDs can't be guessed from one another. Letters that look alike (0/O,
1/I/L) are left out. Searches accept the ID with or without its prefix,
in any case, and the email."""

import re
import secrets

from django.db.models import Q

ALPHABET = '23456789ABCDEFGHJKMNPQRSTUVWXYZ'
CODE_LENGTH = 8
PREFIXES = ('RD', 'AUT', 'STF')
_CODE = re.compile(r'(?:(RD|AUT|STF)-?)?([%s]{%d})' % (ALPHABET, CODE_LENGTH))


def new_code():
    return ''.join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))


def code_of(user):
    """The account's code, assigning one to an account that has none yet."""
    if not user.public_id:
        user.assign_public_id()
    return user.public_id


def reader_id(user):
    return f'RD-{code_of(user)}'


def author_id(user):
    return f'AUT-{code_of(user)}'


def staff_id(user):
    return f'STF-{code_of(user)}'


def parse(text):
    """(prefix or None, code) from text like 'aut-7k3m9qx2' or '7K3M 9QX2', or None."""
    m = _CODE.fullmatch(re.sub(r'\s+', '', text or '').upper())
    return (m.group(1), m.group(2)) if m else None


def find(text, prefix=None):
    """The account an ID points to (with [prefix] it must carry that prefix
    or none), or None."""
    from apps.users.models import User
    found = parse(text)
    if not found or (prefix and found[0] not in (None, prefix)):
        return None
    return User.objects.filter(public_id=found[1]).first()


def user_q(q, prefix=''):
    """A Q matching people by Reader / Author / Staff ID, email, username or
    pen name. [prefix] is the path to the user, e.g. 'author__' or 'user__'."""
    q = (q or '').strip()
    cond = (Q(**{f'{prefix}email__icontains': q}) | Q(**{f'{prefix}username__icontains': q})
            | Q(**{f'{prefix}pen_name__icontains': q}))
    found = parse(q)
    if found:
        cond |= Q(**{f'{prefix}public_id': found[1]})
    return cond
