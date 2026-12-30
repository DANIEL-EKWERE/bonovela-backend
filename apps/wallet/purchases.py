"""In-app purchases (Google Play / App Store) for coins and the Short Story
Membership, credited only after the store confirms the payment. Coins and
membership never mix: coins don't grant membership and membership adds no
coins."""

from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import stores
from .models import (CoinPackage, FirstPurchaseClaim, MembershipTrial, StorePurchase, StoreSettings, Subscription,
                     SubscriptionPlan, Transaction, Wallet)
from .services import grant_vouchers, wallet_for


def product(product_id):
    """(kind, package or plan, is_first_purchase_offer) for a store product ID."""
    pkg = CoinPackage.objects.filter(product_id=product_id).first()
    if pkg:
        return StorePurchase.KIND_COINS, pkg, False
    pkg = CoinPackage.objects.filter(first_purchase_product_id=product_id).exclude(first_purchase_product_id='').first()
    if pkg:
        return StorePurchase.KIND_COINS, pkg, True
    plan = SubscriptionPlan.objects.filter(product_id=product_id).exclude(product_id='').first()
    if plan:
        return StorePurchase.KIND_MEMBERSHIP, plan, False
    raise ValidationError('Unknown product.')


def first_offer_open(user, package):
    return bool(package.first_purchase_product_id) and (
        not user.is_authenticated or not FirstPurchaseClaim.objects.filter(user=user, package=package).exists())


def record(user, platform, product_id, token):
    """Verify one purchase with the store and credit it once. Returns the
    StorePurchase (an earlier one when this purchase was already credited)."""
    kind, item, first = product(product_id)
    info = stores.verify(platform, product_id, token, subscription=kind == StorePurchase.KIND_MEMBERSHIP)
    return credit(user, platform, product_id, info)


def record_revenuecat(user, product_id):
    """The app bought through RevenueCat: confirm the purchase with
    RevenueCat's API for this account, then credit it once."""
    from . import revenuecat
    kind, _, _ = product(product_id)
    info = revenuecat.confirm(user, product_id, membership=kind == StorePurchase.KIND_MEMBERSHIP)
    return credit(user, info['platform'], product_id, info)


def credit(user, platform, product_id, info):
    """Credit a verified purchase ([info] from the store or RevenueCat) once."""
    kind, item, first = product(product_id)
    if not info['ok']:
        raise ValidationError('The store has not confirmed this payment (it may be pending, cancelled or refunded).')
    done = StorePurchase.objects.filter(order_id=info['order_id']).first()
    if done:
        if done.user_id != user.pk:
            raise ValidationError('This purchase belongs to another account.')
        return done
    return credit_item(user, platform, kind, item, first, info)


def credit_item(user, platform, kind, item, first, info):
    """Credit [item] (a CoinPackage or SubscriptionPlan) for a confirmed
    payment, once per info['order_id']. Shared by the app stores and the
    website (Flutterwave)."""
    try:
        with transaction.atomic():
            from apps.users.referrals import purchase_made
            purchase_made(user)  # a paid purchase makes a referral count
            if kind == StorePurchase.KIND_COINS:
                return _credit_coins(user, platform, item, first, info)
            return _credit_membership(user, platform, item, info)
    except IntegrityError:  # the same purchase arrived twice at once
        return StorePurchase.objects.get(order_id=info['order_id'])


PROVIDERS = {'google': 'google_play', 'apple': 'app_store', 'web': 'flutterwave'}


def _money(platform, item, info):
    """The transaction's money fields: provider, order reference and the USD
    price (the website's own amount; store prices are local, so the item's USD
    price stands in), so Finance reports and refunds can find the purchase."""
    cents = (info['price_micros'] // 10_000 if info.get('currency') == 'USD' and info.get('price_micros') is not None
             else item.price_cents)
    return {'provider': PROVIDERS.get(platform, ''), 'reference': info['order_id'], 'price_cents': cents}


def _credit_coins(user, platform, package, first, info):
    # The first-purchase offer counts once per account; a repeat gets the regular package.
    first = first and not FirstPurchaseClaim.objects.filter(user=user, package=package).exists()
    bonus = package.bonus + (package.first_purchase_bonus if first else 0)
    purchase = StorePurchase.objects.create(
        user=user, platform=platform, product_id=info['product_id'], order_id=info['order_id'],
        original_id=info['original_id'], kind=StorePurchase.KIND_COINS, package=package, first_purchase=first,
        coins=package.coins, bonus=bonus, currency=info['currency'], price_micros=info['price_micros'], raw=info['raw'])
    if first:
        FirstPurchaseClaim.objects.create(user=user, package=package, purchase=purchase)
    wallet = Wallet.objects.select_for_update().get(pk=wallet_for(user).pk)
    wallet.coins += package.coins + bonus
    wallet.save(update_fields=['coins'])
    Transaction.objects.create(
        user=user, kind=Transaction.KIND_TOP_UP, coins=package.coins + bonus, **_money(platform, package, info),
        title=f'Top up {package.coins} coins' + (f' + {bonus} bonus' if bonus else '') + (' (first purchase)' if first else ''))
    grant_vouchers(user, 3, 'Top up')
    return purchase


def _latest_end(user):
    now = timezone.now()
    current = user.subscriptions.filter(ends_at__gt=now).order_by('-ends_at').first()
    return current.ends_at if current else now


def _credit_membership(user, platform, plan, info):
    """Buying while a membership is active extends it: the new time starts
    when the current one ends."""
    purchase = StorePurchase.objects.create(
        user=user, platform=platform, product_id=info['product_id'], order_id=info['order_id'],
        original_id=info['original_id'], kind=StorePurchase.KIND_MEMBERSHIP, plan=plan,
        currency=info['currency'], price_micros=info['price_micros'], expires_at=info['expires_at'],
        auto_renewing=info['auto_renewing'], raw=info['raw'])
    start = _latest_end(user)
    end = max(start + timedelta(days=plan.days), info['expires_at'] or start)
    Subscription.objects.create(user=user, plan=plan, starts_at=start, ends_at=end, source=Subscription.SOURCE_STORE,
                                purchase=purchase)
    Transaction.objects.create(user=user, kind=Transaction.KIND_SUBSCRIPTION, **_money(platform, plan, info),
                               title=f'Short Story Membership \u00b7 {plan.name}')
    return purchase


# The free 24-hour trial is switched off (Dec 2026). Trials already running
# keep their time; no new ones start, from the app or the website.
TRIAL_ENABLED = False


@transaction.atomic
def claim_trial(user):
    """The one free 24-hour Daily Membership. No payment, never renews."""
    if not TRIAL_ENABLED:
        raise ValidationError('The free trial is no longer offered.')
    if MembershipTrial.objects.filter(user=user).exists():
        raise ValidationError('You have already used your free trial.')
    hours = StoreSettings.current().trial_hours
    start = _latest_end(user)
    trial = MembershipTrial.objects.create(user=user, starts_at=start, ends_at=start + timedelta(hours=hours))
    Subscription.objects.create(user=user, plan=None, starts_at=trial.starts_at, ends_at=trial.ends_at,
                                source=Subscription.SOURCE_TRIAL)
    return trial


def status(user):
    """What the reader sees: active plan, expiry, time left, history."""
    now = timezone.now()
    subs = list(user.subscriptions.select_related('plan', 'purchase').order_by('-ends_at')) if user.is_authenticated else []
    active = next((s for s in subs if s.starts_at <= now < s.ends_at), None)
    end = max((s.ends_at for s in subs if s.ends_at > now), default=None)
    renewing = StorePurchase.objects.filter(user=user, kind=StorePurchase.KIND_MEMBERSHIP, auto_renewing=True,
                                            expires_at__gt=now).exists() if user.is_authenticated else False
    return {
        'active': bool(active),
        'plan': (active.plan.name if active.plan else 'Free trial') if active else '',
        'expires_at': end, 'remaining_seconds': int((end - now).total_seconds()) if end else 0,
        'auto_renewing': renewing,
        'trial_available': TRIAL_ENABLED and user.is_authenticated and
        not MembershipTrial.objects.filter(user=user).exists(),
        'history': [{'plan': s.plan.name if s.plan else 'Free trial', 'source': s.get_source_display(),
                     'starts_at': s.starts_at, 'ends_at': s.ends_at} for s in subs[:50]],
    }


def sync_renewals(hours_ahead=1):
    """Auto-renewing memberships about to end (or just ended) are re-checked
    with the store; a renewal the store confirms extends the membership.
    Runs from the scheduled job."""
    now = timezone.now()
    due = (StorePurchase.objects.filter(kind=StorePurchase.KIND_MEMBERSHIP, auto_renewing=True,
                                        expires_at__lte=now + timedelta(hours=hours_ahead),
                                        expires_at__gte=now - timedelta(days=3))
           .select_related('user', 'plan').order_by('original_id', '-expires_at'))
    renewed, seen = 0, set()
    for p in due:
        if p.original_id in seen:
            continue
        seen.add(p.original_id)
        token = p.original_id if p.platform == 'google' else p.order_id
        try:
            before = StorePurchase.objects.filter(user=p.user).count()
            record(p.user, p.platform, p.product_id, token)
            renewed += StorePurchase.objects.filter(user=p.user).count() > before
        except (ValidationError, stores.StoreError):
            # Not renewed (cancelled / payment failed): access ends at expiry.
            StorePurchase.objects.filter(pk=p.pk).update(auto_renewing=False)
    return renewed
