"""The notification centre behind the bell: every notification saved to the
user's account, newest first, with read/unread and mark-as-read."""

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme

from apps.engagement.models import InboxMessage
from apps.engagement.notify import mark_read


@login_required
def notifications(request):
    qs = InboxMessage.objects.filter(user=request.user).select_related('story')
    if request.method == 'POST':
        if request.POST.get('action') == 'read_all':
            mark_read(request.user)
        elif request.POST.get('id', '').isdigit():
            mark_read(request.user, [int(request.POST['id'])])
        return redirect(request.path + ('?unread=1' if request.GET.get('unread') else ''))
    shown = qs.filter(is_read=False) if request.GET.get('unread') else qs
    page = Paginator(shown, 30).get_page(request.GET.get('page'))
    return render(request, 'dashboard/notifications.html', {
        'page': page, 'unread_only': bool(request.GET.get('unread')), 'unread': qs.filter(is_read=False).count(),
    })


@login_required
def open_notification(request, pk):
    """Clicking a notification marks it read and goes where it points."""
    msg = get_object_or_404(InboxMessage, pk=pk, user=request.user)
    mark_read(request.user, [msg.pk])
    if msg.url and url_has_allowed_host_and_scheme(msg.url, allowed_hosts={request.get_host()}):
        return redirect(msg.url)
    return redirect(request.META.get('HTTP_REFERER') or 'dashboard:home')
