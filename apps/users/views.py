"""Public account-deletion pages (the link given to Google Play).

/account/delete/            explains what happens and asks for the email
/account/delete/<uid>/<t>/  link from the confirmation email; confirms

The email step proves the request comes from the account owner, and works
for every sign-in method (email, Google, Apple, Facebook).
"""

from django.core.cache import cache
from django.shortcuts import render
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from . import emails
from .deletion import can_self_delete, delete_account, delete_token
from .models import AccountDeletion, User


def _send_confirmation(user):
    url = emails.site(reverse('account_delete_confirm',
                              args=[urlsafe_base64_encode(force_bytes(user.pk)), delete_token.make_token(user)]))
    name = user.first_name or user.display_name
    return emails.send(
        user.email, 'Confirm your Bonovela account deletion', 'emails/delete_account.html',
        f'Hi {name},\n\nWe received a request to delete your Bonovela account. To confirm, open:\n{url}\n\n'
        'If you did not ask for this, ignore this email and nothing will change.',
        {'name': name, 'button_url': url, 'button_label': 'CONFIRM ACCOUNT DELETION'},
    )


@require_http_methods(['GET', 'POST'])
def delete_request(request):
    sent = False
    if request.method == 'POST':
        email = request.POST.get('email', '').strip().lower()
        if email:
            user = User.objects.filter(email__iexact=email, is_active=True).first()
            # One email per address every 10 minutes.
            if user and can_self_delete(user) and cache.add(f'acct-del:{email}', 1, 600):
                _send_confirmation(user)
        # Same answer whether or not the account exists.
        sent = True
    return render(request, 'legal/account_delete.html', {'sent': sent})


@require_http_methods(['GET', 'POST'])
def delete_confirm(request, uidb64, token):
    try:
        user = User.objects.get(pk=force_str(urlsafe_base64_decode(uidb64)))
    except (User.DoesNotExist, ValueError, TypeError, OverflowError):
        user = None
    valid = bool(user and delete_token.check_token(user, token) and can_self_delete(user))
    record = None
    if valid and request.method == 'POST' and request.POST.get('confirm') == 'yes':
        record = delete_account(user, source='web', reason=request.POST.get('reason', ''))
        valid = False
    return render(request, 'legal/account_delete_confirm.html', {
        'valid': valid, 'record': record, 'name': user.display_name if valid else '',
        'review': record and record.status == AccountDeletion.STATUS_REVIEW,
    })
