"""Author Center on the web — same screens as the app's Author Center."""

import calendar
from datetime import date, datetime, timedelta
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Max, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.catalog.models import Chapter, Genre, Story, Tag, submit_chapter_edit, word_count
from apps.editorial import services as editorial
from apps.editorial.models import ContractApplication
from apps.engagement.models import Review, ReviewReply
from apps.users.models import User
from apps.wallet.models import AuthorEarning, Payout, PayoutMethod
from apps.wallet.services import (WithdrawalError, author_status, place_withdrawal, save_payout_method,
                                  withdrawal_rules)

from ..forms import LANGUAGES, ChapterForm, PayoutForm, StoryBasicsForm, StoryDetailsForm, WithdrawalForm



def author_area(view):
    """Signed-in users only; readers see the 'Become an author' intro."""

    @login_required
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if request.user.role == User.ROLE_READER:
            from apps.users.models import author_policy
            return render(request, 'dashboard/author/intro.html', {'policy': author_policy()})
        return view(request, *args, **kwargs)

    return wrapper


def _story(request, pk):
    return get_object_or_404(Story, pk=pk, author=request.user)


@login_required
@require_POST
def become_author(request):
    """Create the author account once they agree to the Author Policy."""
    if request.POST.get('agree') != 'on':
        messages.error(request, 'Tick "I agree" to the Author Policy to create your author account.')
        return redirect('dashboard:author_stories')
    if request.user.role == User.ROLE_READER:
        request.user.role = User.ROLE_AUTHOR
        request.user.author_policy_agreed_at = timezone.now()
        request.user.save(update_fields=['role', 'author_policy_agreed_at'])
    messages.success(request, 'Welcome, author ✍️ Tap + to start your first story.')
    return redirect('dashboard:author_stories')


def policy(request):
    """The Author Policy, readable by anyone."""
    from apps.users.models import author_policy
    return render(request, 'dashboard/author/policy.html', {'policy': author_policy()})


# ── Home and profile ─────────────────────────────────────────────────────────
@author_area
def home(request):
    """Welcome back: the author's profile and the Author Center menu."""
    from apps.users.ids import author_id
    from apps.users.models import Follow
    from apps.wallet.income import balances
    user = request.user
    return render(request, 'dashboard/author/home.html', {
        'author_id': author_id(user),
        'followers': Follow.objects.filter(author=user).count(),
        'following': Follow.objects.filter(follower=user).count(),
        'stories_n': Story.objects.filter(author=user).count(),
        'income_cents': balances(user)['total'],
        'comments_n': Review.objects.filter(story__author=user, is_hidden=False).count(),
        'withdrawals_n': Payout.objects.filter(author=user).exclude(status=Payout.STATUS_REJECTED).count(),
    })


@author_area
def profile(request):
    """Edit Profile: picture, pen name and about. The email used to register
    and the Author ID can't be changed."""
    from apps.users.ids import author_id
    user = request.user
    if request.method == 'POST':
        pen = request.POST.get('pen_name', '').strip()[:60]
        if not pen:
            messages.error(request, 'Your pen name can\'t be empty.')
            return redirect('dashboard:author_profile')
        user.pen_name, user.about = pen, request.POST.get('about', '').strip()[:200]
        avatar = request.FILES.get('avatar')
        if avatar:
            if avatar.content_type not in ('image/jpeg', 'image/png', 'image/webp') or avatar.size > 1 * 1024 * 1024:
                messages.error(request, 'Use a .jpg, .png or .webp picture under 1 MB.')
                return redirect('dashboard:author_profile')
            user.avatar = avatar
        user.save(update_fields=['pen_name', 'about', 'avatar'])
        messages.success(request, 'Profile saved.')
        return redirect('dashboard:author_home')
    return render(request, 'dashboard/author/profile.html', {'author_id': author_id(user)})


# ── Stories ──────────────────────────────────────────────────────────────────
@author_area
def stories(request):
    qs = (Story.objects.filter(author=request.user)
          .prefetch_related('chapters', 'applications', 'reviews'))
    min_live = settings.BONOVELA['MIN_LIVE_CHAPTERS']
    cards = []
    for s in qs:
        pub = [c for c in s.chapters.all() if c.status == Chapter.STATUS_PUBLISHED]
        app = next(iter(s.applications.all()), None)
        cards.append({
            'story': s,
            'chapters': len(pub),
            'not_live': s.is_signed and not s.is_short and len(pub) < min_live,
            'can_apply': (s.is_info_complete and sum(c.word_count for c in pub) >= settings.BONOVELA['CONTRACT_MIN_WORDS']
                          and not s.contract_cooldown_until),
            'min_live': min_live,
            'words': sum(c.word_count for c in pub),
            'comments': len(s.reviews.all()),
            'application': app,
            'app_view': app.author_view() if app else None,
            'reapply_at': s.contract_cooldown_until,
            'ptr_pending': s.pay_to_read_applications.filter(status='pending').exists(),
            'subscribers': s.shelved_by.count(),
            'locked': sum(1 for c in pub if s.paid_from_chapter and c.number >= s.paid_from_chapter),
        })
    # One book at a time, picked from the cover row (?book=<id>).
    wanted = request.GET.get('book', '')
    selected = next((c for c in cards if str(c['story'].pk) == wanted), cards[0] if cards else None)
    return render(request, 'dashboard/author/stories.html', {'cards': cards, 'sel': selected})


@author_area
@require_POST
def delete_story(request, pk):
    story = _story(request, pk)
    if not story.can_delete:
        messages.error(request, story.lock_reason)
        return redirect('dashboard:author_stories')
    name = story.display_title
    story.delete()
    messages.success(request, f'Deleted "{name}".')
    return redirect('dashboard:author_stories')


@author_area
def story_info(request, pk=None):
    """Novel Information. ?step=1 basics · 2 details · 3 review."""
    story = _story(request, pk) if pk else Story(author=request.user)
    step = int(request.GET.get('step', 1))
    if step > 1 and not story.pk:
        return redirect('dashboard:author_story_new')

    form = None
    if request.method == 'POST' and story.pk and story.under_review:
        messages.error(request, story.lock_reason)
        return redirect('dashboard:author_stories')
    if request.method == 'POST' and story.pk and story.is_signed:
        return _signed_story_edit(request, story, step)
    if request.method == 'POST':
        action = request.POST.get('action', 'next')
        if step == 1:
            form = StoryBasicsForm(request.POST, request.FILES, instance=story)
            if form.is_valid():
                story = form.save()
                if request.FILES.get('cover'):
                    story.cover_index = -1  # an uploaded photo replaces the palette
                    story.save(update_fields=['cover_index'])
                elif request.POST.get('remove_cover'):
                    story.cover.delete(save=True)
                if action == 'skip':
                    messages.success(request, 'Saved. Finish your book information before publishing.')
                    return redirect('dashboard:author_stories')
                if story.has_basics:
                    return redirect(f"{_url('dashboard:author_story_info', story.pk)}?step=2")
                messages.error(request, 'Add a cover, title, audience and content rating to continue.')
        elif step == 2:
            form = StoryDetailsForm(request.POST, instance=story)
            if form.is_valid():
                story = form.save()
                if action != 'back':
                    if story.has_details:
                        return redirect(f"{_url('dashboard:author_story_info', story.pk)}?step=3")
                    messages.error(request, 'Pick a genre and at least one tag.')
            if action == 'back':  # leave without forcing the step to be finished
                return redirect(f"{_url('dashboard:author_story_info', story.pk)}?step=1")
        elif step == 3:
            if action == 'back':
                return redirect(f"{_url('dashboard:author_story_info', story.pk)}?step=2")
            messages.success(request, f'"{story.display_title}" saved.')
            return redirect('dashboard:author_chapters', story.pk)

    if form is None:
        form = StoryBasicsForm(instance=story) if step == 1 else StoryDetailsForm(instance=story)

    tag_groups = []
    for key, label in Tag.GROUP_CHOICES:
        tag_groups.append({'key': key, 'label': label, 'tags': Tag.objects.filter(group=key)})
    selected = set(story.tags.values_list('id', flat=True)) if story.pk else set()
    if request.method == 'POST' and step == 2:
        selected = {int(x) for x in request.POST.getlist('tags') if x.isdigit()}

    return render(request, 'dashboard/author/story_info.html', {
        'story': story,
        'step': step,
        'form': form,
        'palettes': range(8),
        'languages': LANGUAGES,
        'ratings': Story.RATING_CHOICES,
        'rating_info': Story.RATING_INFO,
        'genres': Genre.objects.filter(is_active=True),
        'tag_groups': tag_groups,
        'selected_tags': selected,
        'types': Story.TYPE_CHOICES,
        'synopsis_words': settings.BONOVELA['SYNOPSIS_WORDS'],
    })


def _changed_values(story, form):
    """{field: new value} for what the author changed in a Novel
    Information form (ids for genre and tags)."""
    from apps.catalog.models import StoryRevision
    out = {}
    current = Story.objects.get(pk=story.pk)
    for name in form.changed_data:
        if name not in StoryRevision.FIELDS:
            continue
        value = form.cleaned_data[name]
        if name == 'genre':
            value, old = (value.pk if value else None), current.genre_id
        elif name == 'tags':
            value, old = sorted(t.pk for t in value), sorted(current.tags.values_list('pk', flat=True))
        else:
            old = getattr(current, name)
        if value != old:
            out[name] = value
    return out


def _signed_story_edit(request, story, step):
    """A signed book: the changes wait for the Senior Editor."""
    from apps.catalog.models import submit_story_edit
    action = request.POST.get('action', 'next')
    form_class = StoryBasicsForm if step == 1 else StoryDetailsForm
    form = form_class(request.POST, request.FILES, instance=Story.objects.get(pk=story.pk))
    if step in (1, 2) and action != 'back':
        if not form.is_valid():
            messages.error(request, 'Please check the highlighted fields.')
            return redirect(f"{_url('dashboard:author_story_info', story.pk)}?step={step}")
        rev = submit_story_edit(story, _changed_values(story, form), cover=request.FILES.get('cover'),
                                remove_cover=bool(request.POST.get('remove_cover')))
        if rev:
            messages.success(request, 'Your changes were sent to your Senior Editor. They appear once approved.')
    if action == 'back':
        return redirect(f"{_url('dashboard:author_story_info', story.pk)}?step={max(1, step - 1)}")
    if step < 3 and action != 'skip':
        return redirect(f"{_url('dashboard:author_story_info', story.pk)}?step={step + 1}")
    return redirect('dashboard:author_chapters', story.pk)


def _url(name, *args):
    return reverse(name, args=args)


# ── Chapters ─────────────────────────────────────────────────────────────────
@author_area
def chapters(request, pk):
    story = _story(request, pk)
    tab = request.GET.get('tab', 'draft')
    groups = {
        'draft': [Chapter.STATUS_DRAFT, Chapter.STATUS_SCHEDULED, Chapter.STATUS_REVISION],
        'published': [Chapter.STATUS_PUBLISHED],
        'trash': [Chapter.STATUS_TRASH],
    }
    if tab not in groups:
        tab = 'draft'
    from apps.catalog.models import ChapterRevision
    from django.db.models import Exists, OuterRef
    pending = ChapterRevision.objects.filter(chapter=OuterRef('pk'), status=ChapterRevision.STATUS_PENDING)
    unsent = ChapterRevision.objects.filter(chapter=OuterRef('pk'), status=ChapterRevision.STATUS_DRAFT)
    qs = (story.chapters.filter(status__in=groups[tab])
          .annotate(pending_edit=Exists(pending), unsent_edit=Exists(unsent)).order_by('-number'))
    flagged = [c for c in story.chapters.exclude(status__in=[Chapter.STATUS_PUBLISHED, Chapter.STATUS_TRASH])
               .order_by('number') if c.integrity]
    return render(request, 'dashboard/author/chapters.html', {
        'story': story, 'tab': tab, 'chapters': qs, 'flagged': flagged,
        'application': story.applications.first(),
        'counts': {k: story.chapters.filter(status__in=v).count() for k, v in groups.items()},
        'min_contract_words': settings.BONOVELA['CONTRACT_MIN_WORDS'],
    })


@author_area
@require_POST
def chapter_action(request, pk, chapter_id, action):
    story = _story(request, pk)
    chapter = get_object_or_404(Chapter, pk=chapter_id, story=story)
    if action in ('trash', 'delete') and (story.under_review or (story.is_signed and chapter.status in (
            Chapter.STATUS_PUBLISHED, Chapter.STATUS_TRASH))):
        messages.error(request, story.lock_reason)
        return redirect(request.POST.get('next') or _url('dashboard:author_chapters', story.pk))
    if action == 'publish':
        if not story.is_info_complete:
            messages.error(request, 'Complete your book information before publishing.')
            return redirect(f"{_url('dashboard:author_story_info', story.pk)}?step=1")
        if not chapter.word_count:
            messages.error(request, 'Write something first.')
        else:
            try:
                chapter.publish()
                messages.success(request, f'Chapter {chapter.label} published.')
            except ValidationError as e:
                messages.error(request, e.messages[0])
    elif action == 'trash':
        chapter.move_to_trash()
        messages.success(request, 'Moved to Trash.')
    elif action == 'restore':
        chapter.restore()
        messages.success(request, 'Restored.')
    elif action == 'delete':
        chapter.delete()
        messages.success(request, 'Deleted forever.')
    else:
        raise Http404
    return redirect(request.POST.get('next') or _url('dashboard:author_chapters', story.pk))


@author_area
def chapter_editor(request, pk, chapter_id=None):
    story = _story(request, pk)
    if chapter_id:
        chapter = get_object_or_404(Chapter, pk=chapter_id, story=story)
    else:
        if not story.is_info_complete:
            messages.error(request, 'Complete your book information first.')
            return redirect(f"{_url('dashboard:author_story_info', story.pk)}?step=1")
        last = story.chapters.aggregate(n=Max('number'))['n'] or 0
        chapter = Chapter(story=story, number=last + 1)

    if request.method == 'POST':
        form = ChapterForm(request.POST, instance=chapter)
        if form.is_valid():
            chapter = form.save(commit=False)
            if not request.POST.get('has_note'):
                chapter.note = ''
            action = request.POST.get('action', 'save')
            is_empty = not chapter.title.strip() and not chapter.content.strip()
            if chapter.pk and (story.under_review or (story.is_signed and chapter.status == Chapter.STATUS_PUBLISHED)):
                # Existing chapters of a book under review can't change. A
                # published chapter of a signed book: Save & Exit keeps the
                # change unsent; only Release sends it to the editor.
                original = Chapter.objects.get(pk=chapter.pk)
                try:
                    result = submit_chapter_edit(original, chapter.title, chapter.content, chapter.note,
                                                 publish=action == 'release')
                except ValidationError as e:
                    messages.error(request, e.messages[0])
                    return redirect('dashboard:author_chapters', story.pk)
                note = {'review': 'Your edit was sent to your editor. It goes live once approved.',
                        'draft': 'Your edit is saved but not sent. Open the chapter and press Release to send it '
                                 'to your editor.',
                        'saved': 'Chapter updated.'}.get(result)
                if note:
                    messages.success(request, note)
                return redirect(f"{_url('dashboard:author_chapters', story.pk)}?tab=published")
            if action == 'save':
                if not is_empty:
                    chapter.save()
                    messages.success(request, 'Chapter updated.' if chapter.status == Chapter.STATUS_PUBLISHED
                                     else 'Saved to drafts.')
                return redirect('dashboard:author_chapters', story.pk)
            length_error = Chapter.length_error(word_count(chapter.content))
            if chapter.word_count == 0 and not chapter.content.strip():
                messages.error(request, 'Write something first.')
            elif length_error:
                chapter.save()  # keep the work as a draft
                messages.error(request, length_error)
            elif action == 'release':
                chapter.save()
                try:
                    chapter.publish()
                except ValidationError as e:  # e.g. the Duplicate Content Detector
                    messages.error(request, e.messages[0])
                    return redirect('dashboard:author_chapters', story.pk)
                messages.success(request, f'Chapter {chapter.label} released 🎉')
                return redirect(f"{_url('dashboard:author_chapters', story.pk)}?tab=published")
            elif action == 'schedule':
                raw = request.POST.get('scheduled_for', '')
                try:
                    when = timezone.make_aware(datetime.fromisoformat(raw))
                except ValueError:
                    when = None
                if not when or when <= timezone.now():
                    messages.error(request, 'Pick a time in the future.')
                else:
                    chapter.status, chapter.scheduled_for = Chapter.STATUS_SCHEDULED, when
                    chapter.save()
                    messages.success(request, f'Scheduled for {when:%b %d, %H:%M}.')
                    return redirect('dashboard:author_chapters', story.pk)
    else:
        form = ChapterForm(instance=chapter)
        unsent = chapter.pk and chapter.revisions.filter(status='draft').first()
        if unsent:  # continue the edit the author hasn't released yet
            form = ChapterForm(instance=chapter, initial={'title': unsent.title, 'content': unsent.content,
                                                          'note': unsent.note})
    return render(request, 'dashboard/author/editor.html', {
        'story': story, 'chapter': chapter, 'form': form, 'chapter_words': settings.BONOVELA['CHAPTER_WORDS'],
    })


# ── Statistics & signing ─────────────────────────────────────────────────────
@author_area
def stats(request, pk):
    story = _story(request, pk)
    pub = list(story.published_chapters())
    today = timezone.localdate()
    yesterday = today.toordinal() - 1
    words_yesterday = sum(c.word_count for c in pub if c.published_at and c.published_at.date().toordinal() == yesterday)
    update_days = {c.published_at.date() for c in pub if c.published_at and c.published_at.date().month == today.month
                   and c.published_at.date().year == today.year}
    reviews = story.reviews.all()
    readers = {'female': 0, 'male': 0, 'unknown': 0}
    for entry in story.shelved_by.select_related('user'):
        readers[entry.user.reader_type or 'unknown'] += 1
    total_readers = sum(readers.values()) or 1
    return render(request, 'dashboard/author/stats.html', {
        'story': story,
        'release': [('Word count', words_yesterday, 'yesterday'),
                    ('Ave. chapter length', (sum(c.word_count for c in pub) // len(pub)) if pub else 0, 'all chapters'),
                    ('Updating days', len(update_days), 'this month')],
        'reading': [('Library adds', story.shelved_by.count(), 'accumulated'),
                    ('Views', story.views, 'accumulated'),
                    ('Chapters', len(pub), 'published')],
        'interactive': [('Comments', reviews.count(), 'accumulated'),
                        ('Gifts', story.gifts.count(), 'accumulated'),
                        ('Votes', sum(v.count for v in story.votes.all()), 'accumulated')],
        'gender': [(k.title() if k != 'unknown' else 'Rather not say', round(v * 100 / total_readers)) for k, v in readers.items()],
        'promotions': story.promotions.order_by('-starts_at')[:5],
    })


@author_area
def signing(request, pk):
    """Apply to sign / review & sign the contract."""
    story = _story(request, pk)
    app = story.applications.first()
    published = story.published_chapters().count()
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'completion':
            from apps.editorial.models import CompletionApplication as Completion
            open_ = story.completion_applications.filter(
                status__in=[Completion.STATUS_PENDING, Completion.STATUS_RECOMMENDED]).exists()
            if not story.is_signed or (not story.is_short and story.status != Story.STATUS_COMPLETED):
                messages.error(request, 'Only signed books can apply (long stories once marked Completed).')
            elif open_:
                messages.error(request, 'This book already has a completion review in progress.')
            else:
                Completion.objects.create(story=story, message=request.POST.get('message', '')[:2000])
                messages.success(request, 'Applied! Your editor will review the full manuscript.')
        elif action == 'sign' and app and app.status == ContractApplication.STATUS_CONTRACT_SENT:
            from apps.users.ip import client_ip
            if not request.POST.get('agree'):
                messages.error(request, 'Tick the box to accept the contract terms.')
            else:
                try:
                    editorial.author_sign(app, request.POST.get('signature_name', ''),
                                          request.POST.get('signature_image', ''), ip=client_ip(request))
                    messages.success(request, 'Contract signed ✍️ Bonovela will add its signature shortly.')
                except ValidationError as e:
                    messages.error(request, e.messages[0])
        return redirect('dashboard:author_signing', story.pk)
    completion = story.completion_applications.first()
    from apps.editorial.models import ContractTemplate
    app = story.applications.first()
    # Originality Scanner: books that could apply are screened first.
    originality = None
    if not story.is_signed and not (app and app.is_open) and story.can_apply_for_contract:
        from apps.editorial.integrity import originality_scan
        originality = originality_scan(story)
    return render(request, 'dashboard/author/signing.html', {
        'story': story, 'app': app, 'published': published,
        'contract_text': ContractTemplate.current().render(story, app.get_contract_type_display() if app else ''),
        'originality': originality,
        'contract_parts': app.contract_parts() if app and app.status in _CONTRACT_SHOWN else [],
        'pdf_url': app and app.status in _CONTRACT_SHOWN and ContractTemplate.current().pdf
        and reverse('dashboard:author_contract_pdf', args=[story.pk]),
        'completion': completion,
        'completion_open': completion and completion.status in ('pending', 'recommended'),
        # Short stories can request completion once signed; long stories once marked Completed.
        'can_complete': story.is_signed and not (completion and completion.status in ('pending', 'recommended'))
        and (story.is_short or story.status == Story.STATUS_COMPLETED),
        'min_words': settings.BONOVELA['CONTRACT_MIN_WORDS'],
    })


_CONTRACT_SHOWN = (ContractApplication.STATUS_CONTRACT_SENT, ContractApplication.STATUS_AUTHOR_SIGNED,
                   ContractApplication.STATUS_SIGNED)


@author_area
def contract_pdf(request, pk):
    """The uploaded contract PDF, made out to this author once it was sent."""
    from apps.editorial import contract_pdf as pdfs
    from apps.editorial.models import ContractTemplate

    from .editorial_ce import pdf_response
    story = _story(request, pk)
    app = story.applications.first()
    template = ContractTemplate.current()
    if not (app and app.status in _CONTRACT_SHOWN and template.pdf):
        raise Http404
    return pdf_response(pdfs.build(template, story, app), story)


def _can_start_application(request, story):
    app = story.applications.first()
    if app and (app.is_open or app.status == ContractApplication.STATUS_SIGNED):
        messages.error(request, 'This story already has an open application.')
        return False
    if not story.can_apply_for_contract:
        need = settings.BONOVELA['CONTRACT_MIN_WORDS']
        messages.error(request, f'Complete your book information and publish at least {need:,} words first.')
        return False
    from apps.editorial.integrity import originality_scan
    if not originality_scan(story)['passed']:
        messages.error(request, 'Your book did not pass the originality screening. Fix the chapters listed below, '
                                'then apply again.')
        return False
    return True


@author_area
def contract_application(request, pk):
    """Apply for Contract: personal & ID → address → contract & book →
    review & submit. One form; the steps are shown one at a time."""
    from apps.editorial import geo
    from apps.editorial.forms import ContractApplicationForm, editors_for
    from apps.editorial.history import submit

    story = _story(request, pk)
    if not _can_start_application(request, story):
        return redirect('dashboard:author_signing', story.pk)
    form = ContractApplicationForm(request.POST or None, request.FILES or None, story=story)
    if request.method == 'POST' and form.is_valid():
        submit(story, request, form=form)
        messages.success(request, 'Application submitted. Status: Pending review. Editors usually reply within '
                                  '30 business days.')
        return redirect('dashboard:author_signing', story.pk)
    return render(request, 'dashboard/author/contract.html', {
        'story': story, 'form': form, 'editors': editors_for(story), 'countries': geo.countries(),
        'saved': form.saved, 'fixed_editor': form.editor,
        'saved_country': geo.country_name(form.saved.country) if form.saved else '',
        'saved_state': geo.state_name(form.saved.state) if form.saved else '',
        'step': _form_step(form) if form.errors else 1,
    })


def _form_step(form):
    """The wizard step holding the first error (a returning author's form
    has no personal steps)."""
    step = form.first_error_step()
    return {3: 2, 5: 3}.get(step, 1) if form.saved else min(step, 4)


# ── Discover / Calendar / Comments / Income tabs ─────────────────────────────
@author_area
def discover(request):
    """Writer's Benefits 2026."""
    return render(request, 'dashboard/author/discover.html')


@author_area
def update_calendar(request):
    stories = Story.objects.filter(author=request.user)
    story = stories.filter(pk=request.GET.get('story')).first() or stories.first()
    today = timezone.localdate()
    try:
        y, m = (int(x) for x in request.GET.get('month', today.strftime('%Y-%m')).split('-'))
        month = date(y, m, 1)
    except ValueError:
        month = today.replace(day=1)
    words = {}
    if story:
        for c in story.chapters.filter(status=Chapter.STATUS_PUBLISHED, published_at__year=month.year,
                                       published_at__month=month.month):
            d = timezone.localtime(c.published_at).day
            words[d] = words.get(d, 0) + c.word_count
    days_in = calendar.monthrange(month.year, month.month)[1]
    lead = (month.weekday() + 1) % 7  # Sunday first
    cells = [None] * lead + [
        {'day': d, 'words': words.get(d), 'future': date(month.year, month.month, d) > today} for d in range(1, days_in + 1)
    ]
    prev_m = (month.replace(day=1) - timedelta(days=1)).strftime('%Y-%m')
    next_m = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
    return render(request, 'dashboard/author/calendar.html', {
        'stories': stories, 'story': story, 'month': month, 'cells': cells, 'total': sum(words.values()),
        'prev_month': prev_m, 'next_month': next_m.strftime('%Y-%m') if next_m <= today.replace(day=1) else None,
    })


@author_area
def comments(request):
    stories = Story.objects.filter(author=request.user)
    qs = Review.objects.filter(story__author=request.user, is_hidden=False).select_related('user', 'story', 'chapter')
    if request.GET.get('book'):
        qs = qs.filter(story_id=request.GET['book'])
    if request.GET.get('stars'):
        qs = qs.filter(stars=request.GET['stars'])
    if request.method == 'POST':
        review = get_object_or_404(Review, pk=request.POST.get('review'), story__author=request.user)
        text = request.POST.get('text', '').strip()
        if text:
            ReviewReply.objects.create(review=review, user=request.user, text=text[:1000])
            messages.success(request, 'Reply sent.')
        return redirect(request.get_full_path())
    return render(request, 'dashboard/author/comments.html', {
        'stories': stories, 'reviews': qs.prefetch_related('replies__user')[:200],
        'book': request.GET.get('book', ''), 'stars': request.GET.get('stars', ''),
    })


def _month_arg(request):
    today = timezone.localdate()
    try:
        y, m = (int(x) for x in request.GET.get('month', today.strftime('%Y-%m')).split('-'))
        return date(y, m, 1)
    except ValueError:
        return today.replace(day=1)


@author_area
def income(request):
    """Income: this month's approved earnings per section, Carry over,
    Available to withdraw (and what's pending) and Withdrawal history."""
    from apps.wallet.income import balances
    today = timezone.localdate()
    month = _month_arg(request)
    approved = AuthorEarning.objects.filter(author=request.user, status=AuthorEarning.STATUS_APPROVED)
    in_month = approved.filter(period=month)
    totals = {k: 0 for k, _ in AuthorEarning.TYPE_CHOICES}
    works = {k: set() for k, _ in AuthorEarning.TYPE_CHOICES}
    for e in in_month:
        totals[e.type] += e.amount_cents
        works[e.type].add(e.story_id or f'x{e.pk}')
    bal = balances(request.user)
    labels = dict(AuthorEarning.TYPE_CHOICES)
    cards = [{'key': k, 'label': labels[k], 'cents': totals[k], 'works': len(works[k])}
             for k in AuthorEarning.INCOME_CARDS if k != 'carry_over']
    cards.append({'key': 'carry_over', 'label': labels['carry_over'], 'cents': bal['carry_over'], 'carry': True})
    rules = withdrawal_rules(request.user)

    payout = PayoutMethod.objects.filter(author=request.user).first()
    payout_form = PayoutForm(request.POST or None, instance=payout)
    if request.method == 'POST' and payout_form.is_valid():
        result = save_payout_method(request.user, payout_form.cleaned_data)
        messages.success(request, {'saved': 'Payment info saved.', 'unchanged': 'Nothing changed.',
                                   'pending': 'Your new payment details were sent for approval. Payments go to your '
                                              'current account until they are approved.'}[result])
        return redirect(request.path)

    prev_m = (month - timedelta(days=1)).strftime('%Y-%m')
    next_first = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
    return render(request, 'dashboard/author/income.html', {
        'month': month, 'cards': cards, 'month_total': sum(totals[k] for k in AuthorEarning.MONTHLY_TYPES),
        'total': bal['total'], 'bal': bal, 'payout': payout, 'payout_form': payout_form,
        'prev_month': prev_m, 'next_month': next_first.strftime('%Y-%m') if next_first <= today.replace(day=1) else None,
        'recent': in_month.select_related('story')[:20], 'rules': rules,
        'history_n': Payout.objects.filter(author=request.user).exclude(status=Payout.STATUS_REJECTED).count(),
    })


@author_area
def income_detail(request, kind):
    """Tap a section: every book that earned in the month, with its amount."""
    labels = dict(AuthorEarning.TYPE_CHOICES)
    if kind not in labels or kind == 'carry_over':
        raise Http404
    month = _month_arg(request)
    rows = (AuthorEarning.objects.filter(author=request.user, type=kind, period=month,
                                         status=AuthorEarning.STATUS_APPROVED).select_related('story'))
    books, others = {}, []
    for e in rows:
        if e.story_id:
            b = books.setdefault(e.story_id, {'story': e.story, 'cents': 0, 'length': e.story_length})
            b['cents'] += e.amount_cents
        else:
            others.append(e)
    return render(request, 'dashboard/author/income_detail.html', {
        'kind': kind, 'label': labels[kind], 'month': month, 'books': list(books.values()), 'others': others,
        'total': sum(e.amount_cents for e in rows),
    })


@author_area
def withdraw(request):
    """Place a withdrawal: amount and payment account, checked in the
    "Please Check Your Information" dialog, then placed."""
    rules = withdrawal_rules(request.user)
    method = PayoutMethod.objects.filter(author=request.user).first()
    initial = {'amount': f'{rules["available"] / 100:.2f}'}
    if not method:
        initial.update(email=request.user.email, account_name=request.user.get_full_name())
    form = WithdrawalForm(request.POST or None, instance=method or PayoutMethod(author=request.user), initial=initial)
    if request.method == 'POST' and form.is_valid():
        result = save_payout_method(request.user, form.cleaned_data)
        if result == 'pending':
            messages.info(request, 'Your new payment details were sent for approval; this withdrawal goes to your '
                                   'current account.')
        try:
            p = place_withdrawal(request.user, int(form.cleaned_data['amount'] * 100),
                                 PayoutMethod.objects.filter(author=request.user).first())
        except WithdrawalError as e:
            form.add_error('amount', str(e))
        else:
            messages.success(request, f'Withdrawal of ${p.requested_cents / 100:,.2f} placed. It is scheduled for '
                                      'payment on the 28th.')
            return redirect('dashboard:author_withdrawals')
    return render(request, 'dashboard/author/withdraw.html', {'form': form, 'rules': rules, 'method': method})


@author_area
def withdrawals(request):
    """Withdrawal history: every payment request and its status."""
    rows = list(Payout.objects.filter(author=request.user).exclude(status=Payout.STATUS_REJECTED))
    for p in rows:
        p.author_status = author_status(p)
    current = next((p for p in rows if str(p.pk) == request.GET.get('id')), None)
    return render(request, 'dashboard/author/withdrawals.html', {'rows': rows, 'current': current})


@author_area
def pay_to_read(request, pk):
    """Pay-to-Read Application: choose the first chapter to lock; the
    editor reviews it. Opens at 30,000 published words on a signed book."""
    from apps.editorial.models import PayToReadApplication

    story = _story(request, pk)
    if request.method == 'POST':
        chapter = request.POST.get('chapter', '')
        try:
            editorial.apply_pay_to_read(story, int(chapter) if chapter.isdigit() else 0,
                                        request.POST.get('message', '').strip())
            messages.success(request, 'Pay-to-Read application sent. Status: Pending Review.')
        except ValidationError as e:
            messages.error(request, e.messages[0])
        return redirect('dashboard:author_pay_to_read', story.pk)
    return render(request, 'dashboard/author/pay_to_read.html', {
        'story': story, 'apps': PayToReadApplication.objects.filter(story=story).select_related('decided_by'),
        'chapters': story.published_chapters().order_by('number').values_list('number', 'title'),
        'min_words': story.pay_to_read_min_words,
    })


@author_area
def appeal(request):
    """Appeal a decision (a rejected book, a removal…) to the Chief Editor."""
    from apps.editorial.models import AuthorAppeal
    stories = Story.objects.filter(author=request.user)
    if request.method == 'POST':
        subject = request.POST.get('subject', '').strip()
        message = request.POST.get('message', '').strip()
        if not subject or len(message) < 20:
            messages.error(request, 'Add a subject and explain the decision you are appealing (20+ characters).')
        else:
            AuthorAppeal.objects.create(author=request.user, subject=subject[:120], message=message[:5000],
                                        story=stories.filter(pk=request.POST.get('story') or 0).first())
            messages.success(request, 'Appeal sent. The Chief Editor will review it.')
            return redirect('dashboard:author_appeal')
    return render(request, 'dashboard/author/appeal.html', {
        'stories': stories, 'appeals': AuthorAppeal.objects.filter(author=request.user),
        'story_id': request.GET.get('story', ''),
    })

