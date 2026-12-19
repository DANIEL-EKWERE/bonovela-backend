"""One place every part of Bonovela notifies a user: the notification is
saved to their account (app inbox + dashboard bell) and, when asked, an
email from noreply@bonovela.com follows once the action has been saved."""

import logging

from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import InboxMessage

log = logging.getLogger(__name__)


def notify(user, title, body, *, kind='', story=None, url='', key='', email=False, email_subject='',
           email_body='', email_greeting='', button_label='OPEN BONOVELA'):
    """Save a notification for [user]. [key] makes the event happen once:
    a second call with the same key returns None. [email] also sends it by
    email after the surrounding transaction commits (so a failed action
    never emails). Returns the InboxMessage."""
    if key and InboxMessage.objects.filter(user=user, event_key=key).exists():
        return None
    send = bool(email and user.email)
    try:
        with transaction.atomic():
            msg = InboxMessage.objects.create(
                user=user, title=title[:120], body=body, kind=kind, story=story, url=url, event_key=key,
                email_status=InboxMessage.EMAIL_PENDING if send else InboxMessage.EMAIL_NONE)
    except IntegrityError:  # the same event raced in at the same moment
        return None
    if send:
        transaction.on_commit(lambda: _email(msg, email_subject or title, email_body or body, button_label,
                                             email_greeting))
    return msg


def _email(msg, subject, body, button_label, greeting=''):
    from apps.users.emails import send, site
    user = msg.user
    link = site(msg.url) if msg.url.startswith('/') else msg.url
    greeting = greeting or f'Hello {user.first_name or user.display_name},'
    text = f'{greeting}\n\n{body}\n\n{link}\n\nBest regards,\nBonovela Editorial Team'
    ok = send(user.email, subject, 'emails/notification.html', text,
              {'greeting': greeting, 'title': msg.title, 'body': body, 'button_url': link or None,
               'button_label': button_label})
    InboxMessage.objects.filter(pk=msg.pk).update(
        email_status=InboxMessage.EMAIL_SENT if ok else InboxMessage.EMAIL_FAILED)
    return ok


def mark_read(user, ids=None):
    qs = InboxMessage.objects.filter(user=user, is_read=False)
    if ids is not None:
        qs = qs.filter(pk__in=ids)
    return qs.update(is_read=True, read_at=timezone.now())
