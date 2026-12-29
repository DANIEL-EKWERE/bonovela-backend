"""Earn Rewards: daily check-in, tasks and daily reading rewards. Shared by
the app's API and the website, so both follow the same rules and limits.
Refusals raise ValidationError with the message to show (and a code)."""

from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.engagement.models import CheckIn, ReadingTime, TaskClaim

from . import services

DAILY_TASKS = {'video': (1, 5), 'visit': (2, 3), 'share': (3, 1)}  # key: (bonus, times per day)
ONE_TIME_TASKS = {'facebook': 3, 'instagram': 3, 'tiktok': 3, 'invite': 50, 'notifications': 10, 'verify_email': 20}
READING_MILESTONES = {30: (5, 0), 60: (10, 1), 120: (20, 1)}  # minutes: (bonus, vouchers)
TASK_NAMES = {'notifications': 'Turn on notifications', 'verify_email': 'Verify your email'}


def task_ready(user, key):
    """'' when [user] may claim one-time task [key], otherwise why not."""
    if key == 'verify_email' and not (user.email_verified or user.provider != 'email'):
        return 'Confirm your email first: open the link we sent you.'
    if key == 'notifications':
        from apps.marketing.models import ReaderProfile
        if not ReaderProfile.objects.filter(user=user, push_consent=True).exists():
            return 'Turn on notifications first.'
    return ''


def streak(user, today=None):
    """(current streak day, checked in today?)"""
    today = today or timezone.localdate()
    last = CheckIn.objects.filter(user=user).first()
    if last and last.date == today:
        return last.streak_day, True
    if last and last.date == today - timedelta(days=1) and last.streak_day < 7:
        return last.streak_day, False
    return 0, False


def summary(user):
    today = timezone.localdate()
    day, checked_in = streak(user, today)
    claims = TaskClaim.objects.filter(user=user)
    minutes = ReadingTime.objects.filter(user=user, date=today).values_list('minutes', flat=True).first() or 0
    return {
        'checkin': {'streak': day, 'checked_in_today': checked_in, 'rewards': settings.BONOVELA['CHECKIN_REWARDS']},
        'daily_tasks': {k: {'bonus': b, 'max': m, 'done': claims.filter(key=k, date=today).count()}
                        for k, (b, m) in DAILY_TASKS.items()},
        'one_time_tasks': {k: {'bonus': b, 'done': claims.filter(key=k, date=None).exists()}
                           for k, b in ONE_TIME_TASKS.items()},
        'reading': {'minutes_today': minutes, 'milestones': [
            {'minutes': m, 'bonus': b, 'vouchers': v, 'claimed': claims.filter(key=f'read_{m}', date=today).exists()}
            for m, (b, v) in READING_MILESTONES.items()
        ]},
    }


@transaction.atomic
def check_in(user):
    """Returns (streak day, bonus)."""
    today = timezone.localdate()
    day, checked_in = streak(user, today)
    if checked_in:
        raise ValidationError('Already checked in today.')
    day += 1
    bonus = settings.BONOVELA['CHECKIN_REWARDS'][day - 1]
    CheckIn.objects.create(user=user, date=today, streak_day=day, bonus=bonus)
    services.grant_bonus(user, bonus, f'Check-in day {day}')
    return day, bonus


@transaction.atomic
def complete_task(user, key):
    """Returns the bonus. Unknown tasks raise ValidationError(code='unknown')."""
    today = timezone.localdate()
    if key in DAILY_TASKS:
        bonus, limit = DAILY_TASKS[key]
        if TaskClaim.objects.filter(user=user, key=key, date=today).count() >= limit:
            raise ValidationError('Done for today.')
        TaskClaim.objects.create(user=user, key=key, date=today, bonus=bonus)
    elif key in ONE_TIME_TASKS:
        bonus = ONE_TIME_TASKS[key]
        if TaskClaim.objects.filter(user=user, key=key, date=None).exists():
            raise ValidationError('Already claimed.')
        why = task_ready(user, key)
        if why:
            raise ValidationError(why, code='not_ready')
        TaskClaim.objects.create(user=user, key=key, date=None, bonus=bonus)
    else:
        raise ValidationError('Unknown task.', code='unknown')
    services.grant_bonus(user, bonus, TASK_NAMES.get(key, key.replace('_', ' ').title()))
    return bonus


def add_reading(user, minutes=1):
    """Reading minutes reported by the reader (app or website)."""
    minutes = max(0, min(int(minutes), 30))
    rt, _ = ReadingTime.objects.get_or_create(user=user, date=timezone.localdate())
    rt.minutes += minutes
    rt.save(update_fields=['minutes'])
    return rt.minutes


@transaction.atomic
def claim_reading(user, minutes):
    """Returns (bonus, vouchers)."""
    if minutes not in READING_MILESTONES:
        raise ValidationError('Unknown milestone.', code='unknown')
    today = timezone.localdate()
    read = ReadingTime.objects.filter(user=user, date=today).values_list('minutes', flat=True).first() or 0
    key = f'read_{minutes}'
    if read < minutes:
        raise ValidationError(f'{minutes - read} more minutes to go.')
    if TaskClaim.objects.filter(user=user, key=key, date=today).exists():
        raise ValidationError('Already claimed today.')
    bonus, vouchers = READING_MILESTONES[minutes]
    TaskClaim.objects.create(user=user, key=key, date=today, bonus=bonus)
    services.grant_bonus(user, bonus, f'Read for {minutes} minutes')
    if vouchers:
        services.grant_vouchers(user, vouchers, 'Reading task')
    return bonus, vouchers
