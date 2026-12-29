"""Buying coins and the Short Story Membership on bonovela.com through
Flutterwave, at the website's USD prices. Nothing is credited until
Flutterwave confirms the payment; each payment is credited once, through the
same code as app-store purchases."""

import uuid

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from . import flutterwave, purchases
from .models import CoinPackage, StorePurchase, SubscriptionPlan, WebPayment

CURRENCY = 'USD'


def start(user, kind, item_id):
    """Create the payment and return (payment, item) for the checkout."""
    from .services import wallet_for
    if wallet_for(user).purchases_blocked:
        raise ValidationError('Purchases on this account are paused. Please contact support@bonovela.com.')
    if kind == StorePurchase.KIND_COINS:
        item = CoinPackage.objects.filter(pk=item_id, is_active=True).first()
    elif kind == StorePurchase.KIND_MEMBERSHIP:
        item = SubscriptionPlan.objects.filter(pk=item_id, is_active=True).first()
    else:
        item = None
    if not item or not item.price_cents:
        raise ValidationError('This offer is not available.')
    payment = WebPayment.objects.create(
        user=user, tx_ref=f'BNV-{uuid.uuid4().hex[:20].upper()}', kind=kind, amount_cents=item.price_cents,
        currency=CURRENCY, **({'package': item} if kind == StorePurchase.KIND_COINS else {'plan': item}))
    return payment, item


def confirm(tx_ref, transaction_id):
    """Verify [transaction_id] with Flutterwave and credit its payment once.
    Returns the WebPayment; raises ValidationError when it isn't paid."""
    try:
        data = flutterwave.verify(transaction_id)
    except flutterwave.FlutterwaveError as e:
        raise ValidationError(str(e)) from e
    with transaction.atomic():
        payment = WebPayment.objects.select_for_update().filter(tx_ref=data.get('tx_ref') or '').first()
        if not payment or (tx_ref and payment.tx_ref != tx_ref):
            raise ValidationError('This payment does not match your order.')
        if payment.status == WebPayment.STATUS_PAID:
            return payment
        paid_cents = round(float(data.get('amount') or 0) * 100)
        problem = ('' if data.get('status') == 'successful' else 'The payment was not completed.') or \
            ('' if data.get('currency') == payment.currency else 'The payment was made in the wrong currency.') or \
            ('' if paid_cents >= payment.amount_cents else 'The amount paid is less than the price.')
        if problem:
            if data.get('status') in ('failed', 'cancelled'):
                payment.status, payment.error = WebPayment.STATUS_FAILED, problem
                payment.save(update_fields=['status', 'error'])
            raise ValidationError(problem)
        info = {'ok': True, 'order_id': f'flw-{data["id"]}', 'original_id': payment.tx_ref,
                'product_id': f'web:{payment.kind}:{payment.item.pk if payment.item else ""}',
                'currency': payment.currency, 'price_micros': paid_cents * 10_000, 'raw': data,
                'expires_at': None, 'auto_renewing': False}
        purchase = purchases.credit_item(payment.user, 'web', payment.kind, payment.item, False, info)
        payment.status, payment.purchase = WebPayment.STATUS_PAID, purchase
        payment.flw_transaction_id, payment.paid_at, payment.error = str(data['id']), timezone.now(), ''
        payment.save(update_fields=['status', 'purchase', 'flw_transaction_id', 'paid_at', 'error'])
    return payment
