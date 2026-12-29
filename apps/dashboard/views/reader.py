"""The reader's side of bonovela.com, like the app's Profile tab: the Me
page (wallet, membership, menu), Library and reading history,
notifications and settings. Same account as the app, so everything is in
sync with the phone."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from apps.catalog.models import Story
from apps.engagement.models import InboxMessage, LibraryEntry, ReadingProgress
from apps.users.models import Follow

from .public import _rated, _site


def _progress_map(user, stories):
    return dict(ReadingProgress.objects.filter(user=user, story__in=stories)
                .values_list('story_id', 'chapter_number'))


@login_required
def me(request):
    from apps.users.ids import reader_id
    from apps.wallet import purchases, rewards
    from apps.wallet.models import Wallet
    user = request.user
    wallet, _ = Wallet.objects.get_or_create(user=user)
    return render(request, 'web/me.html', {
        **_site(), 'reader_id': reader_id(user), 'wallet': wallet,
        'followers': Follow.objects.filter(author=user).count(),
        'following': Follow.objects.filter(follower=user).count(),
        'membership': purchases.status(user),
        'unread': InboxMessage.objects.filter(user=user, is_read=False).count(),
        'shelf_count': LibraryEntry.objects.filter(user=user).count(),
        'is_author': user.is_author,
        'checked_in': rewards.streak(user)[1],
    })


@login_required
def library(request):
    """Library (books on the shelf) and History (books read), newest first."""
    tab = 'history' if request.GET.get('tab') == 'history' else 'library'
    user = request.user
    if tab == 'library':
        ids = list(LibraryEntry.objects.filter(user=user).values_list('story_id', flat=True))
    else:
        ids = list(ReadingProgress.objects.filter(user=user).values_list('story_id', flat=True))
    found = {b.pk: b for b in Story.objects.filter(pk__in=ids).exclude(slug='').select_related('genre')}
    books = _rated(found[i] for i in ids if i in found)
    progress = _progress_map(user, books)
    for b in books:
        b.at_chapter = progress.get(b.pk)
    return render(request, 'web/library.html', {**_site(), 'tab': tab, 'books': books})


@login_required
@require_POST
def shelf(request, slug):
    """Add a book to (or take it off) the Library."""
    story = get_object_or_404(Story.objects.visible_in_app(), slug=slug)
    entry = LibraryEntry.objects.filter(user=request.user, story=story)
    if entry.exists():
        entry.delete()
        messages.success(request, 'Removed from your Library.')
    else:
        LibraryEntry.objects.get_or_create(user=request.user, story=story)
        messages.success(request, 'Added to your Library.')
    return redirect(request.POST.get('next') or reverse('dashboard:public_book', args=[slug]))


@login_required
def inbox(request):
    """Notifications (the app's Inbox). Opening the page marks them read."""
    rows = list(InboxMessage.objects.filter(user=request.user).select_related('story')[:100])
    InboxMessage.objects.filter(user=request.user, is_read=False).update(is_read=True)
    return render(request, 'web/inbox.html', {**_site(), 'rows': rows})


@login_required
def settings_view(request):
    user = request.user
    if request.method == 'POST':
        first, last = request.POST.get('first_name', '').strip(), request.POST.get('last_name', '').strip()
        name = request.POST.get('pen_name', '').strip()
        if not name:
            messages.error(request, 'Choose the name other readers see.')
        else:
            user.first_name, user.last_name = first[:150], last[:150]
            user.pen_name, user.about = name[:60], request.POST.get('about', '').strip()[:500]
            user.save(update_fields=['first_name', 'last_name', 'pen_name', 'about'])
            messages.success(request, 'Profile saved.')
            return redirect('dashboard:reader_settings')
    return render(request, 'web/settings.html', {**_site()})


# -- Top up: coins and Short Story Membership through Flutterwave -----------
@login_required
def store(request):
    from apps.wallet import flutterwave, purchases
    from apps.wallet.models import CoinPackage, SubscriptionPlan, Wallet
    wallet, _ = Wallet.objects.get_or_create(user=request.user)
    return render(request, 'web/store.html', {
        **_site(), 'wallet': wallet, 'ready': flutterwave.configured(),
        'packages': CoinPackage.objects.filter(is_active=True).order_by('order', 'coins'),
        'plans': SubscriptionPlan.objects.filter(is_active=True).order_by('order', 'days'),
        'membership': purchases.status(request.user),
    })


@login_required
@require_POST
def buy(request):
    from django.core.exceptions import ValidationError
    from django.templatetags.static import static

    from apps.wallet import flutterwave, web_payments
    from apps.users.emails import site
    if not flutterwave.configured():
        messages.error(request, 'Payments on the website are not switched on yet. Please top up in the app.')
        return redirect('dashboard:reader_store')
    try:
        payment, item = web_payments.start(request.user, request.POST.get('kind', ''), request.POST.get('item'))
        title = (f'{item.coins} coins' + (f' + {item.bonus} bonus' if item.bonus else '')) \
            if payment.kind == 'coins' else f'Short Story Membership \u00b7 {item.name}'
        link = flutterwave.checkout_link(payment, site(reverse('dashboard:reader_payment_done')), title,
                                         logo=site(static('img/app_icon.png')))
    except (ValidationError, flutterwave.FlutterwaveError) as e:
        messages.error(request, e.messages[0] if isinstance(e, ValidationError) else f'Payment could not start: {e}')
        return redirect('dashboard:reader_store')
    return redirect(link)


@login_required
@require_POST
def trial(request):
    """The one free 24-hour membership, same as in the app."""
    from django.core.exceptions import ValidationError

    from apps.wallet import purchases
    try:
        t = purchases.claim_trial(request.user)
        messages.success(request, f'Free trial started: unlimited short stories until {t.ends_at:%b %d, %H:%M}.')
    except ValidationError as e:
        messages.error(request, e.messages[0])
    return redirect('dashboard:reader_store')


@login_required
def payment_done(request):
    """Flutterwave sends the reader back here (?status=&tx_ref=&transaction_id=)."""
    from django.core.exceptions import ValidationError

    from apps.wallet import web_payments
    from apps.wallet.models import WebPayment
    status, tx_ref = request.GET.get('status', ''), request.GET.get('tx_ref', '')
    mine = WebPayment.objects.filter(user=request.user, tx_ref=tx_ref).first()
    if not mine:
        messages.error(request, 'We could not find this order.')
    elif status == 'cancelled':
        messages.error(request, 'Payment cancelled. You were not charged.')
    else:
        try:
            payment = web_payments.confirm(tx_ref, request.GET.get('transaction_id', ''))
            item = payment.item
            messages.success(request, f'Payment received: {item.coins} coins added to your wallet.' if payment.kind == 'coins'
                             else f'Payment received: Short Story Membership ({item.name}) is active.')
        except ValidationError as e:
            messages.error(request, f'{e.messages[0]} If you were charged, it will be added automatically shortly.')
    return redirect('dashboard:reader_store')


def flutterwave_webhook(request):
    """Flutterwave > Settings > Webhooks. Confirms payments even if the reader
    closed the page before coming back. The secret hash must match."""
    import hmac
    import json

    from django.conf import settings
    from django.core.exceptions import ValidationError
    from django.http import HttpResponse

    from apps.wallet import web_payments
    expected = getattr(settings, 'FLUTTERWAVE_WEBHOOK_HASH', '')
    if request.method != 'POST' or not expected or not hmac.compare_digest(
            request.headers.get('verif-hash', ''), expected):
        return HttpResponse(status=401)
    try:
        body = json.loads(request.body or b'{}')
    except ValueError:
        return HttpResponse(status=400)
    data = body.get('data') or {}
    event = str(body.get('event') or body.get('event.type') or '').lower()
    if 'refund' in event or 'chargeback' in event or 'dispute' in event:
        _flutterwave_reversal(event, data)
        return HttpResponse('ok')
    if data.get('id') and data.get('tx_ref'):
        try:
            web_payments.confirm(data['tx_ref'], data['id'])
        except ValidationError:
            pass  # not paid (yet); Flutterwave tells us again when it is
    return HttpResponse('ok')


def _flutterwave_reversal(event, data):
    """A refund or chargeback from Flutterwave: take back what was bought; a
    chargeback decided in Bonovela's favour gives it back."""
    import logging

    from apps.wallet import reversals
    purchase = None
    for ref in (data.get('tx_ref'), data.get('TransactionRef'), data.get('transaction_id'), data.get('tx_id'),
                data.get('transactionId')):
        purchase = reversals.find(str(ref)) if ref else None
        if purchase:
            break
    if not purchase:
        logging.getLogger(__name__).warning('Flutterwave %s for an unknown payment: %s', event, data)
        return
    status = str(data.get('status') or '').lower()
    if 'chargeback' in event or 'dispute' in event:
        if status in ('declined', 'won', 'reversed') and purchase.reversed_at:
            reversals.restore(purchase, note='Chargeback decided in Bonovela\'s favour')
        elif status not in ('declined', 'won', 'reversed'):
            reversals.reverse(purchase, reversals.DISPUTE, 'Chargeback through Flutterwave')
    elif status not in ('failed', 'cancelled', 'pending'):
        reversals.reverse(purchase, reversals.REFUND, 'Refunded through Flutterwave')


# -- Earn Rewards (the app's Rewards screen) ---------------------------------
INSTAGRAM = 'https://www.instagram.com/bonovela001'


@login_required
def rewards_view(request):
    from django.core.exceptions import ValidationError

    from apps.users import referrals
    from apps.wallet import rewards
    user = request.user
    if request.method == 'POST':
        action = request.POST.get('action', '')
        try:
            if action == 'check_in':
                day, bonus = rewards.check_in(user)
                messages.success(request, f'Checked in \u00b7 day {day}: +{bonus} bonus')
            elif action in ('instagram', 'verify_email'):
                bonus = rewards.complete_task(user, action)
                messages.success(request, f'+{bonus} bonus')
            elif action == 'reading' and request.POST.get('minutes', '').isdigit():
                bonus, vouchers = rewards.claim_reading(user, int(request.POST['minutes']))
                messages.success(request, f'Reading reward: +{bonus} bonus' + (f' and +{vouchers} voucher' if vouchers else ''))
            elif action == 'resend':
                from apps.users.emails import send_verification
                send_verification(user)
                messages.success(request, f'We sent a new confirmation link to {user.email}.')
        except ValidationError as e:
            messages.error(request, e.messages[0])
        return redirect('dashboard:reader_rewards')
    data = rewards.summary(user)
    ci = data['checkin']
    days = [{'day': i + 1, 'bonus': b, 'done': i < ci['streak'],
             'today': i == (ci['streak'] - 1 if ci['checked_in_today'] else ci['streak'])}
            for i, b in enumerate(ci['rewards'])]
    reading = data['reading']
    for m in reading['milestones']:
        m['pct'] = min(100, round(reading['minutes_today'] * 100 / m['minutes']))
        m['ready'] = reading['minutes_today'] >= m['minutes']
    return render(request, 'web/rewards.html', {
        **_site(), 'days': days, 'checkin': ci, 'tasks': data['one_time_tasks'], 'reading': reading,
        'instagram': INSTAGRAM, 'verified': user.email_verified or user.provider != 'email',
        'referral': referrals.status(user),
    })


@login_required
@require_POST
def reading_minute(request):
    """The chapter page reports one minute of reading while the reader stays
    on it (counted at most once every 50 seconds)."""
    from django.core.cache import cache
    from django.http import JsonResponse

    from apps.wallet import rewards
    key = f'web-reading:{request.user.pk}'
    if not cache.add(key, 1, 50):
        return JsonResponse({'counted': False})
    return JsonResponse({'counted': True, 'minutes_today': rewards.add_reading(request.user, 1)})
