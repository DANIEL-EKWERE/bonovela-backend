"""Flutterwave Standard checkout (https://developer.flutterwave.com/docs/flutterwave-standard-1):
create a payment link, send the reader there, then verify the transaction
with Flutterwave before crediting anything. Keys: FLUTTERWAVE_SECRET_KEY
and FLUTTERWAVE_WEBHOOK_HASH (Flutterwave dashboard > Settings)."""

import json
import urllib.error
import urllib.request

from django.conf import settings

API = 'https://api.flutterwave.com/v3'


class FlutterwaveError(Exception):
    pass


def configured():
    return bool(getattr(settings, 'FLUTTERWAVE_SECRET_KEY', ''))


def _call(method, path, payload=None):
    request = urllib.request.Request(
        API + path, data=json.dumps(payload).encode() if payload is not None else None, method=method,
        headers={'Authorization': f'Bearer {settings.FLUTTERWAVE_SECRET_KEY.strip()}',
                 'Content-Type': 'application/json', 'User-Agent': 'Bonovela/1.0'})
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            return json.loads(response.read() or b'{}')
    except urllib.error.HTTPError as e:  # Flutterwave explains the problem in the body
        try:
            message = json.loads(e.read() or b'{}').get('message') or str(e)
        except ValueError:
            message = str(e)
        raise FlutterwaveError(message) from e
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise FlutterwaveError(f"Couldn't reach Flutterwave: {e}") from e


def checkout_link(payment, redirect_url, title, logo=''):
    """The hosted payment page for [payment] (a WebPayment)."""
    user = payment.user
    result = _call('POST', '/payments', {
        'tx_ref': payment.tx_ref,
        'amount': f'{payment.amount_cents / 100:.2f}',
        'currency': payment.currency,
        'redirect_url': redirect_url,
        'customer': {'email': user.email, 'name': user.get_full_name() or user.display_name},
        'customizations': {'title': 'Bonovela', 'description': title, **({'logo': logo} if logo else {})},
        'meta': {'payment_id': payment.pk, 'user_id': user.pk},
    })
    link = (result.get('data') or {}).get('link')
    if result.get('status') != 'success' or not link:
        raise FlutterwaveError(result.get('message') or 'Flutterwave did not return a payment link.')
    return link


def verify(transaction_id):
    """Flutterwave's own record of a transaction: {status, tx_ref, amount, currency, id, ...}."""
    if not str(transaction_id).isdigit():
        raise FlutterwaveError('Unknown transaction.')
    result = _call('GET', f'/transactions/{transaction_id}/verify')
    if result.get('status') != 'success':
        raise FlutterwaveError(result.get('message') or 'Flutterwave could not verify this payment.')
    return result.get('data') or {}
