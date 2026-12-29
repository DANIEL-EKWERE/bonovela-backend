"""Bulk email from editors to signed authors: SEs to the signed authors on
their books, the Chief Editor to any (all, by SE, or picked one by one)."""

import logging
from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from apps.users.models import User

from . import team
from .models import BulkEmail, BulkEmailRecipient

log = logging.getLogger(__name__)

MAX_RECIPIENTS = 1000
DAILY_CAMPAIGNS = {team.SE: 5, team.CE: 20}
BATCH = 50  # emails per sending run (the scheduled job sends the rest)
REPEAT_WINDOW = timedelta(hours=1)

UPDATE_REMINDER = (
    'Important Update \u2013 Please Continue Updating Your Bonovela Book',
    'Hello Dear Author,\n\n'
    'We hope you are doing well.\n\n'
    'This is a friendly reminder to continue updating your signed book on Bonovela.\n\n'
    'Regular chapter updates help keep your readers engaged and allow your story to maintain its activity on the '
    'platform.\n\n'
    'Please log in to your Author Dashboard and continue uploading your available chapters.\n\n'
    'If you have any questions or difficulties, kindly contact your assigned editor.\n\n'
    'Thank you for being part of Bonovela.\n\n'
    'Best regards,\nBonovela Editorial Team',
)


def eligible_authors(editor, se_id=None):
    """Signed authors this editor may email (optionally one SE's, for the CE)."""
    if not (editor.is_editor or editor.is_platform_admin):
        raise PermissionDenied
    books = team.scope_books(editor).filter(is_signed=True)
    if se_id and team.level(editor) == team.CE:
        books = books.filter(editor_id=se_id)
    return (User.objects.filter(stories__in=books, is_active=True, is_suspended=False).exclude(email='')
            .distinct().order_by('pen_name', 'first_name'))


def validate(editor, subject, body, author_ids):
    subject, body = ' '.join((subject or '').split()), (body or '').strip()
    if not subject or not body:
        raise ValidationError('Write a subject and a message.')
    if len(subject) > 150:
        raise ValidationError('Keep the subject under 150 characters.')
    allowed = eligible_authors(editor)
    authors = list(allowed.filter(pk__in=[int(i) for i in author_ids if str(i).isdigit()]))
    if not authors:
        raise ValidationError('Choose at least one signed author.')
    if len(authors) > MAX_RECIPIENTS:
        raise ValidationError(f'Send to at most {MAX_RECIPIENTS:,} authors at once.')
    return subject, body, authors


def can_announce(editor):
    return team.level(editor) == team.CE


@transaction.atomic
def create(editor, subject, body, author_ids, token, announce=False):
    """Confirmed on the preview screen: log the campaign and queue a copy for
    each author. Sending happens in send_pending(). An announcement (Chief
    Editor only) also lands in every author's dashboard notifications."""
    if announce and not can_announce(editor):
        raise PermissionDenied('Only the Chief Editor can send announcements.')
    subject, body, authors = validate(editor, subject, body, author_ids)
    if not token or BulkEmail.objects.filter(token=token).exists():
        raise ValidationError('This email was already sent (or the confirmation expired). Check the history.')
    since = timezone.now() - timedelta(days=1)
    limit = DAILY_CAMPAIGNS[team.level(editor)]
    if BulkEmail.objects.filter(sender=editor, created_at__gte=since).count() >= limit:
        raise ValidationError(f'You can send {limit} bulk emails a day. Try again tomorrow.')
    if BulkEmail.objects.filter(sender=editor, subject=subject, body=body,
                                created_at__gte=timezone.now() - REPEAT_WINDOW).exists():
        raise ValidationError('You sent this same email less than an hour ago.')
    bulk = BulkEmail.objects.create(sender=editor, subject=subject, body=body, recipient_count=len(authors),
                                    token=token, is_announcement=announce)
    seen = set()
    rows = []
    for a in authors:
        if a.email.lower() not in seen:
            seen.add(a.email.lower())
            rows.append(BulkEmailRecipient(bulk=bulk, author=a, email=a.email))
    BulkEmailRecipient.objects.bulk_create(rows)
    if announce:
        from apps.engagement.notify import notify
        for a in authors:  # the email goes out below; this is the in-app copy
            notify(a, subject, body, kind='announcement', key=f'announcement:{bulk.pk}')
    bulk.recipient_count = len(rows)
    bulk.save(update_fields=['recipient_count'])
    transaction.on_commit(lambda: send_pending(bulk.pk))
    return bulk


def send_pending(bulk_id=None, batch=BATCH):
    """Send up to [batch] queued copies (of one campaign, or of any). Each
    author receives their own email: no shared To/CC lists."""
    from django.core.mail import get_connection

    from apps.users.emails import send
    qs = BulkEmailRecipient.objects.filter(status=BulkEmailRecipient.STATUS_PENDING).select_related('bulk__sender')
    if bulk_id:
        qs = qs.filter(bulk_id=bulk_id)
    touched = set()
    rows = list(qs[:batch])
    if not rows:
        return 0
    connection = get_connection()
    try:
        connection.open()
    except Exception:  # noqa: BLE001 -- send() reports each failure
        log.exception('Could not connect to the mail server')
    for r in rows:
        sender = r.bulk.sender
        name = (sender.get_full_name() or sender.display_name) if sender else 'Bonovela'
        ok = send(r.email, r.bulk.subject, 'emails/editor_info.html', r.bulk.body, {'message': r.bulk.body},
                  reply_to=[sender.email] if sender and sender.email else None, from_name=name,
                  connection=connection)
        r.status = BulkEmailRecipient.STATUS_SENT if ok else BulkEmailRecipient.STATUS_FAILED
        r.sent_at = timezone.now() if ok else None
        r.error = '' if ok else 'The mail server did not accept the message (see the server log).'
        r.save(update_fields=['status', 'sent_at', 'error'])
        touched.add(r.bulk_id)
    try:
        connection.close()
    except Exception:  # noqa: BLE001
        pass
    for bid in touched:
        _finish(bid)
    return len(touched)


def _finish(bulk_id):
    bulk = BulkEmail.objects.get(pk=bulk_id)
    c = bulk.counts()
    if c[BulkEmailRecipient.STATUS_PENDING]:
        return
    bulk.status = (BulkEmail.STATUS_SENT if not c[BulkEmailRecipient.STATUS_FAILED] else
                   BulkEmail.STATUS_FAILED if not c[BulkEmailRecipient.STATUS_SENT] else BulkEmail.STATUS_PARTIAL)
    bulk.finished_at = timezone.now()
    bulk.save(update_fields=['status', 'finished_at'])


def retry_failed(editor, bulk):
    if bulk.sender_id != editor.pk and team.level(editor) != team.CE:
        raise PermissionDenied
    n = bulk.recipients.filter(status=BulkEmailRecipient.STATUS_FAILED).update(
        status=BulkEmailRecipient.STATUS_PENDING, error='')
    if n:
        BulkEmail.objects.filter(pk=bulk.pk).update(status=BulkEmail.STATUS_SENDING, finished_at=None)
        send_pending(bulk.pk)
    return n
