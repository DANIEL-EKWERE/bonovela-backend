"""Bulk Email: compose → preview (recipient count) → confirm → history."""

import uuid

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render

from apps.editorial import bulk_email, team
from apps.editorial.models import BulkEmail

from .editorial import editor_area


def _history(user):
    qs = BulkEmail.objects.select_related('sender')
    return qs if team.level(user) == team.CE else qs.filter(sender=user)


@editor_area
def bulk_compose(request):
    user, is_chief = request.user, request.level == team.CE
    se_id = request.GET.get('se') if is_chief else None
    authors = bulk_email.eligible_authors(user, se_id=se_id if (se_id or '').isdigit() else None)
    data = {'subject': request.POST.get('subject', ''), 'body': request.POST.get('body', ''),
            'authors': request.POST.getlist('authors')}
    if request.GET.get('template') == 'update' and request.method == 'GET':
        data['subject'], data['body'] = bulk_email.UPDATE_REMINDER
    action = request.POST.get('action')
    if action == 'preview':
        try:
            subject, body, chosen = bulk_email.validate(user, data['subject'], data['body'], data['authors'])
            return render(request, 'dashboard/editorial/bulk_preview.html', {
                'subject': subject, 'body': body, 'chosen': chosen, 'token': uuid.uuid4().hex})
        except ValidationError as e:
            messages.error(request, e.messages[0])
    elif action == 'send':
        try:
            bulk = bulk_email.create(user, data['subject'], data['body'], data['authors'], request.POST.get('token'))
            messages.success(request, f'Sending to {bulk.recipient_count} author(s). Delivery is logged below.')
            return redirect('dashboard:editorial_bulk_detail', bulk.pk)
        except ValidationError as e:
            messages.error(request, e.messages[0])
    return render(request, 'dashboard/editorial/bulk_compose.html', {
        'authors': authors, 'data': data, 'is_chief': is_chief, 'se_id': se_id or '',
        'editors': team.team_editors(user).order_by('pen_name') if is_chief else [],
        'history': _history(user)[:30], 'max': bulk_email.MAX_RECIPIENTS,
    })


@editor_area
def bulk_detail(request, pk):
    bulk = get_object_or_404(_history(request.user), pk=pk)
    if request.method == 'POST' and request.POST.get('action') == 'retry':
        n = bulk_email.retry_failed(request.user, bulk)
        messages.success(request, f'Retrying {n} failed delivery(ies).')
        return redirect('dashboard:editorial_bulk_detail', bulk.pk)
    bulk_email.send_pending(bulk.pk)  # keep a stalled campaign moving
    bulk.refresh_from_db()
    return render(request, 'dashboard/editorial/bulk_detail.html', {
        'bulk': bulk, 'counts': bulk.counts(), 'rows': bulk.recipients.select_related('author')[:1000]})
