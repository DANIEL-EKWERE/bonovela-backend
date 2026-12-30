"""Account deletion.

Personal data is erased; records the law makes us keep (purchases, author
earnings, payouts, signed contracts, tax) stay but no longer identify the
person, because the account itself is scrubbed and switched off.
"""

import hashlib
import logging

from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.db import transaction
from django.utils import timezone

from .models import AccountDeletion, DeviceToken, Follow, IPLog, User

log = logging.getLogger(__name__)

# Roles that close their own account. Staff accounts are closed by an admin.
SELF_SERVICE_ROLES = (User.ROLE_READER, User.ROLE_AUTHOR, User.ROLE_CREATOR)


class _DeleteToken(PasswordResetTokenGenerator):
    """Email-confirmation link for web requests. Stops working once the
    account is switched off or the email changes."""

    key_salt = 'bonovela.delete-account'

    def _make_hash_value(self, user, timestamp):
        return f'{user.pk}{user.email}{user.is_active}{timestamp}'


delete_token = _DeleteToken()


def email_hash(email):
    return hashlib.sha256((email or '').strip().lower().encode()).hexdigest()


def can_self_delete(user):
    return user.is_active and user.role in SELF_SERVICE_ROLES and not (user.is_staff or user.is_superuser)


def review_reasons(user):
    """Why staff must finish this deletion (empty \u2192 delete at once)."""
    from apps.catalog.models import Story
    from apps.wallet.income import balances
    from apps.wallet.models import Payout

    reasons = []
    if Story.objects.filter(author=user, is_signed=True).exists():
        reasons.append('Has signed (contracted) books')
    if user.dramas.exists():
        reasons.append('Has dramas')
    try:
        b = balances(user)
        if b['carry_over'] + b['available'] + b['pending_withdrawal'] + b['this_month'] > 0:
            reasons.append('Has earnings not yet paid out')
    except Exception:  # noqa: BLE001 -- never block a request on a balance error
        log.exception('Balance check failed for user %s', user.pk)
    if Payout.objects.filter(author=user, status__in=Payout.OPEN + (Payout.STATUS_APPROVED,)).exists():
        reasons.append('Has a payout in progress')
    return reasons


def _erase_personal_data(user):
    from apps.catalog.models import Story
    from apps.drama.models import DramaSave, WatchProgress
    from apps.engagement.models import (CheckIn, InboxMessage, LibraryEntry, ReadingProgress, ReadingTime, Report,
                                        Review, ReviewReply, TaskClaim)
    from apps.marketing.models import ReaderActivity, ReaderProfile
    from apps.wallet.models import AutoUnlock, PayoutMethod

    for model, field in [
        (LibraryEntry, 'user'), (ReadingProgress, 'user'), (ReadingTime, 'user'), (ReviewReply, 'user'),
        (Review, 'user'), (InboxMessage, 'user'), (CheckIn, 'user'), (TaskClaim, 'user'), (Report, 'reporter'),
        (DramaSave, 'user'), (WatchProgress, 'user'), (AutoUnlock, 'user'), (PayoutMethod, 'author'),
        (ReaderProfile, 'user'), (ReaderActivity, 'user'), (IPLog, 'user'), (DeviceToken, 'user'),
    ]:
        model.objects.filter(**{field: user}).delete()
    Follow.objects.filter(follower=user).delete()
    Follow.objects.filter(author=user).delete()
    user.liked_reviews.clear()
    # Books that were never signed have no contract to keep.
    Story.objects.filter(author=user, is_signed=False).delete()
    Story.objects.filter(author=user).update(is_removed=True)
    if user.avatar:
        user.avatar.delete(save=False)


def _scrub_account(user):
    user.email = f'deleted-{user.pk}@deleted.invalid'
    user.username = f'deleted_{user.pk}'
    user.first_name = user.last_name = user.about = ''
    user.pen_name = 'Deleted user'
    user.avatar = ''
    user.reader_type = ''
    user.email_verified = user.kyc_verified = False
    user.recruited_by = None
    user.is_active = False
    user.set_unusable_password()
    user.save()


@transaction.atomic
def delete_account(user, *, source, reason='', handled_by=None):
    """Delete [user]'s account or, when staff must step in, switch it off
    and queue it. Returns the AccountDeletion record."""
    if not can_self_delete(user) and handled_by is None:
        raise PermissionError('This account is closed by a Bonovela administrator.')
    record = AccountDeletion.objects.filter(user=user, status=AccountDeletion.STATUS_REVIEW).first()
    if record is None:
        record = AccountDeletion(user=user, email_hash=email_hash(user.email), role=user.role, source=source,
                                 reason=(reason or '')[:1000])
    blockers = [] if handled_by else review_reasons(user)
    if blockers:
        record.status, record.review_reasons = AccountDeletion.STATUS_REVIEW, blockers
        record.save()
        user.is_active = False
        user.save(update_fields=['is_active'])
        return record
    _erase_personal_data(user)
    _scrub_account(user)
    record.status, record.completed_at, record.handled_by = AccountDeletion.STATUS_DONE, timezone.now(), handled_by
    record.save()
    return record
