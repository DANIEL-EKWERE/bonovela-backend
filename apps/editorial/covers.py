"""Editors change a book's cover (SEs on their books, the CE on any). The
old cover is kept and can be restored; the author is notified."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.urls import reverse

from apps.engagement.notify import notify

from . import team
from .models import CoverChange

MAX_BYTES = 1 * 1024 * 1024
MIN_WIDTH = 300
RATIO = (1.2, 1.8)  # height \u00f7 width: a portrait book cover


def validate(upload):
    """Bonovela's cover rules: .jpg/.png, under 1 MB, portrait, 300px+ wide."""
    if not upload:
        raise ValidationError('Choose a cover image.')
    if getattr(upload, 'content_type', '') not in ('image/jpeg', 'image/png'):
        raise ValidationError('Use a .jpg or .png image.')
    if upload.size > MAX_BYTES:
        raise ValidationError('Covers must be under 1 MB.')
    from PIL import Image
    try:
        with Image.open(upload) as img:
            img.verify()
        upload.seek(0)
        with Image.open(upload) as img:
            width, height = img.size
    except Exception:
        raise ValidationError('That image could not be read.')
    finally:
        upload.seek(0)
    if width < MIN_WIDTH:
        raise ValidationError(f'The cover must be at least {MIN_WIDTH}px wide (this one is {width}px).')
    if not RATIO[0] <= height / width <= RATIO[1]:
        raise ValidationError('Use a portrait book cover (about 3:4 to 2:3, e.g. 600\u00d7800 or 800\u00d71200).')


def _check(editor, story):
    if not (editor.is_editor or editor.is_platform_admin) or not team.can_manage_book(editor, story):
        raise PermissionDenied('Only the book\'s Senior Editor or the Chief Editor can change its cover.')


def _tell_author(story, reason):
    notify(story.author, 'Your Book Cover Has Been Updated',
           f'Your editor has updated the cover of your book, {story.display_title}, on Bonovela. Please visit your '
           'Author Dashboard to view the new cover.' + (f'\n\nReason: {reason}' if reason else ''),
           kind='cover_changed', story=story, url=reverse('dashboard:author_chapters', args=[story.pk]), email=True)


@transaction.atomic
def change_cover(editor, story, upload, reason='', confirmed=False):
    _check(editor, story)
    if not confirmed:
        raise ValidationError('Preview the new cover and confirm it meets Bonovela\'s content requirements.')
    validate(upload)
    change = CoverChange(story=story, editor=editor, old_cover=story.cover.name if story.cover else '',
                         old_cover_index=story.cover_index, reason=(reason or '').strip()[:1000])
    story.cover, story.cover_index = upload, -1
    # Only the cover changes: chapters, contract, words, ratings and earnings are untouched.
    story.save(update_fields=['cover', 'cover_index', 'updated_at'])
    change.new_cover = story.cover.name
    change.save()
    _tell_author(story, change.reason)
    return change


@transaction.atomic
def restore_cover(editor, change, reason=''):
    """Put back the cover a change replaced."""
    story = change.story
    _check(editor, story)
    if not change.old_cover and change.old_cover_index < 0:
        raise ValidationError('There is no earlier cover to restore.')
    back = CoverChange.objects.create(
        story=story, editor=editor, old_cover=story.cover.name if story.cover else '',
        old_cover_index=story.cover_index, new_cover=change.old_cover, restore_of=change,
        reason=(reason or '').strip()[:1000] or 'Restored the previous cover.')
    story.cover, story.cover_index = change.old_cover or None, change.old_cover_index
    story.save(update_fields=['cover', 'cover_index', 'updated_at'])
    _tell_author(story, back.reason)
    return back
