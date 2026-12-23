"""Book views: each reader (account, app device or visitor) counts once per book."""
from django.db import IntegrityError, transaction
from django.db.models import F

from apps.users.ip import client_ip

from .models import Story, StoryView


def viewer_key(request):
    if request.user.is_authenticated:
        return f'u{request.user.pk}'
    device = (request.headers.get('X-Device-Id') or '').strip()[:64]
    if device:
        return f'd{device}'
    ip = client_ip(request)
    return f'ip{ip}' if ip else ''


def count_view(request, story):
    """Adds one to [story]'s views the first time this reader opens it."""
    key = viewer_key(request)
    if not key:
        return False
    try:
        with transaction.atomic():
            _, created = StoryView.objects.get_or_create(story=story, viewer=key)
    except IntegrityError:  # the same reader opened it twice at once
        return False
    if created:
        Story.objects.filter(pk=story.pk).update(views=F('views') + 1)
    return created
