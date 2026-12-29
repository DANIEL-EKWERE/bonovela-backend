"""Verify Google Play and App Store purchases with the stores' servers.

Each function returns a dict describing the purchase as the store reports it:
{order_id, original_id, product_id, ok, expires_at, auto_renewing, currency,
price_micros, raw}. `ok` is False for cancelled, pending, refunded or unpaid
purchases \u2014 those are never credited. Raises StoreError when the store can't
be reached or isn't configured."""

import base64
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone as dt_tz

from django.conf import settings

GOOGLE_API = 'https://androidpublisher.googleapis.com/androidpublisher/v3/applications'
GOOGLE_TOKEN_URL = 'https://oauth2.googleapis.com/token'
APPLE_API = 'https://api.storekit.itunes.apple.com/inApps/v1'
APPLE_SANDBOX_API = 'https://api.storekit-sandbox.itunes.apple.com/inApps/v1'

_google_token = {'value': '', 'expires': 0}


class StoreError(Exception):
    pass


def _http(url, *, data=None, headers=None, method=None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read()
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors='replace')[:300]
        raise StoreError(f'Store answered {e.code}: {detail}') from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise StoreError(f'Could not reach the store: {e}') from e


def _ms(value):
    return datetime.fromtimestamp(int(value) / 1000, tz=dt_tz.utc) if value else None


# -- Google Play --------------------------------------------------------------
def _google_credentials():
    raw = settings.GOOGLE_PLAY_SERVICE_ACCOUNT.strip()
    if not raw:
        raise StoreError('Google Play purchase checking is not configured (GOOGLE_PLAY_SERVICE_ACCOUNT).')
    if not raw.startswith('{'):
        with open(raw) as f:
            raw = f.read()
    return json.loads(raw)


def _google_access_token():
    if _google_token['value'] and _google_token['expires'] > time.time() + 60:
        return _google_token['value']
    import jwt
    creds = _google_credentials()
    now = int(time.time())
    assertion = jwt.encode({'iss': creds['client_email'], 'scope': 'https://www.googleapis.com/auth/androidpublisher',
                            'aud': GOOGLE_TOKEN_URL, 'iat': now, 'exp': now + 3600},
                           creds['private_key'], algorithm='RS256')
    data = urllib.parse.urlencode({'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer',
                                   'assertion': assertion}).encode()
    answer = _http(GOOGLE_TOKEN_URL, data=data, headers={'Content-Type': 'application/x-www-form-urlencoded'})
    _google_token.update(value=answer['access_token'], expires=now + int(answer.get('expires_in', 3600)))
    return _google_token['value']


def _google_get(path):
    pkg = urllib.parse.quote(settings.GOOGLE_PLAY_PACKAGE_NAME)
    return _http(f'{GOOGLE_API}/{pkg}/{path}', headers={'Authorization': f'Bearer {_google_access_token()}'})


def google_product(product_id, token):
    """A one-time product (coins)."""
    p = _google_get(f'purchases/products/{urllib.parse.quote(product_id)}/tokens/{urllib.parse.quote(token)}')
    return {'order_id': p.get('orderId') or token, 'original_id': token, 'product_id': product_id,
            # purchaseState 0 = purchased (1 cancelled, 2 pending)
            'ok': p.get('purchaseState') == 0, 'expires_at': None, 'auto_renewing': False,
            'currency': p.get('regionCode', ''), 'price_micros': None, 'raw': p}


def google_subscription(product_id, token):
    """A subscription (Short Story Membership), via subscriptionsv2."""
    p = _google_get(f'purchases/subscriptionsv2/tokens/{urllib.parse.quote(token)}')
    items = [i for i in p.get('lineItems', []) if i.get('productId') == product_id] or p.get('lineItems', [])
    item = items[0] if items else {}
    expiry = item.get('expiryTime')
    expires = datetime.fromisoformat(expiry.replace('Z', '+00:00')) if expiry else None
    state = p.get('subscriptionState', '')
    return {'order_id': p.get('latestOrderId') or token, 'original_id': token, 'product_id': item.get('productId', product_id),
            'ok': state in ('SUBSCRIPTION_STATE_ACTIVE', 'SUBSCRIPTION_STATE_IN_GRACE_PERIOD') and bool(expires),
            'expires_at': expires, 'auto_renewing': bool(item.get('autoRenewingPlan', {}).get('autoRenewEnabled')),
            'currency': '', 'price_micros': None, 'raw': p}


# -- App Store ----------------------------------------------------------------
def _apple_jwt():
    import jwt
    if not (settings.APPLE_ISSUER_ID and settings.APPLE_KEY_ID and settings.APPLE_PRIVATE_KEY):
        raise StoreError('App Store purchase checking is not configured (APPLE_ISSUER_ID / KEY_ID / PRIVATE_KEY).')
    key = settings.APPLE_PRIVATE_KEY
    if not key.lstrip().startswith('-----'):
        with open(key) as f:
            key = f.read()
    now = int(time.time())
    return jwt.encode({'iss': settings.APPLE_ISSUER_ID, 'iat': now, 'exp': now + 1200, 'aud': 'appstoreconnect-v1',
                       'bid': settings.APPLE_BUNDLE_ID}, key, algorithm='ES256',
                      headers={'kid': settings.APPLE_KEY_ID, 'typ': 'JWT'})


def _payload(jws):
    """The claims of a JWS Apple returned to us over its authenticated API."""
    part = jws.split('.')[1]
    return json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))


def _apple_get(path):
    base = APPLE_SANDBOX_API if settings.APPLE_SANDBOX else APPLE_API
    return _http(f'{base}/{path}', headers={'Authorization': f'Bearer {_apple_jwt()}'})


def _apple_tx(info, product_id):
    return {'order_id': str(info.get('transactionId')), 'original_id': str(info.get('originalTransactionId', '')),
            'product_id': info.get('productId', product_id),
            'ok': info.get('bundleId') == settings.APPLE_BUNDLE_ID and not info.get('revocationDate')
            and (not info.get('expiresDate') or _ms(info['expiresDate']) > datetime.now(dt_tz.utc)),
            'expires_at': _ms(info.get('expiresDate')), 'auto_renewing': False,
            'currency': info.get('currency', ''),
            'price_micros': int(info['price']) * 1000 if info.get('price') is not None else None, 'raw': info}


def apple_product(product_id, transaction_id):
    info = _payload(_apple_get(f'transactions/{urllib.parse.quote(str(transaction_id))}')['signedTransactionInfo'])
    return _apple_tx(info, product_id)


def apple_subscription(product_id, transaction_id):
    """The latest transaction of the subscription [transaction_id] belongs to."""
    info = _payload(_apple_get(f'transactions/{urllib.parse.quote(str(transaction_id))}')['signedTransactionInfo'])
    status = _apple_get(f'subscriptions/{urllib.parse.quote(str(info.get("originalTransactionId", transaction_id)))}')
    latest, renewing = info, False
    for group in status.get('data', []):
        for tx in group.get('lastTransactions', []):
            candidate = _payload(tx['signedTransactionInfo'])
            if candidate.get('expiresDate', 0) >= latest.get('expiresDate', 0):
                latest = candidate
                renewal = _payload(tx['signedRenewalInfo']) if tx.get('signedRenewalInfo') else {}
                renewing = renewal.get('autoRenewStatus') == 1
    out = _apple_tx(latest, product_id)
    out['auto_renewing'] = renewing
    return out


def verify(platform, product_id, token, subscription=False):
    fn = {('google', False): google_product, ('google', True): google_subscription,
          ('apple', False): apple_product, ('apple', True): apple_subscription}.get((platform, subscription))
    if not fn:
        raise StoreError('Unknown store.')
    return fn(product_id, token)
