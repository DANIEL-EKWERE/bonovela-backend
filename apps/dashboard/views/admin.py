"""Platform admin dashboard: KPIs, users, books, revenue, reports, store."""

from datetime import timedelta
from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.catalog.models import Chapter, Story
from apps.engagement.models import Report, Review
from apps.users.ids import user_q
from apps.users.models import User
from apps.wallet.models import (AuthorEarning, CoinPackage, GiftItem, RedeemCode, Subscription,
                                SubscriptionPlan, Transaction)

PAID_KINDS = (Transaction.KIND_TOP_UP, Transaction.KIND_SUBSCRIPTION)


def admin_area(view):
    @login_required
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_platform_admin:
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapper


def _cents(qs):
    return qs.aggregate(t=Sum('price_cents'))['t'] or 0


@admin_area
def home(request):
    now = timezone.now()
    week, month = now - timedelta(days=7), now - timedelta(days=30)
    paid = Transaction.objects.filter(kind__in=PAID_KINDS, status='succeeded')

    # Revenue per day for the last 14 days (simple bar chart).
    days = []
    for i in range(13, -1, -1):
        d = (now - timedelta(days=i)).date()
        days.append({'label': d.strftime('%b %d'), 'cents': _cents(paid.filter(created_at__date=d))})
    peak = max((d['cents'] for d in days), default=0) or 1
    for d in days:
        d['pct'] = round(d['cents'] * 100 / peak)

    return render(request, 'dashboard/admin/home.html', {
        'users_total': User.objects.count(),
        'users_week': User.objects.filter(date_joined__gte=week).count(),
        'authors': User.objects.filter(role=User.ROLE_AUTHOR).count(),
        'books_live': Story.objects.visible_in_app().count(),
        'books_total': Story.objects.count(),
        'chapters_week': Chapter.objects.filter(status=Chapter.STATUS_PUBLISHED, published_at__gte=week).count(),
        'revenue_month': _cents(paid.filter(created_at__gte=month)),
        'revenue_total': _cents(paid),
        'subs_active': Subscription.objects.filter(ends_at__gt=now).values('user').distinct().count(),
        'open_reports': Report.objects.filter(is_resolved=False).count(),
        'days': days,
        'top_books': Story.objects.visible_in_app().order_by('-views')[:5],
        'recent_users': User.objects.order_by('-date_joined')[:6],
    })


@admin_area
def users(request):
    qs = User.objects.order_by('-date_joined')
    role = request.GET.get('role', '')
    if role:
        qs = qs.filter(role=role)
    if request.GET.get('suspended'):
        qs = qs.filter(is_suspended=True)
    q = request.GET.get('q', '').strip()
    if q:
        qs = qs.filter(user_q(q) | Q(first_name__icontains=q))
    qs = qs.annotate(n_stories=Count('stories', distinct=True)).select_related('wallet')
    return render(request, 'dashboard/admin/users.html', {
        'users': qs[:200], 'role': role, 'q': q, 'roles': User.ROLE_CHOICES,
        'suspended': bool(request.GET.get('suspended')),
    })


@admin_area
@require_POST
def user_action(request, pk):
    target = get_object_or_404(User, pk=pk)
    action = request.POST.get('action')
    if target == request.user and action in ('suspend', 'role'):
        messages.error(request, "You can't change your own account here.")
    elif action == 'role':
        new = request.POST.get('role')
        if new in dict(User.ROLE_CHOICES):
            target.role = new
            target.save(update_fields=['role'])
            messages.success(request, f'{target.display_name} is now {target.get_role_display()}.')
    elif action == 'edit':
        _edit_user(request, target)
    elif action in ('suspend', 'unsuspend'):
        target.is_suspended = action == 'suspend'
        target.save(update_fields=['is_suspended'])
        messages.success(request, f'{target.display_name} {"suspended" if target.is_suspended else "reinstated"}.')
    return redirect(request.POST.get('next') or 'dashboard:admin_users')


def _edit_user(request, target):
    """Admin edits a user's name, pen name, bio and email. A new email must
    be confirmed again (the activation link goes to the new address)."""
    from django.core.validators import validate_email
    from django.core.exceptions import ValidationError
    data = {k: ' '.join(request.POST.get(k, '').split()) for k in ('first_name', 'last_name', 'pen_name', 'email')}
    email = data['email'].lower()
    try:
        validate_email(email)
    except ValidationError:
        messages.error(request, 'Enter a valid email address.')
        return
    if User.objects.filter(email__iexact=email).exclude(pk=target.pk).exists():
        messages.error(request, f'{email} already belongs to another account.')
        return
    if target.role == User.ROLE_AUTHOR and not data['pen_name']:
        messages.error(request, "An author's pen name can't be empty.")
        return
    target.first_name, target.last_name = data['first_name'][:150], data['last_name'][:150]
    target.pen_name, target.about = data['pen_name'][:60], request.POST.get('about', '').strip()[:500]
    fields = ['first_name', 'last_name', 'pen_name', 'about']
    if email != target.email.lower():
        target.email, target.email_verified = email, False
        fields += ['email', 'email_verified']
    target.save(update_fields=fields)
    note = ' They must confirm the new email next time they sign in.' if 'email' in fields else ''
    messages.success(request, f'{target.display_name} updated.{note}')


@admin_area
def books(request):
    qs = Story.objects.select_related('author', 'genre').annotate(
        published=Count('chapters', filter=Q(chapters__status=Chapter.STATUS_PUBLISHED), distinct=True),
    ).order_by('-updated_at')
    f = request.GET.get('f', 'all')
    filters = {
        'live': Q(pk__in=Story.objects.visible_in_app().values('pk')),
        'unsigned': Q(is_signed=False),
        'removed': Q(is_removed=True),
        'drafts': Q(status=Story.STATUS_DRAFT),
    }
    if f in filters:
        qs = qs.filter(filters[f])
    q = request.GET.get('q', '').strip()
    if q:
        qs = qs.filter(Q(title__icontains=q) | user_q(q, 'author__'))
    return render(request, 'dashboard/admin/books.html', {'books': qs[:200], 'f': f, 'q': q})


@admin_area
@require_POST
def book_action(request, pk):
    story = get_object_or_404(Story, pk=pk)
    action = request.POST.get('action')
    if action in ('remove', 'restore'):
        story.is_removed = action == 'remove'
        story.save(update_fields=['is_removed', 'updated_at'])
        messages.success(request, f'"{story.display_title}" {"removed from" if story.is_removed else "restored to"} the app.')
    return redirect(request.POST.get('next') or 'dashboard:admin_books')


@admin_area
def money(request):
    now = timezone.now()
    month = now - timedelta(days=30)
    kind = request.GET.get('kind', '')
    tx = Transaction.objects.select_related('user', 'story').order_by('-created_at')
    if kind:
        tx = tx.filter(kind=kind)
    paid = Transaction.objects.filter(kind__in=PAID_KINDS, status='succeeded')
    earnings = AuthorEarning.objects.all()
    top_authors = (earnings.values('author__pen_name', 'author__email')
                   .annotate(total=Sum('amount_cents')).order_by('-total')[:8])
    return render(request, 'dashboard/admin/money.html', {
        'tx': tx[:100], 'kind': kind, 'kinds': Transaction.KIND_CHOICES,
        'top_ups': _cents(paid.filter(kind=Transaction.KIND_TOP_UP)),
        'subs': _cents(paid.filter(kind=Transaction.KIND_SUBSCRIPTION)),
        'month': _cents(paid.filter(created_at__gte=month)),
        'owed': earnings.aggregate(t=Sum('amount_cents'))['t'] or 0,
        'coins_spent': -(Transaction.objects.filter(coins__lt=0).aggregate(t=Sum('coins'))['t'] or 0),
        'top_authors': top_authors,
    })


@admin_area
def reports(request):
    tab = request.GET.get('tab', 'open')
    qs = Report.objects.select_related('reporter', 'story', 'reported_user').order_by('-created_at')
    qs = qs.filter(is_resolved=tab != 'open')
    hidden = Review.objects.filter(is_hidden=True).select_related('user', 'story')[:20]
    return render(request, 'dashboard/admin/reports.html', {'reports': qs[:200], 'tab': tab, 'hidden': hidden})


@admin_area
@require_POST
def report_action(request, pk):
    report = get_object_or_404(Report, pk=pk)
    action = request.POST.get('action')
    if action == 'resolve':
        report.is_resolved = True
        report.save(update_fields=['is_resolved'])
        messages.success(request, 'Report resolved.')
    elif action == 'remove_book' and report.story:
        report.story.is_removed = True
        report.story.save(update_fields=['is_removed', 'updated_at'])
        report.is_resolved = True
        report.save(update_fields=['is_resolved'])
        messages.success(request, 'Book removed and report resolved.')
    elif action == 'suspend_user' and report.reported_user and report.reported_user != request.user:
        report.reported_user.is_suspended = True
        report.reported_user.save(update_fields=['is_suspended'])
        report.is_resolved = True
        report.save(update_fields=['is_resolved'])
        messages.success(request, 'User suspended and report resolved.')
    return redirect('dashboard:admin_reports')


def _bands(text):
    """'600-899: 18' per line \u2192 [[600, 899, 18], ...]; checks they don't overlap."""
    import re
    bands = []
    for line in text.splitlines():
        if not line.strip():
            continue
        m = re.fullmatch(r'\s*(\d+)\s*[-\u2013]\s*(\d+)\s*:\s*(\d+)\s*', line)
        if not m:
            raise ValueError(f'Write each band as "600-899: 18" (this line: "{line.strip()}").')
        lo, hi, coins = map(int, m.groups())
        if lo > hi or coins < 1:
            raise ValueError(f'Check the band "{line.strip()}".')
        bands.append([lo, hi, coins])
    bands.sort()
    for a, b in zip(bands, bands[1:]):
        if b[0] <= a[1]:
            raise ValueError(f'Bands {a[0]}\u2013{a[1]} and {b[0]}\u2013{b[1]} overlap.')
    if not bands:
        raise ValueError('Add at least one band.')
    return bands


def _int_field(request, name, default=0):
    v = request.POST.get(name, '').strip()
    return int(v) if v.isdigit() else default


def _cents_field(request, name):
    from decimal import Decimal, InvalidOperation
    try:
        return int(Decimal(request.POST.get(name, '0').strip() or '0') * 100)
    except InvalidOperation:
        return 0


@admin_area
def store(request):
    """Coin packages, Short Story Membership plans, chapter price bands and
    the purchase records. Price changes apply to future purchases only (each
    purchase keeps what it credited)."""
    from apps.wallet.models import ChapterUnlock, MembershipTrial, StorePurchase, StoreSettings
    cfg = StoreSettings.current()
    if request.method == 'POST':
        kind = request.POST.get('kind')
        model = {'package': CoinPackage, 'plan': SubscriptionPlan, 'code': RedeemCode}.get(kind)
        if request.POST.get('action') == 'save' and kind == 'package':
            p = get_object_or_404(CoinPackage, pk=request.POST.get('id')) if request.POST.get('id') else CoinPackage()
            p.coins, p.bonus = _int_field(request, 'coins', p.coins or 0), _int_field(request, 'bonus')
            p.first_purchase_bonus = _int_field(request, 'first_purchase_bonus')
            p.product_id = request.POST.get('product_id', '').strip()
            p.first_purchase_product_id = request.POST.get('first_purchase_product_id', '').strip()
            p.local_price_note = request.POST.get('local_price_note', '').strip()[:60]
            p.tag = request.POST.get('tag', '').strip()[:30]
            p.price_cents = _cents_field(request, 'price')
            if not p.coins or not p.product_id:
                messages.error(request, 'A package needs coins and a store product ID.')
            else:
                p.save()
                messages.success(request, f'{p.coins}-coin package saved. It applies to new purchases.')
        elif request.POST.get('action') == 'save' and kind == 'plan':
            p = get_object_or_404(SubscriptionPlan, pk=request.POST.get('id'))
            p.name = request.POST.get('name', p.name).strip()[:40] or p.name
            p.days = _int_field(request, 'days', p.days) or p.days
            p.product_id = request.POST.get('product_id', '').strip()
            p.local_price_note = request.POST.get('local_price_note', '').strip()[:60]
            p.price_cents = _cents_field(request, 'price')
            p.save()
            messages.success(request, f'{p.name} plan saved. It applies to new purchases.')
        elif kind == 'bands':
            try:
                cfg.chapter_price_bands = _bands(request.POST.get('bands', ''))
                cfg.trial_hours = _int_field(request, 'trial_hours', cfg.trial_hours) or cfg.trial_hours
                cfg.save()
                messages.success(request, 'Chapter prices saved. Chapters already unlocked are not affected.')
            except ValueError as e:
                messages.error(request, str(e))
        elif model:
            obj = get_object_or_404(model, pk=request.POST.get('id'))
            obj.is_active = not obj.is_active
            obj.save(update_fields=['is_active'])
            messages.success(request, f'{obj} {"enabled" if obj.is_active else "disabled"}.')
        return redirect(request.get_full_path())
    reader = None
    q = request.GET.get('q', '').strip()
    if q:
        reader = User.objects.filter(user_q(q) | Q(email__iexact=q)).select_related('wallet').first()
    from apps.wallet import purchases as purchase_rules
    from apps.wallet.services import bonus_balance
    return render(request, 'dashboard/admin/store.html', {
        'packages': CoinPackage.objects.all(),
        'plans': SubscriptionPlan.objects.all(),
        'gifts': GiftItem.objects.all(),
        'codes': RedeemCode.objects.annotate(n_uses=Count('redeemed_by')),
        'bands_text': '\n'.join(f'{lo}-{hi}: {coins}' for lo, hi, coins in cfg.bands()),
        'trial_hours': cfg.trial_hours,
        'purchases': StorePurchase.objects.select_related('user', 'package', 'plan')[:50],
        'trials': MembershipTrial.objects.select_related('user').order_by('-starts_at')[:20],
        'trial_count': MembershipTrial.objects.count(),
        'unlocks': ChapterUnlock.objects.select_related('user', 'chapter__story').order_by('-created_at')[:20],
        'q': q, 'reader': reader,
        'reader_info': reader and {
            'bonus': bonus_balance(reader), 'membership': purchase_rules.status(reader),
            'purchases': reader.store_purchases.all()[:20],
            'unlocks': reader.unlocks.select_related('chapter__story').order_by('-created_at')[:20],
        },
    })
