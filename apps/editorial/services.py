"""Editorial workflow transitions. Each step checks the editor's role and
notifies the author through their inbox."""

import re
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from apps.engagement.models import InboxMessage
from apps.users.models import User
from apps.wallet.models import AuthorEarning

from .models import ContractApplication as App
from .models import PayToReadApplication, Promotion, PromotionRequest, Shelf, ShelfBook, ShelfCategory


def _require(editor, *roles):
    if not (editor.role in roles or editor.is_platform_admin):
        raise PermissionDenied('Your role cannot do this.')


def _require_status(app, *statuses):
    if app.status not in statuses:
        raise ValidationError(f'Application is "{app.get_status_display()}".')


def _notify(story, title, body, *, kind='', url='', key='', email=False, email_subject=''):
    from apps.engagement.notify import notify
    return notify(story.author, title, body, kind=kind, story=story, url=url, key=key, email=email,
                  email_subject=email_subject)


def _signing_url(story):
    from django.urls import reverse
    return reverse('dashboard:author_signing', args=[story.pk])


def _who(editor):
    """'Senior Editor' / 'Chief Editor' for the author's notification."""
    from . import team
    return 'Chief Editor' if team.level(editor) == team.CE else 'Senior Editor'


def log_event(app, action, actor=None, reason='', from_status=''):
    """Record one step in the contract history."""
    from .models import ContractEvent
    return ContractEvent.objects.create(application=app, action=action, actor=actor,
                                        actor_role=actor.get_role_display() if actor else '', reason=reason,
                                        from_status=from_status, to_status=app.status)


def _require_reason(reason):
    reason = (reason or '').strip()
    if not reason:
        raise ValidationError('Give a reason: the author sees it.')
    return reason


def _require_team(app, editor):
    """An SE acts only on books in their team; the CE on every book."""
    from . import team
    if not team.can_manage_book(editor, app.story):
        raise PermissionDenied('This book is not assigned to your team.')


def notify_approved(app):
    story = app.story
    _notify(story, 'Book Approved for Contract',
            f'Congratulations! Your book, {story.display_title}, has been approved for a publishing contract on '
            'Bonovela. Please proceed to review and sign your contract.',
            kind='contract_approved', url=_signing_url(story), key=f'contract_approved:{app.pk}', email=True)


def notify_declined(app, editor, reason):
    story = app.story
    _notify(story, 'Contract Application Declined',
            f'Your contract application for {story.display_title} has been declined by your editor.\n\n'
            f'Reason: {reason or app.feedback}\n\nReview the feedback in your Author Dashboard, make the '
            'corrections and apply again.',
            kind='contract_declined', url=_signing_url(story), key=f'contract_declined:{app.pk}', email=True)


def _mark_rejected(app, editor, reason):
    app.rejected_by, app.rejected_at, app.rejection_reason = editor, timezone.now(), reason


# -- Contract applications ----------------------------------------------------
@transaction.atomic
def se_decide(app, editor, decision: str, feedback: str = ''):
    """Senior Editor reviews the application: approve (\u2192 CE), revise, or reject."""
    _require(editor, User.ROLE_SE, User.ROLE_CE)
    _require_status(app, App.STATUS_PENDING)
    before = app.status
    app.se = editor
    app.feedback = feedback
    if decision == 'approve':
        app.status = App.STATUS_SE_APPROVED
    elif decision == 'revise':
        app.status = App.STATUS_REVISION
        _mark_rejected(app, editor, feedback)
    elif decision == 'reject':
        # No reason written: the author gets the standard rejection message.
        app.status = App.STATUS_REJECTED
        app.feedback = feedback or App.AUTO_REJECTION
        _mark_rejected(app, editor, feedback)
    else:
        raise ValidationError('decision must be approve, revise or reject')
    app.save()
    log_event(app, {'approve': 'se_approved', 'revise': 'revision', 'reject': 'rejected'}[decision], editor,
              feedback, before)
    if decision == 'approve':
        notify_approved(app)
    elif decision == 'revise':
        _notify(app.story, 'Your book needs a few changes', feedback or 'Please revise and apply again.',
                kind='contract_revision', url=_signing_url(app.story), email=True)
    else:
        notify_declined(app, editor, app.feedback)


@transaction.atomic
def reject_approved(app, editor, reason: str):
    """Reject a book already approved at the SE stage, before the contract
    is sent (the SE on their own books, the CE on any)."""
    _require(editor, User.ROLE_SE, User.ROLE_CE)
    _require_team(app, editor)
    _require_status(app, App.STATUS_SE_APPROVED)
    reason = _require_reason(reason)
    before = app.status
    app.status, app.feedback = App.STATUS_REJECTED, reason
    _mark_rejected(app, editor, reason)
    app.save()
    log_event(app, 'rejected', editor, reason, before)
    notify_declined(app, editor, reason)


@transaction.atomic
def return_to_se(app, editor, reason: str):
    """The Chief Editor sends an approved book back to the Senior Editor
    for another review. The author isn't notified: nothing changed for them."""
    from apps.engagement.notify import notify
    from django.urls import reverse
    _require(editor, User.ROLE_CE)
    _require_status(app, App.STATUS_SE_APPROVED)
    reason = _require_reason(reason)
    before = app.status
    app.status = App.STATUS_PENDING
    app.save()
    log_event(app, 'returned_to_se', editor, reason, before)
    se = app.se or app.story.editor
    if se and se != editor:
        notify(se, 'Book returned for further review',
               f'The Chief Editor returned "{app.story.display_title}" to you for further review.\n\nReason: {reason}',
               kind='returned_to_se', story=app.story, url=reverse('dashboard:editorial_application', args=[app.pk]))


@transaction.atomic
def revoke_contract(app, editor, reason: str):
    """Withdraw a contract that was sent but not signed yet. A signed
    contract can't be revoked: it goes through request_termination."""
    _require(editor, User.ROLE_SE, User.ROLE_CE)
    _require_team(app, editor)
    if app.status in (App.STATUS_AUTHOR_SIGNED, App.STATUS_SIGNED):
        raise ValidationError('This contract has been signed: use the termination process instead.')
    _require_status(app, App.STATUS_CONTRACT_SENT)
    reason = _require_reason(reason)
    before = app.status
    app.status, app.feedback = App.STATUS_REVOKED, reason
    app.save()
    log_event(app, 'revoked', editor, reason, before)
    story = app.story
    _notify(story, 'Contract Revoked',
            f'Your pending contract for {story.display_title} has been revoked by your editor.\n\n'
            f'Reason: {reason}\nRevoked by: {editor.display_name} ({_who(editor)})',
            kind='contract_revoked', url=_signing_url(story), key=f'contract_revoked:{app.pk}', email=True)


@transaction.atomic
def request_termination(app, editor, reason: str):
    """Step 1 of ending a SIGNED contract: the Chief Editor requests it with
    a reason. Nothing changes for the author until an admin confirms."""
    _require(editor, User.ROLE_CE)
    _require_status(app, App.STATUS_SIGNED)
    if app.termination_requested_at:
        raise ValidationError('A termination request is already waiting for an admin.')
    app.termination_reason = _require_reason(reason)
    app.termination_requested_by, app.termination_requested_at = editor, timezone.now()
    app.save()
    log_event(app, 'termination_requested', editor, app.termination_reason, app.status)


@transaction.atomic
def decide_termination(app, admin, confirm: bool, note: str = ''):
    """Step 2: a platform admin confirms (the contract ends, the book is no
    longer signed; chapters, earnings and history stay) or withdraws it."""
    if not admin.is_platform_admin:
        raise PermissionDenied('Only a platform admin can confirm a termination.')
    _require_status(app, App.STATUS_SIGNED)
    if not app.termination_requested_at:
        raise ValidationError('No termination was requested.')
    before = app.status
    if not confirm:
        app.termination_requested_by = app.termination_requested_at = None
        app.save()
        log_event(app, 'termination_cancelled', admin, note, before)
        return app
    app.status, app.terminated_by, app.terminated_at = App.STATUS_TERMINATED, admin, timezone.now()
    app.save()
    story = app.story
    story.is_signed, story.in_app = False, False
    story.save(update_fields=['is_signed', 'in_app', 'updated_at'])
    log_event(app, 'terminated', admin, note or app.termination_reason, before)
    _notify(story, 'Contract Terminated',
            f'Your publishing contract for {story.display_title} has been terminated.\n\n'
            f'Reason: {app.termination_reason}\n\nYour chapters remain in your Author Dashboard. Contact '
            'support@bonovela.com if you have questions.',
            kind='contract_terminated', url=_signing_url(story), key=f'contract_terminated:{app.pk}', email=True)
    return app


@transaction.atomic
def ce_send_contract(app, editor, contract_type: str = 'non_exclusive', signing_bonus_cents: int = 0):
    """The Chief Editor sends the contract: after the SE's approval, or
    straight from review when helping a busy editor."""
    _require(editor, User.ROLE_CE)
    _require_status(app, App.STATUS_SE_APPROVED, App.STATUS_PENDING)
    before = app.status
    if app.status == App.STATUS_PENDING and not app.se_id:
        app.se = editor
    app.ce = editor
    app.contract_type = contract_type
    app.signing_bonus_cents = max(0, signing_bonus_cents)
    app.status = App.STATUS_CONTRACT_SENT
    app.save()
    log_event(app, 'contract_sent', editor, '', before)
    if before == App.STATUS_PENDING:  # approved and sent in one step
        notify_approved(app)
    story = app.story
    # The contract email below carries the details, so this notification isn't emailed again.
    _notify(story, 'Your Bonovela Contract Is Ready',
            f'Your book, {story.display_title}, has received a publishing contract. Please visit your dashboard to '
            'review and sign the agreement.',
            kind='contract_sent', url=_signing_url(story), key=f'contract_sent:{app.pk}')
    from .emails import send_contract_approved
    transaction.on_commit(lambda: send_contract_approved(app))


INFO_TEMPLATE = (
    'Dear Author,\n\n'
    "I'm {editor}, your editor on Bonovela.\n\n"
    "I hope this email finds you well. I've received your book application, and before we proceed further, I'd like "
    'to confirm a few important details with you.\n\n'
    '1. Have you published this book on any other websites or apps? If yes, please share the links.\n\n'
    '2. Have you signed any contract with another publishing platform for this book? If yes, please provide the '
    "relevant contract details or screenshots showing the book's views and readership performance.\n\n"
    '3. Are you willing to accept a non-exclusive contract? This means your book can be published on other platforms '
    'while remaining available on Bonovela. However, your benefits and earnings will be subject to the terms of your '
    'agreement.\n\n'
    '4. Are you 18 years of age or older?\n'
    'Authors under 18 will require parental or legal guardian consent before a publishing agreement can be completed. '
    'The necessary documents and consent arrangements will be provided accordingly.\n\n'
    '5. There shall be no racial discrimination in the books. Can you understand and accept this?\n'
    '(If there is a rape detail in the story, please delete it, or change the rape to torture, kidnap, or verbal '
    'humiliation. Or let the rape fail.)\n\n'
    '6. Will you be able to make the book over 60k in a month since the date the story is signed?\n\n'
    'We look forward to your responses!\n'
    '---\n'
    'Best Regards,\n'
    '{editor}'
)


def info_message(editor):
    return INFO_TEMPLATE.format(editor=editor.get_full_name() or editor.display_name)


def email_author(editor, author, subject, body, story=None):
    """An editor writes to an author: emailed from noreply@bonovela.com as
    "<Editor> via Bonovela", replies go to the editor's own email, and a copy
    lands in the author's inbox."""
    from apps.engagement.models import InboxMessage
    from apps.users.emails import send
    InboxMessage.objects.create(user=author, story=story, title=subject, body=body)
    if not author.email:
        return False
    name = editor.get_full_name() or editor.display_name
    return send(author.email, subject, 'emails/editor_info.html', body, {'message': body},
                reply_to=[editor.email] if editor.email else None, from_name=name)


def send_info_email(app, editor):
    """Step 1 \u2014 the editor's [Info] button: the confirmation questions."""
    _require(editor, User.ROLE_SE, User.ROLE_CE)
    _require_status(app, App.STATUS_PENDING, App.STATUS_SE_APPROVED)
    email_author(editor, app.story.author, f'About your Bonovela application: {app.story.display_title}',
                 info_message(editor), story=app.story)
    app.info_sent_at, app.info_sent_by = timezone.now(), editor
    app.save(update_fields=['info_sent_at', 'info_sent_by', 'updated_at'])


def _same_name(a, b):
    return ' '.join((a or '').lower().split()) == ' '.join((b or '').lower().split())


_DRAWN = re.compile(r'^data:image/png;base64,[A-Za-z0-9+/]+=*$')


@transaction.atomic
def author_sign(app, name: str, drawing: str = '', ip=None):
    """Step 3a \u2014 the author signs with their real name (typed, and drawn
    if they like). Bonovela then countersigns."""
    _require_status(app, App.STATUS_CONTRACT_SENT)
    name = ' '.join((name or '').split())
    if not _same_name(name, app.signer_name):
        raise ValidationError(f'Sign with your full legal name as on your application: {app.signer_name}.')
    drawing = (drawing or '').strip()
    if drawing and (len(drawing) > 400_000 or not _DRAWN.match(drawing)):
        raise ValidationError('The drawn signature could not be read. Clear it and draw again.')
    app.author_signature_name, app.author_signature_image = name, drawing
    app.author_signed_at, app.author_signed_ip = timezone.now(), ip
    app.status = App.STATUS_AUTHOR_SIGNED
    app.save()
    log_event(app, 'author_signed', app.story.author, '', App.STATUS_CONTRACT_SENT)
    _notify(app.story, 'Contract signed \u270d\ufe0f', f'Thanks for signing the contract for "{app.story.display_title}". '
            'Bonovela will add its signature shortly.', kind='contract_author_signed', url=_signing_url(app.story))


@transaction.atomic
def countersign(app, editor):
    """Step 3b \u2014 the Chief Editor signs for Bonovela; the book is signed."""
    _require(editor, User.ROLE_CE)
    _require_status(app, App.STATUS_AUTHOR_SIGNED)
    app.platform_signature_name = editor.get_full_name() or editor.display_name
    app.platform_signed_by, app.platform_signed_at = editor, timezone.now()
    app.status = App.STATUS_SIGNED
    app.save()
    story = app.story
    story.is_signed = True
    story.signed_at = timezone.now()
    story.save(update_fields=['is_signed', 'signed_at', 'updated_at'])
    if app.signing_bonus_cents:
        AuthorEarning.objects.create(author=story.author, story=story, type='signing_bonus',
                                     amount_cents=app.signing_bonus_cents, note='Contract signed')
    log_event(app, 'signed', editor, '', App.STATUS_AUTHOR_SIGNED)
    _notify(story, 'Contract Signed', f'Welcome aboard \U0001f497 "{story.display_title}" is now signed by you and Bonovela. '
            'Your signed contract is in your Author Dashboard.', kind='contract_signed', url=_signing_url(story),
            key=f'contract_signed:{app.pk}', email=True)
    transaction.on_commit(lambda: check_pay_to_read_eligibility(story.pk))


# -- App Publishing Control ---------------------------------------------------
def publish_in_app(editor, story, publish: bool = True):
    """Chief Editor puts a signed book in the app (or takes it out)."""
    _require(editor, User.ROLE_CE)
    if publish and not story.is_signed:
        raise ValidationError('Only signed books can be published to the app.')
    story.in_app = publish
    story.in_app_at, story.in_app_by = (timezone.now(), editor) if publish else (story.in_app_at, story.in_app_by)
    story.save(update_fields=['in_app', 'in_app_at', 'in_app_by', 'updated_at'])
    if publish:
        live = story.is_short or story.published_chapters().count() >= settings.BONOVELA['MIN_LIVE_CHAPTERS']
        _notify(story, 'Your book is in the app \U0001f389', f'"{story.display_title}" is published in the Bonovela app'
                + ('.' if live else f' and appears once it has {settings.BONOVELA["MIN_LIVE_CHAPTERS"]} published '
                   'chapters.'))
    return story


def update_contract_template(editor, body: str, pdf=None, remove_pdf=False):
    """Only the Chief Editor and admins change the contract template. An
    uploaded PDF becomes the contract; the text stays as the fallback."""
    from . import contract_pdf
    from .models import ContractTemplate
    _require(editor, User.ROLE_CE)
    body = (body or '').strip()
    if len(body) < 50:
        raise ValidationError('The contract text is too short.')
    if pdf:
        contract_pdf.validate(pdf)
    current = ContractTemplate.current()
    if body == current.body and not pdf and not (remove_pdf and current.pdf):
        return current
    return ContractTemplate.objects.create(
        body=body, version=current.version + 1, updated_by=editor,
        pdf=pdf or ('' if remove_pdf else current.pdf.name))


# -- Payment detail changes ---------------------------------------------------
def decide_payout_change(editor, change, approve: bool, note: str = ''):
    """Chief Editor approves (the new details replace the old) or rejects."""
    from apps.wallet.models import PayoutMethod, PayoutMethodChange
    _require(editor, User.ROLE_CE)
    if change.status != PayoutMethodChange.STATUS_PENDING:
        raise ValidationError('Already decided.')
    change.status = PayoutMethodChange.STATUS_APPROVED if approve else PayoutMethodChange.STATUS_REJECTED
    change.decided_by, change.decided_at, change.note = editor, timezone.now(), note[:200]
    change.save()
    if approve:
        method, _ = PayoutMethod.objects.get_or_create(author=change.author, defaults={
            'method': change.data.get('method', 'bank'), 'account_name': '', 'account_detail': ''})
        for k, v in change.data.items():
            if hasattr(method, k):
                setattr(method, k, v)
        method.save()
        InboxMessage.objects.create(user=change.author, title='Payment details updated',
                                    body='Your new payment details were approved and will be used for your next '
                                         'payment.')
    else:
        InboxMessage.objects.create(user=change.author, title='Payment details not changed',
                                    body=note or 'Your request to change your payment details was not approved. '
                                                 'Your payments still go to your current account.')
    return change


# -- Pay-to-Read --------------------------------------------------------------
@transaction.atomic
def _ptr_url(story):
    from django.urls import reverse
    return reverse('dashboard:author_pay_to_read', args=[story.pk])


def check_pay_to_read_eligibility(story):
    """Tell the author once, the first time their signed book reaches the
    Pay-to-Read word count. Applying stays optional and possible later."""
    from apps.catalog.models import Story
    if not isinstance(story, Story):
        story = Story.objects.filter(pk=story).first()
    if not story or not story.is_signed or story.paid_from_chapter or story.total_words < story.pay_to_read_min_words:
        return None
    words = f'{story.pay_to_read_min_words:,}'
    return _notify(story, 'Your Book Is Eligible for Pay-to-Read!',
                   f'Congratulations! Your book, {story.display_title}, has reached {words} words and is now eligible '
                   'for Pay-to-Read. You can apply for Pay-to-Read now or continue updating your book and apply later.',
                   kind='ptr_eligible', url=_ptr_url(story), key=f'ptr_eligible:{story.pk}')


def apply_pay_to_read(story, from_chapter: int, message: str = '') -> PayToReadApplication:
    """Author: ask for chapters [from_chapter] onward to be paid."""
    if not story.can_apply_pay_to_read:
        need = story.pay_to_read_min_words
        raise ValidationError(f'Pay-to-Read opens for signed books with {need:,} published words, once per book.')
    last = story.published_chapters().order_by('-number').values_list('number', flat=True).first() or 0
    if not 2 <= from_chapter <= last:
        raise ValidationError(f'Choose a chapter between 2 and {last}.')
    return PayToReadApplication.objects.create(story=story, requested_from=from_chapter, message=message[:2000])


@transaction.atomic
def decide_pay_to_read(editor, app, approve: bool, from_chapter: int | None = None, note: str = ''):
    """Editor approves (keeping or changing the first paid chapter) or rejects.
    Approved: chapters from that one on are locked, the book leaves the Free
    section, and the author is told which chapters were approved."""
    _require(editor, User.ROLE_SE, User.ROLE_CE)
    if app.status != PayToReadApplication.STATUS_PENDING:
        raise ValidationError('Already decided.')
    story = app.story
    app.decided_by, app.decided_at, app.note = editor, timezone.now(), note[:2000]
    if approve:
        chapter = from_chapter or app.requested_from
        last = story.published_chapters().order_by('-number').values_list('number', flat=True).first() or 0
        if not 2 <= chapter <= last:
            raise ValidationError(f'Choose a chapter between 2 and {last}.')
        app.status, app.approved_from = PayToReadApplication.STATUS_APPROVED, chapter
        story.paid_from_chapter = chapter
        story.save(update_fields=['paid_from_chapter', 'updated_at'])
        changed = '' if chapter == app.requested_from else \
            f' Your editor chose chapter {chapter} instead of chapter {app.requested_from}.'
    else:
        app.status = PayToReadApplication.STATUS_REJECTED
    app.save()
    if approve:
        _notify(story, 'Pay-to-Read Approved!',
                f"Great news! Your book, {story.display_title}, has been approved for Bonovela's Pay-to-Read programme. "
                'Your book can now participate in the paid reading system.\n\n'
                f'Chapters 1\u2013{chapter - 1} stay free; chapter {chapter} and every future chapter are locked.{changed}'
                + (f'\n\nEditor\'s note: {note}' if note else ''),
                kind='ptr_approved', url=_ptr_url(story), key=f'ptr_decided:{app.pk}', email=True)
    else:
        _notify(story, 'Pay-to-Read Application Declined',
                f'Your Pay-to-Read application for {story.display_title} has not been approved at this time.\n\n'
                f'Reason: {note or "No reason was given."}\n\nYou can improve your book and apply again from its '
                'Pay-to-Read page.',
                kind='ptr_declined', url=_ptr_url(story), key=f'ptr_decided:{app.pk}', email=True)
    return app


# -- Promotions ---------------------------------------------------------------
VALID_SECTIONS = {key for key, _ in Promotion.SECTION_CHOICES}
PROMOTION_MAX_DAYS = 60


def promotion_dates(start, end):
    """Validate a proposed promotion period (dates, both days included)."""
    from datetime import date
    try:
        start = start if isinstance(start, date) else date.fromisoformat(str(start))
        end = end if isinstance(end, date) else date.fromisoformat(str(end))
    except ValueError:
        raise ValidationError('Choose a start date and an end date.')
    if start < timezone.localdate():
        raise ValidationError("The start date can't be in the past.")
    if end < start:
        raise ValidationError('The end date must be on or after the start date.')
    if (end - start).days + 1 > PROMOTION_MAX_DAYS:
        raise ValidationError(f'A promotion can run for at most {PROMOTION_MAX_DAYS} days.')
    return start, end


def _period(start, end):
    """Aware datetimes: from the start day's midnight to the end of the end day."""
    from datetime import datetime, time
    tz = timezone.get_current_timezone()
    return (timezone.make_aware(datetime.combine(start, time.min), tz),
            timezone.make_aware(datetime.combine(end + timedelta(days=1), time.min), tz))


def _day(d):
    return d.strftime('%d %B %Y')


@transaction.atomic
def request_promotion(editor, story, sections, start, end, reason: str) -> PromotionRequest:
    """SE \u2192 CE with the sections and the proposed dates. SEs can't place
    books in sections themselves."""
    from . import team
    _require(editor, User.ROLE_SE)
    sections = [s for s in sections if s in VALID_SECTIONS]
    if not sections:
        raise ValidationError('Pick at least one section.')
    if not story.is_signed:
        raise ValidationError('Only signed books can be promoted.')
    if not team.can_manage_book(editor, story):
        raise PermissionDenied('This book is not assigned to you.')
    start, end = promotion_dates(start, end)
    return PromotionRequest.objects.create(
        story=story, sections=sections, start_date=start, end_date=end, days=(end - start).days + 1,
        reason=reason, requested_by=editor)


def notify_promotion_approved(story, sections, start, end):
    """In-app notification and the approval email, with the real section(s)
    and dates. Called only once the promotion has been scheduled."""
    from apps.engagement.notify import notify
    names = dict(Promotion.SECTION_CHOICES)
    where = ', '.join(names.get(s, s) for s in sections)
    title = story.display_title
    details = (f'Promotion Details\nBook Title: {title}\nPromotion Section: {where}\n'
               f'Start Date: {_day(start)}\nEnd Date: {_day(end)}')
    body = (f'Congratulations! Your book, {title}, has been approved for promotion on Bonovela.\n\n'
            f'Your book will be featured in the following section:\n\n{details}\n\n'
            'We look forward to helping more readers discover your story!')
    email_body = (f'We are pleased to inform you that your book, {title}, has been approved for promotion on '
                  'Bonovela.\n\nYour book will be featured in the following section of our platform:\n\n'
                  f'Promotion Details\nBook Title: {title}\nPromotion Section: {where}\n'
                  f'Promotion Start Date: {_day(start)}\nPromotion End Date: {_day(end)}\n\n'
                  'Your book will be displayed in the selected promotional section during the approved period.\n\n'
                  'Congratulations, and thank you for publishing with Bonovela!')
    from django.urls import reverse
    return notify(story.author, 'Your Book Has Been Selected for Promotion!', body, kind='promotion_approved',
                  story=story, url=reverse('dashboard:author_chapters', args=[story.pk]), email=True,
                  email_subject='Congratulations! Your Book Has Been Approved for Promotion on Bonovela',
                  email_body=email_body, email_greeting='Hello Dear Author,')


@transaction.atomic
def decide_promotion(editor, req, approve: bool, note: str = '', sections=None, start=None, end=None):
    """CE approves (optionally adjusting sections or dates) or declines. The
    author hears only about an approved, scheduled promotion; a decline goes
    back to the SE with the reason."""
    from apps.engagement.notify import notify
    _require(editor, User.ROLE_CE)
    if req.status != PromotionRequest.STATUS_PENDING:
        raise ValidationError('Already decided.')
    if approve:
        if sections is not None:
            req.sections = [s for s in sections if s in VALID_SECTIONS] or req.sections
        start = start or req.start_date or timezone.localdate()
        end = end or req.end_date or (start + timedelta(days=req.days - 1))
        start, end = promotion_dates(start, end)
        req.start_date, req.end_date, req.days = start, end, (end - start).days + 1
    elif not (note or '').strip():
        raise ValidationError('Give a reason for declining: the Senior Editor sees it.')
    req.status = PromotionRequest.STATUS_APPROVED if approve else PromotionRequest.STATUS_REJECTED
    req.decided_by, req.decision_note, req.decided_at = editor, note, timezone.now()
    req.save()
    if approve:
        for section in req.sections:
            promote(editor, req.story, section, req.start_date, req.end_date, request=req)
        notify_promotion_approved(req.story, req.sections, req.start_date, req.end_date)
    else:
        from django.urls import reverse
        notify(req.requested_by, 'Promotion request declined',
               f'The Chief Editor declined your promotion request for "{req.story.display_title}" '
               f'({", ".join(req.section_labels)}).\n\nReason: {note}',
               kind='promotion_declined', story=req.story, url=reverse('dashboard:editorial_promotions'),
               key=f'promotion_declined:{req.pk}')
    return req


def promote(editor, story, section: str, start, end, request=None) -> Promotion:
    _require(editor, User.ROLE_CE)
    if section not in VALID_SECTIONS:
        raise ValidationError('Unknown section.')
    starts_at, ends_at = _period(start, end)
    return Promotion.objects.create(story=story, section=section, starts_at=starts_at, ends_at=ends_at,
                                    created_by=editor, request=request)


@transaction.atomic
def promote_now(editor, story, sections, start, end):
    """The CE places a book directly (no SE request)."""
    sections = [s for s in sections if s in VALID_SECTIONS]
    if not sections:
        raise ValidationError('Pick at least one section.')
    if not story.is_signed:
        raise ValidationError('Only signed books can be promoted.')
    start, end = promotion_dates(start, end)
    promos = [promote(editor, story, section, start, end) for section in sections]
    notify_promotion_approved(story, sections, start, end)
    return promos


def end_promotion(editor, promotion):
    _require(editor, User.ROLE_CE)
    promotion.ends_at = timezone.now()
    promotion.save(update_fields=['ends_at'])
    promotion_tick()


def promotion_tick():
    """Tell authors when a promotion goes live and when it ends. Runs from
    publish_scheduled (every few minutes) and when the promotions page loads;
    each promotion is announced once."""
    from django.urls import reverse
    now = timezone.now()
    live = ended = 0
    for p in Promotion.objects.filter(live_notified_at__isnull=True, starts_at__lte=now, ends_at__gt=now
                                      ).select_related('story__author'):
        _notify(p.story, 'Your Promotion Is Live!',
                f'Your book, {p.story.display_title}, is now featured in {p.get_section_display()} on Bonovela until '
                f'{_day(timezone.localtime(p.ends_at - timedelta(seconds=1)))}.',
                kind='promotion_live', url=reverse('dashboard:author_chapters', args=[p.story_id]),
                key=f'promotion_live:{p.pk}')
        Promotion.objects.filter(pk=p.pk).update(live_notified_at=now)
        live += 1
    for p in Promotion.objects.filter(ended_notified_at__isnull=True, ends_at__lte=now).select_related('story__author'):
        _notify(p.story, 'Your Promotion Has Ended',
                f'The promotion of {p.story.display_title} in {p.get_section_display()} has ended. Thank you for '
                'publishing with Bonovela!',
                kind='promotion_ended', url=reverse('dashboard:author_chapters', args=[p.story_id]),
                key=f'promotion_ended:{p.pk}')
        Promotion.objects.filter(pk=p.pk).update(ended_notified_at=now, live_notified_at=p.live_notified_at or now)
        ended += 1
    return live, ended


# -- Curated shelves ----------------------------------------------------------
def add_to_shelf(editor, shelf, story) -> ShelfBook:
    """Editors suggest books; the CE's own picks go straight onto the shelf."""
    _require(editor, User.ROLE_SE, User.ROLE_CE)
    if story.is_short != (shelf.category.kind == ShelfCategory.KIND_SHORT):
        raise ValidationError('Short stories go on Short Stories shelves, novels on novel shelves.')
    if not story.is_signed or story.is_removed:
        raise ValidationError('Only signed books can be shelved.')
    chief = editor.role == User.ROLE_CE or editor.is_platform_admin
    entry, created = ShelfBook.objects.get_or_create(shelf=shelf, story=story, defaults={'added_by': editor})
    if not created and entry.status != ShelfBook.STATUS_REJECTED:
        raise ValidationError('That book is already on this shelf.')
    entry.added_by = editor
    entry.status = ShelfBook.STATUS_APPROVED if chief else ShelfBook.STATUS_PENDING
    entry.decided_by = editor if chief else None
    entry.order = _next_order(shelf) if chief else 0
    entry.save()
    return entry


def _next_order(shelf):
    last = shelf.entries.filter(status=ShelfBook.STATUS_APPROVED).order_by('-order').first()
    return last.order + 1 if last else 0


def decide_shelf_book(editor, entry, approve: bool):
    _require(editor, User.ROLE_CE)
    if entry.status != ShelfBook.STATUS_PENDING:
        raise ValidationError('Already decided.')
    entry.status = ShelfBook.STATUS_APPROVED if approve else ShelfBook.STATUS_REJECTED
    entry.decided_by = editor
    entry.order = _next_order(entry.shelf) if approve else 0
    entry.save()


def remove_from_shelf(editor, entry):
    _require(editor, User.ROLE_CE)
    entry.delete()


def move(editor, obj, step: int):
    """Swap a shelf book, shelf or category with its neighbour (step \u00b11)."""
    _require(editor, User.ROLE_CE)
    if isinstance(obj, ShelfBook):
        siblings = obj.shelf.entries.filter(status=ShelfBook.STATUS_APPROVED)
    elif isinstance(obj, Shelf):
        siblings = obj.category.shelves.all()
    else:
        siblings = ShelfCategory.objects.filter(kind=obj.kind)
    items = list(siblings.order_by('order', 'pk'))
    i = items.index(obj)
    j = i + step
    if 0 <= j < len(items):
        items[i], items[j] = items[j], items[i]
        for n, item in enumerate(items):
            if item.order != n:
                item.order = n
                item.save(update_fields=['order'])


def rename(editor, obj, name: str, layout: str | None = None):
    """Rename a shelf or category; shelves can also change layout."""
    _require(editor, User.ROLE_CE)
    name = name.strip()
    if not name:
        raise ValidationError('Give it a name.')
    if isinstance(obj, Shelf):
        obj.title = name[:60]
        if layout in dict(Shelf.LAYOUT_CHOICES):
            obj.layout = layout
    else:
        obj.name = name[:60]
    obj.save()
