"""Reader-facing API used by the Flutter app."""

from django.core.exceptions import ValidationError
from django.contrib.auth import get_user_model
from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import generics, permissions, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView

from apps.users.ip import record as record_ip

from apps.catalog import feeds
from apps.catalog.models import Chapter, Genre, Story, Tag
from apps.engagement.models import InboxMessage, LibraryEntry, ReadingProgress, Report, Review, ReviewReply
from apps.users.models import Follow
from apps.wallet import services
from apps.wallet.models import AutoUnlock, ChapterUnlock, GiftItem

from . import serializers as s

User = get_user_model()


def tokens_for(user):
    refresh = RefreshToken.for_user(user)
    return {'access': str(refresh.access_token), 'refresh': str(refresh), 'user': s.UserSerializer(user).data}


# -- Auth ---------------------------------------------------------------------
class RegisterView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        ser = s.RegisterSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        user = ser.save()
        record_ip(user, request, 'signup')
        from apps.users import referrals
        from apps.users.ip import client_ip
        referrals.attach(user, ser.validated_data.get('referral_code'), client_ip(request))
        # The account activates from the link emailed by noreply@bonovela.com.
        from apps.users.emails import needs_verification, send_verification
        if needs_verification(user):
            send_verification(user)
            return Response({'verify_email': True, 'email': user.email,
                             'detail': 'We sent you an email. Tap the link in it to activate your account.'},
                            status=status.HTTP_201_CREATED)
        return Response(tokens_for(user), status=status.HTTP_201_CREATED)


class TokenView(TokenObtainPairView):
    """JWT sign-in that also records the IP address."""

    def post(self, request, *args, **kwargs):
        response = super().post(request, *args, **kwargs)
        if response.status_code == 200:
            user = User.objects.filter(email__iexact=request.data.get('email', '')).first()
            if user:
                from apps.users.emails import needs_verification, send_verification
                if needs_verification(user):
                    send_verification(user)
                    return Response({'detail': 'Please confirm your email first. We sent you a new activation link.',
                                     'code': 'unverified'}, status=403)
                record_ip(user, request, 'login')
        return response


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def resend_verification(request):
    """Send the activation link again (same answer whether or not the
    email has an account)."""
    from apps.users.emails import needs_verification, send_verification
    user = User.objects.filter(email__iexact=(request.data.get('email') or '').strip()).first()
    if user and needs_verification(user):
        send_verification(user)
    return Response({'detail': 'If that account needs activating, we sent a new link.'})


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def password_reset(request):
    """Forgot password: email a link to choose a new one."""
    from apps.users.emails import send_password_reset
    user = User.objects.filter(email__iexact=(request.data.get('email') or '').strip(), is_active=True).first()
    if user:
        send_password_reset(user)
    return Response({'detail': 'If that email has a Bonovela account, we sent a link to reset the password.'})


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def email_status(request):
    """'Sign in or sign up' step: does this email already have an account?"""
    email = (request.data.get('email') or '').strip().lower()
    user = User.objects.filter(email=email).first()
    from apps.users.emails import needs_verification
    return Response({'exists': bool(user), 'verified': bool(user and not needs_verification(user))})


class MeView(generics.RetrieveUpdateAPIView):
    serializer_class = s.UserSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_object(self):
        return self.request.user

    def retrieve(self, request, *args, **kwargs):
        # The app loads the account on every launch: count today as active.
        from apps.marketing.services import record_activity
        record_activity(request.user)
        return super().retrieve(request, *args, **kwargs)


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def marketing_profile(request):
    """What the app knows about where this reader came from and how they
    can be reached: source, campaign, link (LNK-\u2026), platform, app_version,
    country, marketing_consent, push_consent. Source and campaign are kept
    from the first report only."""
    from apps.marketing.services import update_profile
    p = update_profile(request.user, request.data)
    return Response({'source': p.source, 'campaign': p.campaign, 'marketing_consent': p.marketing_consent,
                     'push_consent': p.push_consent})


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def onboarding(request):
    """'Choose a type': store the preference and fill the shelf."""
    reader_type = request.data.get('reader_type', '')
    user = request.user
    user.reader_type = reader_type if reader_type in ('female', 'male') else ''
    user.save(update_fields=['reader_type'])
    genres = {'female': ['Romance', 'Werewolf', 'Mafia', 'LGBTQ+'], 'male': ['Fantasy']}.get(
        user.reader_type, ['Romance', 'Werewolf', 'Mafia', 'LGBTQ+', 'Fantasy']
    )
    picks = feeds.books().filter(genre__name__in=genres, is_short=False).order_by('-avg_stars', '-views')[:9]
    for story in picks:
        LibraryEntry.objects.get_or_create(user=user, story=story, defaults={'is_recommended': True})
    return Response({'added': [b.id for b in picks]})


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def become_author(request):
    """POST {agree: true}: they agreed to the Author Policy."""
    if request.data.get('agree') not in (True, 'true', 'True', 'on', '1'):
        return Response({'detail': 'Agree to the Author Policy to create your author account.',
                         'code': 'policy'}, status=400)
    if request.user.role == User.ROLE_READER:
        request.user.role = User.ROLE_AUTHOR
        request.user.author_policy_agreed_at = timezone.now()
        request.user.save(update_fields=['role', 'author_policy_agreed_at'])
    return Response(s.UserSerializer(request.user).data)


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def author_policy_view(request):
    from apps.users.models import author_policy
    return Response(author_policy())


# -- Catalogue ----------------------------------------------------------------
class BookListView(generics.ListAPIView):
    serializer_class = s.BookSerializer
    permission_classes = [permissions.AllowAny]

    def get_queryset(self):
        qs = feeds.books()
        p = self.request.query_params
        if p.get('genre'):
            qs = qs.filter(genre__name=p['genre'])
        if p.get('short') in ('1', 'true'):
            qs = qs.filter(is_short=True)
        elif p.get('short') in ('0', 'false'):
            qs = qs.filter(is_short=False)
        if p.get('status') in ('ongoing', 'completed'):
            qs = qs.filter(status=p['status'])
        if p.get('audience') in ('female', 'male'):
            qs = qs.filter(audience=p['audience'])
        if p.get('q'):
            q = p['q'].strip()
            code = q.upper().replace(' ', '')
            cond = (Q(title__icontains=q) | Q(author__pen_name__icontains=q) | Q(genre__name__icontains=q)
                    | Q(tags__name__icontains=q))
            # Readers can find an author's books by Author ID, and a book by Book ID.
            from apps.users.ids import parse
            found = parse(code)
            if found and found[0] in (None, 'AUT'):
                cond |= Q(author__public_id=found[1])
            if code.startswith('BV-') and code[3:].isdigit():
                cond |= Q(pk=int(code[3:]) - 1000)
            qs = qs.filter(cond).distinct()
        order = {'popular': '-views', 'new': '-updated_at', 'rating': '-avg_stars'}.get(p.get('order'), '-views')
        return qs.order_by(order)


def _sections(request, sections):
    ctx = {'request': request}
    out = []
    for sec in sections:
        if not sec['books']:
            continue
        row = {'title': sec['title'], 'layout': sec['layout'],
               'books': s.BookSerializer(sec['books'], many=True, context=ctx).data}
        if sec.get('endless'):  # the tab's endless list: load more from discover/more/
            row.update(endless=True, tab=sec['tab'], next_offset=len(sec['books']))
        out.append(row)
    return out


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def discover(request):
    return Response(_sections(request, feeds.discover_feed(request.query_params.get('tab', 'Hot'))))


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def discover_more(request):
    """More books for a tab's endless list: ?tab=Hot&offset=20 \u2192
    {"books": [...], "next_offset": 40 | null}."""
    offset = request.query_params.get('offset', '0')
    offset = int(offset) if offset.isdigit() else 0
    page, nxt = feeds.discover_more(request.query_params.get('tab', 'Hot'), offset)
    return Response({'books': s.BookSerializer(page, many=True, context={'request': request}).data,
                     'next_offset': nxt})


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def short_collections(request):
    """Short Stories: [{title, sections: [{title, layout, books}]}]."""
    return Response([
        {'title': c['title'], 'sections': _sections(request, c['sections'])} for c in feeds.short_collections()
    ])


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def rankings(request):
    rank_type = request.query_params.get('type', 'bestsellers')
    if rank_type not in feeds.RANK_TYPES:
        return Response({'detail': f'type must be one of {feeds.RANK_TYPES}'}, status=400)
    qs = feeds.ranking(rank_type, request.query_params.get('genre'))[:50]
    return Response(s.BookSerializer(qs, many=True, context={'request': request}).data)


class BookDetailView(generics.RetrieveAPIView):
    serializer_class = s.BookSerializer
    permission_classes = [permissions.AllowAny]

    def get_queryset(self):
        return feeds.books()

    def retrieve(self, request, *args, **kwargs):
        book = self.get_object()
        from apps.catalog.views_count import count_view
        if count_view(request, book):
            book.views += 1
        data = self.get_serializer(book).data
        user = request.user
        data['on_shelf'] = user.is_authenticated and LibraryEntry.objects.filter(user=user, story=book).exists()
        progress = user.is_authenticated and ReadingProgress.objects.filter(user=user, story=book).first()
        data['resume_chapter'] = progress.chapter_number if progress else None
        data['following_author'] = user.is_authenticated and Follow.objects.filter(follower=user, author=book.author).exists()
        data['auto_unlock'] = user.is_authenticated and AutoUnlock.objects.filter(user=user, story=book).exists()
        data['votes'] = book.votes.aggregate(n=Sum('count'))['n'] or 0
        data['supporters'] = book.gifts.values('sender').distinct().count()
        return Response(data)


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def related(request, pk):
    book = get_object_or_404(Story, pk=pk)
    qs = feeds.books().filter(genre=book.genre, is_short=book.is_short).exclude(pk=pk).order_by('-views')[:8]
    return Response(s.BookSerializer(qs, many=True, context={'request': request}).data)


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def taxonomy(request):
    return Response({
        'genres': s.GenreSerializer(Genre.objects.filter(is_active=True), many=True).data,
        'tags': s.TagSerializer(Tag.objects.all(), many=True).data,
    })


# -- Chapters -----------------------------------------------------------------
def _visible_story(pk):
    return get_object_or_404(Story.objects.visible_in_app(), pk=pk)


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def chapters(request, pk):
    story = _visible_story(pk)
    qs = story.chapters.filter(status=Chapter.STATUS_PUBLISHED).select_related('story')
    return Response(s.ChapterListSerializer(qs, many=True, context={'request': request}).data)


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def chapter_detail(request, pk, number):
    story = _visible_story(pk)
    chapter = get_object_or_404(story.chapters.select_related('story'), number=number, status=Chapter.STATUS_PUBLISHED)
    user = request.user
    if user.is_authenticated:
        # Auto Subscription: unlock on arrival when the balance allows.
        if not services.can_read(user, chapter) and AutoUnlock.objects.filter(user=user, story=story).exists():
            try:
                services.unlock_chapter(user, chapter)
            except services.InsufficientBalance:
                pass
        ReadingProgress.objects.update_or_create(user=user, story=story, defaults={'chapter_number': number})
        _record_subscriber_read(user, chapter)
        from apps.marketing.services import record_activity
        record_activity(user)
    return Response(s.ChapterDetailSerializer(chapter, context={'request': request}).data)


def _record_subscriber_read(user, chapter):
    """Plus members reading a paid short-story chapter they didn't buy: one
    read per chapter per month, for Finance \u203a Short Story Subscriptions."""
    story = chapter.story
    if (not story.is_short or chapter.is_free or story.author_id == user.id or not services.has_plus(user)
            or ChapterUnlock.objects.filter(user=user, chapter=chapter).exists()):
        return
    from apps.finance.models import SubscriberRead
    SubscriberRead.objects.get_or_create(user=user, chapter=chapter, month=timezone.localdate().replace(day=1),
                                         defaults={'story': story, 'author_id': story.author_id})


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def unlock(request, pk, number):
    story = _visible_story(pk)
    chapter = get_object_or_404(story.chapters, number=number, status=Chapter.STATUS_PUBLISHED)
    try:
        services.unlock_chapter(request.user, chapter)
    except services.InsufficientBalance:
        balance = services.wallet_for(request.user).coins + services.bonus_balance(request.user)
        price = chapter.price or 0
        return Response({'detail': f'You need {max(0, price - balance)} more coins to unlock this chapter.',
                         'code': 'insufficient_balance', 'price': price, 'balance': balance,
                         'needed': max(0, price - balance), 'word_count': chapter.word_count}, status=402)
    except ValidationError as e:
        return Response({'detail': e.messages[0], 'code': 'not_for_sale'}, status=400)
    return Response(s.ChapterDetailSerializer(chapter, context={'request': request}).data)


@api_view(['POST', 'DELETE'])
@permission_classes([permissions.IsAuthenticated])
def auto_unlock(request, pk):
    story = _visible_story(pk)
    if request.method == 'POST':
        AutoUnlock.objects.get_or_create(user=request.user, story=story)
    else:
        AutoUnlock.objects.filter(user=request.user, story=story).delete()
    return Response({'auto_unlock': request.method == 'POST'})


# -- Library & progress -------------------------------------------------------
@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def library(request):
    entries = LibraryEntry.objects.filter(user=request.user).select_related('story')
    ids = [e.story_id for e in entries]
    books = {b.id: b for b in feeds.books().filter(id__in=ids)}
    progress = {p.story_id: p for p in ReadingProgress.objects.filter(user=request.user, story_id__in=ids)}
    ctx = {'request': request}
    out = []
    for e in entries:
        b = books.get(e.story_id)
        if not b:
            continue
        p = progress.get(e.story_id)
        out.append({
            **s.BookSerializer(b, context=ctx).data,
            'is_recommended': e.is_recommended and not p,
            'last_chapter': p.chapter_number if p else None,
            'read_at': p.updated_at if p else None,
        })
    return Response(out)


@api_view(['POST', 'DELETE'])
@permission_classes([permissions.IsAuthenticated])
def shelf(request, pk):
    story = _visible_story(pk)
    if request.method == 'POST':
        LibraryEntry.objects.get_or_create(user=request.user, story=story)
    else:
        LibraryEntry.objects.filter(user=request.user, story=story).delete()
    return Response({'on_shelf': request.method == 'POST'})


@api_view(['GET', 'DELETE'])
@permission_classes([permissions.IsAuthenticated])
def history(request):
    qs = ReadingProgress.objects.filter(user=request.user)
    if request.method == 'DELETE':
        qs.delete()
        return Response(status=204)
    books = {b.id: b for b in feeds.books().filter(id__in=qs.values('story_id'))}
    ctx = {'request': request}
    return Response([
        {**s.BookSerializer(books[p.story_id], context=ctx).data, 'last_chapter': p.chapter_number, 'read_at': p.updated_at}
        for p in qs if p.story_id in books
    ])


# -- Reviews ------------------------------------------------------------------
class ReviewListView(generics.ListCreateAPIView):
    serializer_class = s.ReviewSerializer

    def get_queryset(self):
        return (Review.objects.filter(story_id=self.kwargs['pk'], is_hidden=False)
                .select_related('user', 'story').prefetch_related('replies__user', 'likes'))

    def perform_create(self, serializer):
        serializer.save(user=self.request.user, story=_visible_story(self.kwargs['pk']))


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def like_review(request, review_id):
    review = get_object_or_404(Review, pk=review_id)
    if review.likes.filter(pk=request.user.pk).exists():
        review.likes.remove(request.user)
        liked = False
    else:
        review.likes.add(request.user)
        liked = True
    return Response({'liked': liked, 'likes': review.likes.count()})


# -- Gifts, votes, reports ----------------------------------------------------
@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def gift(request, pk):
    story = _visible_story(pk)
    item = get_object_or_404(GiftItem, pk=request.data.get('item'))
    try:
        services.send_gift(request.user, story, item)
    except services.InsufficientBalance:
        return Response({'detail': 'Balance is low.', 'code': 'insufficient_balance'}, status=402)
    return Response({'sent': item.name, 'votes': item.votes}, status=201)


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def vote(request, pk):
    story = _visible_story(pk)
    try:
        count = int(request.data.get('count', 1))
        services.vote(request.user, story, count)
    except (ValueError, services.InsufficientBalance):
        return Response({'detail': 'Not enough vouchers.', 'code': 'insufficient_vouchers'}, status=402)
    return Response({'voted': count}, status=201)


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def report(request):
    Report.objects.create(
        reporter=request.user,
        story_id=request.data.get('book_id'),
        reported_user_id=request.data.get('user_id'),
        reason=(request.data.get('reason') or 'No reason given')[:200],
    )
    return Response({'reported': True}, status=201)


# -- Authors (reader side) ----------------------------------------------------
@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def author_profile(request, user_id):
    author = get_object_or_404(User, pk=user_id)
    stories = feeds.books().filter(author=author).order_by('-updated_at')
    return Response({
        'id': author.id,
        'name': author.display_name,
        'about': author.about,
        'followers': author.follower_set.count(),
        'following': author.following_set.count(),
        'is_following': request.user.is_authenticated
        and Follow.objects.filter(follower=request.user, author=author).exists(),
        'books': s.BookSerializer(stories, many=True, context={'request': request}).data,
    })


@api_view(['POST', 'DELETE'])
@permission_classes([permissions.IsAuthenticated])
def follow(request, user_id):
    author = get_object_or_404(User, pk=user_id)
    if author == request.user:
        return Response({'detail': "You can't follow yourself."}, status=400)
    if request.method == 'POST':
        Follow.objects.get_or_create(follower=request.user, author=author)
    else:
        Follow.objects.filter(follower=request.user, author=author).delete()
    return Response({'following': request.method == 'POST'})


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def following(request):
    authors = User.objects.filter(follower_set__follower=request.user)
    return Response([{'id': a.id, 'name': a.display_name, 'stories': a.stories.visible_in_app().count()} for a in authors])


# -- Inbox --------------------------------------------------------------------
@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def inbox(request):
    qs = InboxMessage.objects.filter(user=request.user)
    return Response({'unread': qs.filter(is_read=False).count(), 'messages': s.InboxSerializer(qs[:100], many=True).data})


@api_view(['POST', 'DELETE'])
@permission_classes([permissions.IsAuthenticated])
def inbox_message(request, message_id):
    msg = get_object_or_404(InboxMessage, pk=message_id, user=request.user)
    if request.method == 'DELETE':
        msg.delete()
        return Response(status=204)
    from apps.engagement.notify import mark_read
    mark_read(request.user, [msg.pk])
    msg.refresh_from_db()
    return Response(s.InboxSerializer(msg).data)


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def inbox_read_all(request):
    from apps.engagement.notify import mark_read
    mark_read(request.user)
    return Response({'unread': 0})


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def health(request):
    return Response({'ok': True, 'time': timezone.now()})


# -- Places (contract application) --------------------------------------------
@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def countries(request):
    """[{code, name, dial}] for every country."""
    from apps.editorial import geo
    return Response(geo.countries())


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def states(request, code):
    """[{code, name}] states/regions of a country (may be empty)."""
    from apps.editorial import geo
    return Response(geo.states(code))


# -- Reader support -----------------------------------------------------------
@api_view(['GET', 'POST'])
@permission_classes([permissions.IsAuthenticated])
def support(request):
    """A reader reporting a payment problem (lands in Finance \u203a Reader Support).
    GET lists their reports."""
    from apps.finance.models import SupportTicket
    if request.method == 'POST':
        message = (request.data.get('message') or '').strip()
        if not message:
            return Response({'detail': 'Tell us what happened.'}, status=400)
        category = request.data.get('category') if request.data.get('category') in dict(SupportTicket.CATEGORY_CHOICES) else 'other'
        SupportTicket.objects.create(reader=request.user, category=category, message=message[:2000],
                                     payment_ref=(request.data.get('payment_ref') or '')[:80])
    return Response([
        {'id': f'ST-{t.pk}', 'category': t.category, 'message': t.message, 'status': t.status,
         'resolution': t.resolution, 'created_at': t.created_at}
        for t in request.user.support_tickets.all()[:50]
    ], status=201 if request.method == 'POST' else 200)


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def delete_account(request):
    """Delete the signed-in account (Google Play requirement).

    Email accounts confirm with {password}; Google / Apple / Facebook
    accounts with {confirm: "DELETE"}. Optional {reason}.
    Returns {status: "deleted" | "review"}: "review" means the account is
    switched off and staff finish within 30 days (contracts, unpaid earnings).
    """
    from apps.users.deletion import can_self_delete
    from apps.users.deletion import delete_account as do_delete

    user = request.user
    if not can_self_delete(user):
        return Response({'detail': 'Staff accounts are closed by a Bonovela administrator.', 'code': 'staff'},
                        status=403)
    if user.has_usable_password():
        if not user.check_password(request.data.get('password') or ''):
            return Response({'detail': 'Incorrect password.', 'code': 'password',
                             'fields': {'password': ['Incorrect password.']}}, status=400)
    elif str(request.data.get('confirm', '')).strip().upper() != 'DELETE':
        return Response({'detail': 'Type DELETE to confirm.', 'code': 'confirm'}, status=400)
    record = do_delete(user, source='app', reason=str(request.data.get('reason', ''))[:1000])
    return Response({'status': 'review' if record.status == record.STATUS_REVIEW else 'deleted',
                     'help_url': request.build_absolute_uri('/account/delete/')})


# -- Google Sign-In -----------------------------------------------------------
_google_keys = None


def _verify_google_id_token(token):
    """Claims of a Google ID token, checked against Google's signing keys and
    our own client IDs (settings.GOOGLE_CLIENT_IDS). Raises ValueError."""
    import jwt
    from django.conf import settings

    global _google_keys
    if not settings.GOOGLE_CLIENT_IDS:
        raise ValueError('Google sign-in is not configured on the server (GOOGLE_CLIENT_IDS).')
    if _google_keys is None:
        _google_keys = jwt.PyJWKClient('https://www.googleapis.com/oauth2/v3/certs', cache_keys=True)
    try:
        key = _google_keys.get_signing_key_from_jwt(token).key
        claims = jwt.decode(token, key, algorithms=['RS256'], audience=settings.GOOGLE_CLIENT_IDS,
                            issuer=['accounts.google.com', 'https://accounts.google.com'])
    except jwt.PyJWTError as e:
        raise ValueError(f'Invalid Google token ({e}).') from e
    if not claims.get('email') or claims.get('email_verified') not in (True, 'true'):
        raise ValueError('This Google account has no verified email.')
    return claims


def _unique_username(email):
    base = (email.split('@')[0] or 'reader')[:24]
    name, n = base, 1
    while User.objects.filter(username=name).exists():
        n += 1
        name = f'{base}{n}'
    return name


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def google_sign_in(request):
    """POST {id_token} from google_sign_in (serverClientId = our web client
    ID). Signs in, or creates the account on first use. Same tokens as a
    normal sign-in, plus is_new."""
    token = str(request.data.get('id_token', '')).strip()
    if not token:
        return Response({'detail': 'id_token is required.'}, status=400)
    try:
        claims = _verify_google_id_token(token)
    except ValueError as e:
        return Response({'detail': str(e), 'code': 'google'}, status=401)
    email = claims['email'].strip().lower()
    user = User.objects.filter(email__iexact=email).first()
    created = user is None
    if created:
        name = claims.get('name') or ''
        user = User.objects.create_user(
            username=_unique_username(email), email=email, password=None,
            first_name=(claims.get('given_name') or name.split(' ')[0])[:150],
            last_name=(claims.get('family_name') or ' '.join(name.split(' ')[1:]))[:150],
            provider='google', email_verified=True)
        user.set_unusable_password()
        user.save()
        from apps.users import referrals
        from apps.users.ip import client_ip
        referrals.attach(user, request.data.get('referral_code'), client_ip(request))
    else:
        if not user.is_active or getattr(user, 'is_suspended', False):
            return Response({'detail': 'This account is not available.', 'code': 'inactive'}, status=403)
        if not user.email_verified:  # Google confirmed the address
            user.email_verified = True
            user.save(update_fields=['email_verified'])
    record_ip(user, request, 'signup' if created else 'login')
    return Response({**tokens_for(user), 'is_new': created}, status=201 if created else 200)


# -- Push notification devices (Firebase Cloud Messaging) ---------------------
@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def register_device(request):
    """POST {token, platform}: this phone's FCM token, linked to the signed-in
    account (or to nobody when signed out). Safe to repeat."""
    from apps.users.models import DeviceToken
    token = str(request.data.get('token', '')).strip()
    platform = request.data.get('platform') if request.data.get('platform') in ('android', 'ios') else 'android'
    if not token or len(token) > 512:
        return Response({'detail': 'token is required.'}, status=400)
    user = request.user if request.user.is_authenticated else None
    DeviceToken.objects.update_or_create(token=token, defaults={'user': user, 'platform': platform})
    return Response({'ok': True})


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def remove_device(request):
    """POST {token}: on sign-out the phone stops getting that account's pushes."""
    from apps.users.models import DeviceToken
    DeviceToken.objects.filter(token=str(request.data.get('token', '')).strip()).update(user=None)
    return Response({'ok': True})
