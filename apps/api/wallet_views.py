"""Wallet, store, subscription and rewards API."""

from datetime import timedelta

from django.conf import settings
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.response import Response

from apps.wallet import services
from apps.wallet.models import (
    BonusBatch,
    ChapterUnlock,
    CoinPackage,
    GiftItem,
    SubscriptionPlan,
    Transaction,
    VoucherEntry,
)

from . import serializers as s

Auth = [permissions.IsAuthenticated]


def _wallet_data(user):
    w = services.wallet_for(user)
    sub = user.subscriptions.filter(ends_at__gt=timezone.now()).first()
    return {
        'coins': w.coins,
        'bonus': services.bonus_balance(user),
        'vouchers': w.vouchers,
        'plus_until': sub.ends_at if sub else None,
    }


@api_view(['GET'])
@permission_classes(Auth)
def wallet(request):
    return Response(_wallet_data(request.user))


@api_view(['GET'])
@permission_classes(Auth)
def transactions(request):
    """?type=purchases (Transaction History) | expenses (Expense Record, 30 days)."""
    qs = Transaction.objects.filter(user=request.user)
    if request.query_params.get('type') == 'expenses':
        qs = qs.filter(kind__in=[Transaction.KIND_UNLOCK, Transaction.KIND_GIFT],
                       created_at__gte=timezone.now() - timedelta(days=30))
    else:
        qs = qs.exclude(kind__in=[Transaction.KIND_UNLOCK, Transaction.KIND_GIFT])
    return Response(s.TransactionSerializer(qs[:200], many=True).data)


@api_view(['GET'])
@permission_classes(Auth)
def bonus_history(request):
    return Response(s.BonusBatchSerializer(BonusBatch.objects.filter(user=request.user)[:200], many=True).data)


@api_view(['GET'])
@permission_classes(Auth)
def voucher_history(request):
    return Response(s.VoucherEntrySerializer(VoucherEntry.objects.filter(user=request.user)[:200], many=True).data)


@api_view(['GET'])
@permission_classes(Auth)
def unlocked(request):
    """Chapter Unlocked: grouped by book."""
    groups = {}
    for u in ChapterUnlock.objects.filter(user=request.user).select_related('chapter__story').order_by('-created_at'):
        story = u.chapter.story
        g = groups.setdefault(story.id, {'book_id': story.id, 'title': story.display_title, 'chapters': [],
                                          'last_unlock': u.created_at})
        g['chapters'].append(u.chapter.number)
    for g in groups.values():
        g['chapters'].sort()
    return Response(list(groups.values()))


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def store(request):
    return Response({
        'packages': s.CoinPackageSerializer(CoinPackage.objects.filter(is_active=True), many=True,
                                            context={'request': request}).data,
        'plans': s.PlanSerializer(SubscriptionPlan.objects.filter(is_active=True), many=True).data,
        'gifts': s.GiftItemSerializer(GiftItem.objects.all(), many=True).data,
    })


@api_view(['POST'])
@permission_classes(Auth)
def top_up(request):
    """Credits a package. In production, verify `receipt` with Google Play /
    the App Store before calling services.top_up \u2014 until then this endpoint
    only works when DEBUG is on."""
    if not settings.DEBUG:
        return Response({'detail': 'Store receipt verification is not configured.'}, status=501)
    package = get_object_or_404(CoinPackage, pk=request.data.get('package'), is_active=True)
    services.top_up(request.user, package)
    return Response(_wallet_data(request.user))


@api_view(['POST'])
@permission_classes(Auth)
def subscribe(request):
    if not settings.DEBUG:
        return Response({'detail': 'Store receipt verification is not configured.'}, status=501)
    plan = get_object_or_404(SubscriptionPlan, pk=request.data.get('plan'), is_active=True)
    sub = services.subscribe(request.user, plan)
    return Response({'plus_until': sub.ends_at}, status=201)


@api_view(['POST'])
@permission_classes(Auth)
def purchase(request):
    """A purchase made in the app. Through RevenueCat (current app):
    {"platform": "revenuecat", "product_id": "..."}. Direct store
    verification (older app builds): {"platform": "google"|"apple",
    "product_id": "...", "token": purchase token (Google) or transaction ID
    (Apple)}. Verified with the store, then credited once. Safe to repeat
    (e.g. after a crash or when restoring purchases)."""
    from django.core.exceptions import ValidationError

    from apps.wallet import purchases, revenuecat, stores
    platform = request.data.get('platform')
    product_id = revenuecat.base_id(request.data.get('product_id', ''))
    token = str(request.data.get('token', '')).strip()
    if platform == 'revenuecat':  # the app buys through RevenueCat
        if not product_id:
            return Response({'detail': 'product_id is required.'}, status=400)
    elif platform not in ('google', 'apple') or not product_id or not token:
        return Response({'detail': 'platform, product_id and token are required.'}, status=400)
    try:
        p = (purchases.record_revenuecat(request.user, product_id) if platform == 'revenuecat'
             else purchases.record(request.user, platform, product_id, token))
    except ValidationError as e:
        return Response({'detail': e.messages[0], 'code': 'not_confirmed'}, status=400)
    except stores.StoreError as e:
        return Response({'detail': str(e), 'code': 'store_unavailable'}, status=503)
    return Response({'kind': p.kind, 'coins': p.coins, 'bonus': p.bonus, 'first_purchase': p.first_purchase,
                     'wallet': _wallet_data(request.user), 'membership': purchases.status(request.user)})


@api_view(['GET'])
@permission_classes(Auth)
def referral(request):
    """Invite Friends & Earn: {code, link, qualified, required, reward,
    claimable, claimed}."""
    from apps.users import referrals
    return Response(referrals.status(request.user))


@api_view(['POST'])
@permission_classes(Auth)
def referral_claim(request):
    from django.core.exceptions import ValidationError

    from apps.users import referrals
    try:
        bonus = referrals.claim(request.user)
    except ValidationError as e:
        return Response({'detail': e.messages[0], 'code': 'not_claimable'}, status=400)
    return Response({'bonus': bonus, **referrals.status(request.user), 'wallet': _wallet_data(request.user)})


@api_view(['GET'])
@permission_classes(Auth)
def membership(request):
    """Short Story Membership: active plan, expiry, time left, history."""
    from apps.wallet import purchases
    return Response(purchases.status(request.user))


@api_view(['POST'])
@permission_classes(Auth)
def membership_trial(request):
    """Claim the one free 24-hour Daily Membership (never charges)."""
    from django.core.exceptions import ValidationError

    from apps.wallet import purchases
    try:
        purchases.claim_trial(request.user)
    except ValidationError as e:
        return Response({'detail': e.messages[0], 'code': 'trial_used'}, status=400)
    return Response(purchases.status(request.user), status=201)


@api_view(['POST'])
@permission_classes(Auth)
def redeem(request):
    from apps.marketing.services import redeem as redeem_code
    reward, error = redeem_code(request.user, request.data.get('code'))
    if error:
        return Response({'detail': error[0], 'code': error[1]}, status=400)
    return Response(reward)


# -- Rewards ------------------------------------------------------------------
# The rules live in apps.wallet.rewards, shared with the website.
from django.core.exceptions import ValidationError as _Refused  # noqa: E402

from apps.wallet import rewards as _rewards  # noqa: E402

DAILY_TASKS, ONE_TIME_TASKS = _rewards.DAILY_TASKS, _rewards.ONE_TIME_TASKS
READING_MILESTONES = _rewards.READING_MILESTONES


def _refused(e):
    code = getattr(e, 'code', None) or (e.error_list[0].code if getattr(e, 'error_list', None) else None)
    body = {'detail': e.messages[0]}
    if code == 'not_ready':
        body['code'] = 'not_ready'
    return Response(body, status=404 if code == 'unknown' else 400)


@api_view(['GET'])
@permission_classes(Auth)
def rewards(request):
    return Response(_rewards.summary(request.user))


@api_view(['POST'])
@permission_classes(Auth)
def check_in(request):
    try:
        day, bonus = _rewards.check_in(request.user)
    except _Refused as e:
        return _refused(e)
    return Response({'streak': day, 'bonus': bonus})


@api_view(['POST'])
@permission_classes(Auth)
def complete_task(request, key):
    try:
        bonus = _rewards.complete_task(request.user, key)
    except _Refused as e:
        return _refused(e)
    return Response({'bonus': bonus})


@api_view(['POST'])
@permission_classes(Auth)
def reading_time(request):
    """App reports reading minutes (e.g. every minute in the reader)."""
    return Response({'minutes_today': _rewards.add_reading(request.user, request.data.get('minutes', 1))})


@api_view(['POST'])
@permission_classes(Auth)
def claim_reading(request, minutes):
    try:
        bonus, vouchers = _rewards.claim_reading(request.user, minutes)
    except _Refused as e:
        return _refused(e)
    return Response({'bonus': bonus, 'vouchers': vouchers})


@api_view(['POST'])
@authentication_classes([])
@permission_classes([permissions.AllowAny])
def revenuecat_webhook(request):
    """RevenueCat \u2192 Integrations \u2192 Webhooks. Authorization header must equal
    REVENUECAT_WEBHOOK_AUTH. Always 200 for events we can't use, so
    RevenueCat doesn't retry them forever."""
    import hmac

    from django.conf import settings

    from apps.wallet import revenuecat
    expected = settings.REVENUECAT_WEBHOOK_AUTH
    if not expected or not hmac.compare_digest(request.headers.get('Authorization', ''), expected):
        return Response(status=401)
    event = request.data.get('event') or {}
    try:
        note = revenuecat.handle(event)
    except revenuecat.StoreError:
        return Response({'detail': 'try again'}, status=503)
    return Response({'ok': True, 'note': note})
