"""Reassigning a Senior Editor's authors (their books) to another Senior
Editor, all at once or picked one by one. Chief Editor only."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from apps.catalog.models import Story
from apps.users.models import User

from . import team
from .models import BookTransfer, ContractApplication, TeamMessage


@transaction.atomic
def reassign_books(by, from_editor, to_editor, story_ids=None, note=''):
    """Move [from_editor]'s books (all, or those in [story_ids]) to
    [to_editor]. Each move is logged as a BookTransfer; open contract
    applications follow the book; both editors get one summary message and
    each author is told who their new editor is. Returns the books moved."""
    if team.level(by) != team.CE:
        raise PermissionDenied('Only the Chief Editor can reassign authors.')
    if not to_editor or to_editor.role != User.ROLE_SE or not to_editor.is_active:
        raise ValidationError('Choose an active Senior Editor to take the authors.')
    if to_editor.pk == from_editor.pk:
        raise ValidationError('Choose a different editor.')
    books = Story.objects.select_for_update().filter(editor=from_editor).select_related('author')
    if story_ids is not None:
        books = books.filter(pk__in=[int(i) for i in story_ids if str(i).isdigit()])
    books = list(books)
    if not books:
        raise ValidationError('Choose at least one book to reassign.')
    note = (note or '').strip()[:500]
    now = timezone.now()
    BookTransfer.objects.bulk_create([
        BookTransfer(story=b, from_editor=from_editor, to_editor=to_editor, by=by, note=note or 'Reassigned')
        for b in books])
    Story.objects.filter(pk__in=[b.pk for b in books]).update(editor=to_editor, assigned_at=now, updated_at=now)
    ContractApplication.objects.filter(story__in=books, se=from_editor,
                                       status__in=ContractApplication.OPEN_STATUSES).update(se=to_editor)

    titles = '\n'.join(f'\u2022 {b.display_title} ({b.author.display_name})' for b in books[:50])
    more = f'\n\u2026and {len(books) - 50} more' if len(books) > 50 else ''
    reason = f'\n\nNote: {note}' if note else ''
    TeamMessage.objects.create(
        sender=by, recipient=to_editor, kind='instruction',
        title=f'{len(books)} book{"s" if len(books) != 1 else ""} reassigned to you',
        body=f'{by.display_name} moved these books from {from_editor.display_name} to you:\n{titles}{more}{reason}')
    TeamMessage.objects.create(
        sender=by, recipient=from_editor, kind='instruction',
        title=f'{len(books)} book{"s" if len(books) != 1 else ""} moved to {to_editor.display_name}',
        body=f'{by.display_name} reassigned these books to {to_editor.display_name}:\n{titles}{more}{reason}')

    from apps.engagement.notify import notify
    for b in books:
        notify(b.author, 'Your editor has changed',
               f'{to_editor.display_name} is now the editor for {b.display_title}. Your chapters, contract and '
               'earnings are unchanged.', kind='editor_changed', story=b,
               key=f'editor_changed:{b.pk}:{to_editor.pk}:{now.timestamp():.0f}')
    return books
