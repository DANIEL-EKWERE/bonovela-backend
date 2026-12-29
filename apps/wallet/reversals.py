"""Refunds and disputes (chargebacks) of coin and membership purchases, from
Google Play / the App Store (RevenueCat) or Flutterwave (website).

When the money goes back to the reader, so does what they bought: the coins
(as many as are left; a balance never goes below zero) or the membership
time still to come. Each reversal is a resolved case in Finance > Refunds,
the original transaction is marked Reversed (so the money reports stay
right), and the reader gets an inbox message. An account with several
reversals is flagged for Finance, who may block it from buying on the
website. A dispute Bonovela wins is restored."""

from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from . import services
from .models import StorePurchase, Subscription, Transaction, Wallet

FLAG_AFTER = 2  # refunds/disputes on one account before Finance is asked to review it
PROCESSOR = {'google': 'Google Play', 'apple': 'Apple', 'web': 'Flutterwave'}
REFUND, DISPUTE = 'refund', 'chargeback'


def find(reference):
    """A purchase by its store order ID, Flutterwave transaction ID or the
    website order reference (BNV-\u2026)."""
    reference = (reference or '').strip()
    if not reference:
        return None
    from .models import WebPayment
    web = WebPayment.objects.filter(tx_ref__iexact=reference).select_related('purchase').first() or \
        WebPayment.objects.filter(flw_transaction_id=reference).select_related('purchase').first()
    if web:
        return web.purchase
    return StorePurchase.objects.filter(order_id__in=[reference, f'flw-{reference}']).first()


def flagged_readers():
    """Accounts with FLAG_AFTER or more refunds/disputes: [(user, count, blocked)]."""
    from django.db.models import Count
    rows = (StorePurchase.objects.filter(reversed_at__isnull=False).values('user')
            .annotate(n=Count('id')).filter(n__gte=FLAG_AFTER).order_by('-n'))
    from apps.users.models import User
    users = {u.pk: u for u in User.objects.filter(pk__in=[r['user'] for r in rows]).select_related('wallet')}
    return [(users[r['user']], r['n'], getattr(users[r['user']], 'wallet', None) and
             users[r['user']].wallet.purchases_blocked) for r in rows if r['user'] in users]


def _usd_cents(purchase):
    tx = Transaction.objects.filter(user=purchase.user, reference=purchase.order_id).first()
    if tx and tx.price_cents:
        return tx.price_cents
    item = purchase.package or purchase.plan
    return item.price_cents if item else 0


@transaction.atomic
def reverse(purchase, kind=REFUND, note='', by=None):
    """Take back what [purchase] gave. Returns the Finance case, or None if
    it was already reversed (webhooks may arrive more than once)."""
    from apps.finance.models import RefundCase
    p = StorePurchase.objects.select_for_update().get(pk=purchase.pk)
    if p.reversed_at:
        return None
    user, now = p.user, timezone.now()
    what = 'refund' if kind == REFUND else 'dispute'
    if p.kind == StorePurchase.KIND_COINS:
        p.coins_taken = services.remove_coins(user, p.coins + p.bonus, f'Coins taken back ({what} of a top-up)')
        detail = (f'{p.coins_taken} coins were taken back from your wallet'
                  + ('' if p.coins_taken == p.coins + p.bonus else ' (the rest had already been spent)'))
    else:
        p.seconds_taken = _end_membership(user, p, now)
        detail = 'The membership time from this purchase has ended'
    p.status = StorePurchase.STATUS_REFUNDED if kind == REFUND else StorePurchase.STATUS_DISPUTED
    p.reversed_at, p.reversal_note = now, (note or '')[:200]
    p.auto_renewing = False
    p.save(update_fields=['status', 'reversed_at', 'reversal_note', 'coins_taken', 'seconds_taken', 'auto_renewing'])
    Transaction.objects.filter(user=user, reference=p.order_id).update(status=Transaction.STATUS_REVERSED)
    cents = _usd_cents(p)
    item = p.package or p.plan
    label = (f'{p.coins} coins' if p.kind == StorePurchase.KIND_COINS else f'Membership {item.name if item else ""}').strip()
    case = RefundCase.objects.create(
        reader=user, purchase=p, kind=RefundCase.KIND_REFUND if kind == REFUND else RefundCase.KIND_CHARGEBACK,
        reason=(note or f'{PROCESSOR.get(p.platform, "Store")} {what}: {label}')[:160],
        processor=PROCESSOR.get(p.platform, 'Other'), amount_cents=cents, refunded_cents=cents,
        coins_removed=p.coins_taken, status=RefundCase.STATUS_REFUNDED, opened_by=by, decided_by=by, decided_at=now,
        resolution=f'Automatic: {detail.lower()}.'[:200],
        transaction=Transaction.objects.filter(user=user, reference=p.order_id).first())
    from apps.engagement.notify import notify
    notify(user, 'Purchase refunded' if kind == REFUND else 'Payment disputed',
           f'Your payment for {label} was {"refunded" if kind == REFUND else "disputed with your bank"}. {detail}.',
           kind='purchase_reversed', key=f'purchase_reversed:{p.pk}:{now:%Y%m%d%H%M%S}')
    return case


def _end_membership(user, purchase, now):
    """End the membership time this purchase added; later blocks move
    forward so there is no gap. Returns the seconds taken."""
    sub = Subscription.objects.select_for_update().filter(purchase=purchase).first()
    if not sub or sub.ends_at <= now:
        return 0
    cut_from = max(sub.starts_at, now)
    taken = sub.ends_at - cut_from
    old_end = sub.ends_at
    sub.ends_at = cut_from
    sub.save(update_fields=['ends_at'])
    Subscription.objects.filter(user=user, starts_at__gte=old_end).update(
        starts_at=F('starts_at') - taken, ends_at=F('ends_at') - taken)
    return int(taken.total_seconds())


@transaction.atomic
def restore(purchase, by=None, note=''):
    """A dispute Bonovela won (or a refund the store reversed): give back
    what was taken."""
    from apps.finance.models import RefundCase
    p = StorePurchase.objects.select_for_update().get(pk=purchase.pk)
    if not p.reversed_at:
        raise ValidationError('This purchase was not refunded or disputed.')
    user = p.user
    if p.coins_taken:
        wallet = Wallet.objects.select_for_update().get(pk=services.wallet_for(user).pk)
        wallet.coins += p.coins_taken
        wallet.save(update_fields=['coins'])
        Transaction.objects.create(user=user, kind=Transaction.KIND_REWARD, coins=p.coins_taken,
                                   title='Coins returned (dispute resolved)')
    if p.seconds_taken:
        latest = user.subscriptions.filter(ends_at__gt=timezone.now()).order_by('-ends_at').first()
        start = latest.ends_at if latest else timezone.now()
        Subscription.objects.create(user=user, plan=p.plan, starts_at=start,
                                    ends_at=start + timedelta(seconds=p.seconds_taken),
                                    source=Subscription.SOURCE_OTHER)
    Transaction.objects.filter(user=user, reference=p.order_id).update(status=Transaction.STATUS_SUCCEEDED)
    p.status, p.reversed_at = StorePurchase.STATUS_VERIFIED, None
    p.reversal_note = (f'Restored: {note}' if note else 'Restored')[:200]
    p.coins_taken = p.seconds_taken = 0
    p.save(update_fields=['status', 'reversed_at', 'reversal_note', 'coins_taken', 'seconds_taken'])
    RefundCase.objects.filter(purchase=p, status=RefundCase.STATUS_REFUNDED).update(
        status=RefundCase.STATUS_REJECTED, refunded_cents=0, resolution=('Dispute won: restored. ' + note)[:200])
    from apps.engagement.notify import notify
    notify(user, 'Purchase restored', 'The dispute on your payment was resolved: what you bought is back on your '
           'account.', kind='purchase_restored', key=f'purchase_restored:{p.pk}:{timezone.now():%Y%m%d%H%M%S}')
    return p


def set_blocked(user, blocked, reason=''):
    wallet = services.wallet_for(user)
    wallet.purchases_blocked, wallet.block_reason = blocked, (reason or '')[:200] if blocked else ''
    wallet.save(update_fields=['purchases_blocked', 'block_reason'])
    return wallet
