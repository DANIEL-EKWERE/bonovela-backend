import re

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from django.utils.text import slugify


def word_count(text: str) -> int:
    text = re.sub(r'<[^>]+>', ' ', text or '')
    return len(text.split())


class Genre(models.Model):
    name = models.CharField(max_length=40, unique=True)
    slug = models.SlugField(max_length=50, unique=True)
    # Genres shown as Discover / Rank tabs in the app.
    show_in_app = models.BooleanField(default=True)
    # Authors can choose it for new books; retired genres stay on old books.
    is_active = models.BooleanField(default=True)
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ['order', 'name']

    def save(self, *args, **kwargs):
        self.slug = self.slug or slugify(self.name)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class Tag(models.Model):
    GROUP_STYLE, GROUP_CHARACTER, GROUP_SETTING = 'style', 'character', 'setting'
    GROUP_CHOICES = [(GROUP_STYLE, 'Style'), (GROUP_CHARACTER, 'Character'), (GROUP_SETTING, 'Setting')]

    name = models.CharField(max_length=40, unique=True)
    group = models.CharField(max_length=10, choices=GROUP_CHOICES, default=GROUP_STYLE)

    class Meta:
        ordering = ['group', 'name']

    def __str__(self):
        return self.name


class Contest(models.Model):
    """Writing contest authors can enter from Novel Information."""

    title = models.CharField(max_length=120)
    brief = models.TextField(blank=True)
    prize = models.CharField(max_length=30)
    deadline = models.DateField()
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['deadline']

    def __str__(self):
        return self.title


class StoryQuerySet(models.QuerySet):
    def visible_in_app(self):
        """Signed stories the Chief Editor has published to the app (App
        Publishing Control). Novels also need MIN_LIVE_CHAPTERS published
        chapters (shorts don't)."""
        long_enough = (
            Chapter.objects.filter(status=Chapter.STATUS_PUBLISHED).values('story')
            .annotate(n=models.Count('pk')).filter(n__gte=settings.BONOVELA['MIN_LIVE_CHAPTERS']).values('story')
        )
        return (self.filter(is_signed=True, in_app=True, is_removed=False).exclude(status=Story.STATUS_DRAFT)
                .filter(models.Q(is_short=True) | models.Q(pk__in=long_enough)))


class Story(models.Model):
    STATUS_DRAFT, STATUS_ONGOING, STATUS_COMPLETED = 'draft', 'ongoing', 'completed'
    STATUS_CHOICES = [(STATUS_DRAFT, 'Draft'), (STATUS_ONGOING, 'Ongoing'), (STATUS_COMPLETED, 'Completed')]

    AUDIENCE_CHOICES = [('female', 'Female'), ('male', 'Male')]
    RATING_CHOICES = [('4+', '4+'), ('12+', '12+'), ('16+', '16+'), ('18+', '18+')]
    TYPE_CHOICES = [('original', 'Original'),]
    LANGUAGES = ['English']  # more once Bonovela publishes in other languages

    # Content-rating explanations shown in Novel Information.
    RATING_INFO = {
        '4+': ('All', 'Content for readers of all ages.'),
        '12+': ('Youth and above', 'Light violence, kissing, light cursing, but not too explicit.'),
        '16+': ('Mature', 'Violence, sex, alcohol or gambling, but not too explicitly. May occur in limited chapters.'),
        '18+': ('Explicit', 'Content involving sex or violence taking up to 20% of the book.'),
    }

    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='stories')
    title = models.CharField(max_length=60, blank=True)
    slug = models.SlugField(max_length=80, unique=True, blank=True)
    synopsis = models.TextField(blank=True)
    cover = models.ImageField(upload_to='covers/', blank=True)
    # Recommended-cover palette index (0-7) when no image is uploaded; -1 = none.
    cover_index = models.SmallIntegerField(default=-1)
    language = models.CharField(max_length=30, default='English')
    audience = models.CharField(max_length=10, choices=AUDIENCE_CHOICES, blank=True)
    content_rating = models.CharField(max_length=4, choices=RATING_CHOICES, blank=True)
    novel_type = models.CharField(max_length=15, choices=TYPE_CHOICES, default='original')
    genre = models.ForeignKey(Genre, on_delete=models.SET_NULL, null=True, blank=True, related_name='stories')
    tags = models.ManyToManyField(Tag, blank=True, related_name='stories')
    contests = models.ManyToManyField(Contest, blank=True, related_name='entries')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_DRAFT)
    is_short = models.BooleanField(default=False)

    # Editorial state
    is_signed = models.BooleanField(default=False)
    # App Publishing Control: the Chief Editor puts signed books in the app.
    in_app = models.BooleanField(default=False, db_index=True)
    in_app_at = models.DateTimeField(null=True, blank=True)
    in_app_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='+')
    # Pay-to-Read: chapters from this number on cost coins (set when an
    # editor approves the author's application). Empty = every chapter free.
    paid_from_chapter = models.PositiveSmallIntegerField(null=True, blank=True)
    signed_at = models.DateTimeField(null=True, blank=True)
    is_removed = models.BooleanField(default=False)
    # Senior Editor responsible for this book.
    editor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                               related_name='edited_stories')
    assigned_at = models.DateTimeField(null=True, blank=True)
    needs_intervention = models.BooleanField(default=False, help_text='Flagged by an editor for urgent attention')
    intervention_note = models.CharField(max_length=200, blank=True)

    # Originality Scanner result (apps.editorial.integrity): must pass before
    # a contract application.
    originality = models.JSONField(default=dict, blank=True)

    # Counters (denormalised for listing speed)
    views = models.PositiveIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = StoryQuerySet.as_manager()

    class Meta:
        ordering = ['-updated_at']
        verbose_name_plural = 'stories'

    @property
    def book_code(self):
        """The Book ID Marketing uses in campaigns and links."""
        return f'BV-{1000 + self.pk}'

    @property
    def has_available_cover(self):
        if not self.cover:
            return False
        try:
            return self.cover.storage.exists(self.cover.name)
        except Exception:
            return False

    def __str__(self):
        return self.display_title

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.title) or 'story'
            slug, n = base, 2
            while Story.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug, n = f'{base}-{n}', n + 1
            self.slug = slug
        super().save(*args, **kwargs)

    @property
    def display_title(self):
        return self.title or 'Unnamed'

    # Novel Information completeness (app step 1 + step 2).
    @property
    def has_basics(self):
        return bool(self.title.strip() and (self.cover or self.cover_index >= 0) and self.audience and self.content_rating)

    @property
    def synopsis_ok(self):
        lo, hi = settings.BONOVELA['SYNOPSIS_WORDS']
        return lo <= word_count(self.synopsis) <= hi

    @property
    def has_details(self):
        return bool(self.genre_id and self.synopsis_ok and self.pk and self.tags.exists())

    @property
    def is_info_complete(self):
        return self.has_basics and self.has_details

    def published_chapters(self):
        return self.chapters.filter(status=Chapter.STATUS_PUBLISHED)

    @property
    def total_words(self):
        return sum(c.word_count for c in self.published_chapters())

    # -- What the author may change ------------------------------------------
    @property
    def under_review(self):
        """A contract application is open (applied \u2192 contract sent): the book
        and its existing chapters can't be deleted or changed meanwhile."""
        app = self.applications.first()
        return bool(app and app.is_open)

    @property
    def can_delete(self):
        """Signed books are never deleted; books under review neither.
        Rejected books (or books that never applied) can be."""
        return not self.is_signed and not self.under_review

    @property
    def lock_reason(self):
        if self.under_review:
            return ('Your book is under contract review. You can add new chapters, but you can\'t delete it or '
                    'change it until the review is finished.')
        if self.is_signed:
            return 'Signed books can\'t be deleted. Edits to published chapters go to your editor for approval.'
        return ''

    @property
    def pay_to_read_min_words(self):
        rules = settings.BONOVELA
        return rules['SHORT_PAY_TO_READ_MIN_WORDS'] if self.is_short else rules['PAY_TO_READ_MIN_WORDS']

    @property
    def can_apply_pay_to_read(self):
        """Signed books with enough published words and no Pay-to-Read yet."""
        if not self.is_signed or self.paid_from_chapter:
            return False
        if self.total_words < self.pay_to_read_min_words:
            return False
        return not self.pay_to_read_applications.filter(status='pending').exists()

    @property
    def contract_cooldown_until(self):
        """After a rejection the author waits 24 hours before applying again."""
        app = self.applications.first()
        until = app.reapply_at if app else None
        return until if until and until > timezone.now() else None

    @property
    def can_apply_for_contract(self):
        return (self.is_info_complete and self.total_words >= settings.BONOVELA['CONTRACT_MIN_WORDS']
                and not self.contract_cooldown_until)


class Chapter(models.Model):
    STATUS_DRAFT = 'draft'
    STATUS_PUBLISHED = 'published'
    STATUS_SCHEDULED = 'scheduled'  # auto-publish at [scheduled_for]
    STATUS_REVISION = 'revision'  # sent back by an editor
    STATUS_TRASH = 'trash'
    STATUS_REMOVED = 'removed'  # taken down by an editor
    STATUS_CHOICES = [
        (STATUS_DRAFT, 'Draft'),
        (STATUS_SCHEDULED, 'Scheduled'),
        (STATUS_PUBLISHED, 'Published'),
        (STATUS_REVISION, 'Needs revision'),
        (STATUS_TRASH, 'Trash'),
        (STATUS_REMOVED, 'Removed'),
    ]

    story = models.ForeignKey(Story, on_delete=models.CASCADE, related_name='chapters')
    number = models.PositiveIntegerField()
    title = models.CharField(max_length=120, blank=True)
    content = models.TextField(blank=True)
    note = models.TextField(blank=True, help_text="Author's note shown after the chapter.")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_DRAFT, db_index=True)
    previous_status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_DRAFT)
    word_count = models.PositiveIntegerField(default=0)
    scheduled_for = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    # Editorial chapter review (after publishing).
    REVIEW_PENDING, REVIEW_APPROVED, REVIEW_FLAGGED = 'pending', 'approved', 'flagged'
    REVIEW_CHOICES = [(REVIEW_PENDING, 'Pending review'), (REVIEW_APPROVED, 'Approved'), (REVIEW_FLAGGED, 'Flagged')]
    review_status = models.CharField(max_length=10, choices=REVIEW_CHOICES, default=REVIEW_PENDING, db_index=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='+')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    # Duplicate Content Detector: why the last publish was stopped ({} = clear).
    integrity = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['story', 'number']
        unique_together = ('story', 'number')

    def __str__(self):
        return f'{self.story} \u00b7 {self.label}'

    def save(self, *args, **kwargs):
        # Every chapter gets the same clean layout (spacing only, never words).
        from .formatting import format_chapter
        self.content = format_chapter(self.content)
        self.word_count = word_count(self.content)
        super().save(*args, **kwargs)

    @property
    def label(self):
        return f'{self.number:03d}'

    @property
    def display_title(self):
        return self.title or f'Chapter {self.number}'

    @property
    def is_free(self):
        # Free until Pay-to-Read is approved; then locked from that chapter on
        # (Plus members still read locked short-story chapters).
        story = self.story
        return story.paid_from_chapter is None or self.number < story.paid_from_chapter

    @property
    def price(self):
        """Coins to unlock: 0 when free; a novel chapter's price follows its
        word count (Store Settings price bands); None when its length is
        outside every band (it can't be sold until fixed)."""
        if self.is_free:
            return 0
        if self.story.is_short:  # Short Stories are read with the Short Story Membership
            return settings.BONOVELA['SHORT_CHAPTER_PRICE']
        from apps.wallet.models import StoreSettings
        return StoreSettings.current().chapter_price(self.word_count)

    @staticmethod
    def length_error(words: int, publishing=True):
        """Why a chapter of [words] can't be saved (over the maximum) or
        published (outside the range), or ''."""
        lo, hi = settings.BONOVELA['CHAPTER_WORDS']
        if words > hi or (publishing and words < lo):
            return f'Chapters must be {lo:,}\u2013{hi:,} words. This one has {words:,}.'
        return ''

    def publish(self):
        """Raises ValidationError when the chapter is outside the word range."""
        error = self.length_error(word_count(self.content))
        if error:
            raise ValidationError(error)
        from apps.editorial.integrity import guard_publish
        guard_publish(self)  # raises DuplicateContent for a repeated chapter
        self.status = self.STATUS_PUBLISHED
        self.published_at = self.published_at or timezone.now()
        self.scheduled_for = None
        self.save()
        if self.story.status == Story.STATUS_DRAFT:
            self.story.status = Story.STATUS_ONGOING
            self.story.save(update_fields=['status', 'updated_at'])

    def move_to_trash(self):
        self.previous_status = self.status
        self.status = self.STATUS_TRASH
        self.save()

    def restore(self):
        self.status = self.previous_status if self.previous_status != self.STATUS_TRASH else self.STATUS_DRAFT
        self.save()


class ChapterRevision(models.Model):
    """An edit to a published chapter of a signed book. The live chapter
    keeps its text until the book's Senior Editor approves the edit. While
    the author is still working on it (left the editor without releasing)
    it is an unsent draft the editor doesn't see."""

    STATUS_DRAFT = 'draft'
    STATUS_PENDING, STATUS_APPROVED, STATUS_REJECTED = 'pending', 'approved', 'rejected'
    STATUS_CHOICES = [(STATUS_PENDING, 'Pending review'), (STATUS_APPROVED, 'Approved'), (STATUS_REJECTED, 'Rejected')]
    ALL_STATUSES = [(STATUS_DRAFT, 'Not sent yet'), *STATUS_CHOICES]

    chapter = models.ForeignKey(Chapter, on_delete=models.CASCADE, related_name='revisions')
    title = models.CharField(max_length=120, blank=True)
    content = models.TextField()
    note = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=ALL_STATUSES, default=STATUS_PENDING, db_index=True)
    reason = models.CharField(max_length=300, blank=True, help_text="Editor's reason when rejecting")
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def save(self, *args, **kwargs):
        from .formatting import format_chapter
        self.content = format_chapter(self.content)
        super().save(*args, **kwargs)

    @property
    def word_count(self):
        return word_count(self.content)


class StoryRevision(models.Model):
    """Changes to a signed book's cover or information. The book keeps its
    current details until its Senior Editor approves the change."""

    STATUS_PENDING, STATUS_APPROVED, STATUS_REJECTED = 'pending', 'approved', 'rejected'
    STATUS_CHOICES = ChapterRevision.STATUS_CHOICES
    # Fields an author can change on a signed book (Story Length can't change).
    FIELDS = {'title': 'Title', 'language': 'Language', 'audience': 'Target audience',
              'content_rating': 'Content rating', 'cover_index': 'Recommended cover', 'novel_type': 'Novel type',
              'genre': 'Genre', 'tags': 'Tags', 'synopsis': 'Synopsis'}

    story = models.ForeignKey(Story, on_delete=models.CASCADE, related_name='revisions')
    data = models.JSONField(default=dict, help_text='New values; genre is an id, tags a list of ids')
    cover = models.ImageField(upload_to='covers/', blank=True)
    remove_cover = models.BooleanField(default=False)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)
    reason = models.CharField(max_length=300, blank=True, help_text="Editor's reason when rejecting")
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def changes(self):
        """[(label, old, new)] for the editor."""
        s = self.story
        out = []
        for key, value in self.data.items():
            if key == 'genre':
                old, new = s.genre.name if s.genre else '\u2014', Genre.objects.filter(pk=value).first()
                new = new.name if new else '\u2014'
            elif key == 'tags':
                old = ', '.join(s.tags.values_list('name', flat=True)) or '\u2014'
                new = ', '.join(Tag.objects.filter(pk__in=value).values_list('name', flat=True)) or '\u2014'
            else:
                old, new = getattr(s, key), value
            out.append((self.FIELDS.get(key, key), old, new))
        if self.cover:
            out.append(('Cover', 'Current cover', 'New uploaded cover'))
        elif self.remove_cover:
            out.append(('Cover', 'Uploaded cover', 'Removed'))
        return out

    def apply(self):
        s = self.story
        for key, value in self.data.items():
            if key == 'genre':
                s.genre_id = value
            elif key != 'tags':
                setattr(s, key, value)
        if self.cover:
            s.cover, s.cover_index = self.cover, -1
        elif self.remove_cover and s.cover:
            s.cover.delete(save=False)
        s.save()
        if 'tags' in self.data:
            s.tags.set(self.data['tags'])


def submit_story_edit(story, data, cover=None, remove_cover=False):
    """A signed book's information or cover changes: queue it for the Senior
    Editor, merged into any edit already waiting. Returns the revision, or
    None when nothing changed."""
    data = {k: v for k, v in data.items() if k in StoryRevision.FIELDS}
    if not data and not cover and not remove_cover:
        return None
    rev = story.revisions.filter(status=StoryRevision.STATUS_PENDING).first() or StoryRevision(story=story)
    rev.data = {**(rev.data or {}), **data}
    if cover:
        rev.cover, rev.remove_cover = cover, False
    elif remove_cover:
        rev.cover, rev.remove_cover = None, True
    rev.save()
    return rev


def submit_chapter_edit(chapter, title, content, note='', publish=False):
    """Edit a chapter, following the book's rules: blocked while the book is
    under contract review. A published chapter of a signed book keeps its
    live text: leaving the editor keeps the change as an unsent draft, and
    only releasing it ([publish]) sends it to the Senior Editor.
    Returns 'saved', 'unchanged', 'draft' or 'review'."""
    from django.core.exceptions import ValidationError

    from .formatting import format_chapter
    story = chapter.story
    if chapter.pk and story.under_review:
        raise ValidationError(story.lock_reason)
    if chapter.pk and story.is_signed and chapter.status == Chapter.STATUS_PUBLISHED:
        revs = ChapterRevision.objects.filter(chapter=chapter)
        draft = revs.filter(status=ChapterRevision.STATUS_DRAFT).first()
        same = ((title or '') == chapter.title and format_chapter(content) == chapter.content
                and (note or '') == chapter.note)
        if same:
            if draft:
                draft.delete()  # changed back: nothing left to send
            return 'unchanged'
        if publish:
            revs.filter(status=ChapterRevision.STATUS_PENDING).update(
                status=ChapterRevision.STATUS_REJECTED, reason='Replaced by a newer edit')
        rev = draft or ChapterRevision(chapter=chapter)
        rev.title, rev.content, rev.note = title, content, note
        rev.status = ChapterRevision.STATUS_PENDING if publish else ChapterRevision.STATUS_DRAFT
        rev.save()
        return 'review' if publish else 'draft'
    chapter.title, chapter.content, chapter.note = title, content, note
    chapter.save()
    return 'saved'



class StoryView(models.Model):
    """One reader's view of a book; a book's views count each reader once."""

    story = models.ForeignKey(Story, on_delete=models.CASCADE, related_name='viewers')
    # 'u<user id>' when signed in, else 'd<app device id>' or 'ip<address>'.
    viewer = models.CharField(max_length=80)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['story', 'viewer'], name='one_view_per_reader')]
