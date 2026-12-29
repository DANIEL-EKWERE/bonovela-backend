"""RevenueCat: the app buys coins and the Short Story Membership through
RevenueCat (Google Play / App Store), logged in with the Bonovela user ID.

Two ways a purchase reaches us, both credited once through
purchases.credit (StorePurchase.order_id is unique):

* the app calls /api/wallet/purchase/ right after buying; we look the
  purchase up with RevenueCat's REST API for the signed-in user (never
  trusting IDs sent by the app);
* RevenueCat's webhook, which also arrives if the app dies after paying,
  and carries renewals, cancellations, expirations and refunds.
"""

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone as dt_tz

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.dateparse import parse_datetime

from .models import StorePurchase
from .stores import StoreError

log = logging.getLogger('revenuecat')

API = 'https://api.revenuecat.com/v1'


def base_id(product_id):
    """Google subscriptions arrive as 'productId:basePlanId'."""
    return (product_id or '').split(':')[0]


def platform_of(store):
    """RevenueCat store name \u2192 StorePurchase.platform ('' = not a paid store)."""
    store = (store or '').upper()
    if store in ('PLAY_STORE', 'GOOGLE'):
        return 'google'
    if store in ('APP_STORE', 'MAC_APP_STORE'):
        return 'apple'
    return ''


def _date(value):
    return parse_datetime(value.replace('Z', '+00:00')) if value else None


def subscriber(app_user_id):
    if not settings.REVENUECAT_SECRET_KEY:
        raise StoreError('RevenueCat is not configured (REVENUECAT_SECRET_KEY).')
    req = urllib.request.Request(f'{API}/subscribers/{urllib.parse.quote(str(app_user_id), safe="")}',
                                 headers={'Authorization': f'Bearer {settings.REVENUECAT_SECRET_KEY}',
                                          'Accept': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read() or b'{}').get('subscriber', {})
    except urllib.error.HTTPError as e:
        log.error('RevenueCat lookup for %s failed: HTTP %s', app_user_id, e.code)
    except Exception:  # noqa: BLE001
        log.exception('RevenueCat lookup for %s failed', app_user_id)
    raise StoreError("Couldn't reach RevenueCat to confirm the purchase. Try again shortly.")


def _price(entry):
    price = entry.get('price') or {}
    amount, currency = price.get('amount'), price.get('currency', '')
    return (int(round(float(amount) * 1_000_000)) if amount is not None else None), currency or ''


def confirm(user, product_id, membership=False):
    """Purchase info for [product_id] on [user]'s RevenueCat account, in the
    shape purchases.credit expects. Raises ValidationError when RevenueCat
    has no such purchase."""
    sub = subscriber(user.pk)
    if membership:
        entry = next((v for k, v in (sub.get('subscriptions') or {}).items() if base_id(k) == product_id), None)
        expires = _date(entry.get('expires_date')) if entry else None
        if not entry or entry.get('refunded_at') or not expires or expires <= datetime.now(dt_tz.utc):
            raise ValidationError('RevenueCat has no active membership for this account yet.')
        micros, currency = _price(entry)
        tx = entry.get('store_transaction_id') or f'rc:{user.pk}:{product_id}:{entry.get("purchase_date", "")}'
        return {'ok': True, 'platform': platform_of(entry.get('store')) or 'google', 'order_id': tx,
                'original_id': entry.get('original_purchase_date', ''), 'product_id': product_id,
                'expires_at': expires, 'auto_renewing': not entry.get('unsubscribe_detected_at'),
                'currency': currency, 'price_micros': None if entry.get('is_sandbox') else micros, 'raw': entry}

    txs = next((v for k, v in (sub.get('non_subscriptions') or {}).items() if base_id(k) == product_id), [])
    txs = [t for t in txs if t.get('store_transaction_id') or t.get('id')]
    if not txs:
        raise ValidationError('RevenueCat has no record of this purchase yet.')
    txs.sort(key=lambda t: t.get('purchase_date') or '')
    ids = [t.get('store_transaction_id') or t.get('id') for t in txs]
    credited = set(StorePurchase.objects.filter(order_id__in=ids).values_list('order_id', flat=True))
    # The newest purchase not credited yet; if all were (the webhook got
    # there first) the newest, which credit() answers idempotently.
    tx = next((t for t, i in reversed(list(zip(txs, ids))) if i not in credited), txs[-1])
    micros, currency = _price(tx)
    return {'ok': True, 'platform': platform_of(tx.get('store')) or 'google',
            'order_id': tx.get('store_transaction_id') or tx.get('id'), 'original_id': tx.get('id', ''),
            'product_id': product_id, 'expires_at': None, 'auto_renewing': False, 'currency': currency,
            'price_micros': None if tx.get('is_sandbox') else micros, 'raw': tx}


# -- Webhook ------------------------------------------------------------------
CREDIT_EVENTS = {'INITIAL_PURCHASE', 'RENEWAL', 'NON_RENEWING_PURCHASE', 'PRODUCT_CHANGE', 'UNCANCELLATION'}


def _user(event):
    from apps.users.models import User
    for uid in [event.get('app_user_id'), *(event.get('aliases') or []), event.get('original_app_user_id')]:
        if uid and str(uid).isdigit():
            user = User.objects.filter(pk=int(uid)).first()
            if user:
                return user
    return None


def _event_info(event, product_id):
    platform = platform_of(event.get('store'))
    sandbox = event.get('environment') == 'SANDBOX'
    amount = event.get('price_in_purchased_currency')
    ms = event.get('expiration_at_ms')
    return {'ok': True, 'platform': platform, 'order_id': event.get('transaction_id') or event.get('id'),
            'original_id': event.get('original_transaction_id', ''), 'product_id': product_id,
            'expires_at': datetime.fromtimestamp(ms / 1000, tz=dt_tz.utc) if ms else None,
            'auto_renewing': event.get('type') != 'NON_RENEWING_PURCHASE',
            'currency': event.get('currency', '') or '',
            'price_micros': None if sandbox or amount is None else int(round(float(amount) * 1_000_000)),
            'raw': event}


def handle(event):
    """Apply one webhook event. Returns a short note for the response."""
    from . import purchases

    kind = event.get('type', '')
    user = _user(event)
    if user is None:
        return 'no matching user'  # e.g. bought before signing in; TRANSFER re-sends it
    product_id = base_id(event.get('new_product_id') or event.get('product_id'))
    if kind in CREDIT_EVENTS or kind == 'TRANSFER':
        info = _event_info(event, product_id)
        if not info['platform'] or not info['order_id']:
            return 'not a paid store purchase'
        try:
            purchases.credit(user, info['platform'], product_id, info)
        except ValidationError as e:
            return e.messages[0]
        return 'credited'
    original = event.get('original_transaction_id') or ''
    chain = StorePurchase.objects.filter(user=user, original_id=original) if original else StorePurchase.objects.none()
    if kind in ('CANCELLATION', 'EXPIRATION', 'BILLING_ISSUE'):
        chain.update(auto_renewing=False)
        if kind == 'CANCELLATION' and event.get('cancel_reason') == 'CUSTOMER_SUPPORT':  # store refund
            from . import reversals
            refunded = StorePurchase.objects.filter(user=user, order_id=event.get('transaction_id')).first()
            if refunded:
                store = 'Google Play' if refunded.platform == 'google' else 'Apple'
                reversals.reverse(refunded, reversals.REFUND, f'Refunded by {store}')
                return 'refunded'
        return 'updated'
    if kind == 'REFUND_REVERSED':  # the store took its refund back
        from . import reversals
        restored = StorePurchase.objects.filter(user=user, order_id=event.get('transaction_id'),
                                                reversed_at__isnull=False).first()
        if restored:
            reversals.restore(restored, note='Refund reversed by the store')
            return 'restored'
        return 'ignored'
    return 'ignored'
