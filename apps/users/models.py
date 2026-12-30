from django.contrib.auth.models import AbstractUser, UserManager
from django.db import models


class BonovelaUserManager(UserManager):
    """Email is the login; username is derived from it when omitted."""

    def create_user(self, username=None, email=None, password=None, **extra):
        if not username:
            username = (email or '').split('@')[0] or None
        return super().create_user(username, email, password, **extra)

    def create_superuser(self, username=None, email=None, password=None, **extra):
        if not username:
            username = (email or '').split('@')[0] or None
        extra.setdefault('role', User.ROLE_ADMIN)
        return super().create_superuser(username, email, password, **extra)


class User(AbstractUser):
    ROLE_READER = 'reader'
    ROLE_AUTHOR = 'author'
    ROLE_SE = 'se'  # Senior Editor: manages books and authors, first contract review, requests promotions
    ROLE_CE = 'ce'  # Chief Editor: contracts, promotions, oversees editors
    ROLE_CREATOR = 'creator'  # Drama Creator: uploads short dramas
    ROLE_MARKETING = 'marketing'  # banners, promo codes, broadcasts
    ROLE_FINANCE = 'finance'  # revenue reports and author payouts
    ROLE_ADMIN = 'admin'
    ROLE_CHOICES = [
        (ROLE_READER, 'Reader'),
        (ROLE_AUTHOR, 'Author'),
        (ROLE_SE, 'Senior Editor'),
        (ROLE_CE, 'Chief Editor'),
        (ROLE_CREATOR, 'Drama Creator'),
        (ROLE_MARKETING, 'Marketing'),
        (ROLE_FINANCE, 'Finance'),
        (ROLE_ADMIN, 'Admin'),
    ]
    EDITOR_ROLES = (ROLE_SE, ROLE_CE)

    PROVIDER_CHOICES = [('email', 'Email'), ('google', 'Google'), ('apple', 'Apple'), ('facebook', 'Facebook')]

    email = models.EmailField(unique=True)
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default=ROLE_READER, db_index=True)
    pen_name = models.CharField(max_length=60, blank=True)
    about = models.TextField(blank=True, max_length=500)
    avatar = models.ImageField(upload_to='avatars/', blank=True)
    # Random code behind the Reader / Author / Staff IDs (apps.users.ids).
    public_id = models.CharField(max_length=8, unique=True, null=True, blank=True, editable=False)
    provider = models.CharField(max_length=10, choices=PROVIDER_CHOICES, default='email')
    email_verified = models.BooleanField(default=False)
    # Onboarding preference from the app ("Choose a type").
    reader_type = models.CharField(max_length=10, blank=True, choices=[('female', 'Female'), ('male', 'Male')])
    language = models.CharField(max_length=30, default='English')
    is_suspended = models.BooleanField(default=False)
    # Editorial team: a Senior Editor's supervisor is the Chief Editor.
    supervisor = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='team')
    # Editor who brought this author to Bonovela.
    recruited_by = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='recruits')
    kyc_verified = models.BooleanField(default=False, help_text='Identity checked for contract payments')
    author_policy_agreed_at = models.DateTimeField(null=True, blank=True,
                                                   help_text='When they agreed to the Author Policy')
    # Senior Editors work on one desk; authors choose an editor from the desk
    # matching their book when they apply for a contract.
    DESK_NOVELS, DESK_SHORTS = 'novels', 'shorts'
    DESK_CHOICES = [(DESK_NOVELS, 'Novels'), (DESK_SHORTS, 'Short Stories')]
    desk = models.CharField(max_length=6, choices=DESK_CHOICES, default=DESK_NOVELS)

    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = ['username']

    objects = BonovelaUserManager()

    class Meta:
        ordering = ['-date_joined']

    def __str__(self):
        return self.display_name

    def assign_public_id(self):
        from django.db import IntegrityError, transaction

        from .ids import new_code
        for _ in range(10):
            code = new_code()
            if type(self).objects.filter(public_id=code).exists():
                continue
            self.public_id = code
            if not self.pk:
                return
            try:
                with transaction.atomic():
                    type(self).objects.filter(pk=self.pk, public_id__isnull=True).update(public_id=code)
                self.refresh_from_db(fields=['public_id'])
                return
            except IntegrityError:
                continue
        raise RuntimeError('Could not assign a unique ID')

    def save(self, *args, **kwargs):
        if not self.public_id:
            from .ids import new_code
            self.public_id = new_code()
            while type(self).objects.filter(public_id=self.public_id).exclude(pk=self.pk).exists():
                self.public_id = new_code()
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = {*kwargs['update_fields'], 'public_id'}
        super().save(*args, **kwargs)

    @property
    def display_name(self):
        return self.pen_name or self.get_full_name() or self.username

    @property
    def is_author(self):
        return self.role == self.ROLE_AUTHOR

    @property
    def is_editor(self):
        return self.role in self.EDITOR_ROLES

    @property
    def is_drama_creator(self):
        return self.role == self.ROLE_CREATOR

    @property
    def is_marketing(self):
        return self.role == self.ROLE_MARKETING

    @property
    def is_finance(self):
        return self.role == self.ROLE_FINANCE

    @property
    def is_platform_admin(self):
        return self.role == self.ROLE_ADMIN or self.is_superuser

    @property
    def is_staff_member(self):
        """Bonovela staff (admin, editors, marketing, finance), not readers or authors."""
        return self.is_platform_admin or self.is_editor or self.is_marketing or self.is_finance


class Follow(models.Model):
    """A reader following an author."""

    follower = models.ForeignKey(User, on_delete=models.CASCADE, related_name='following_set')
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name='follower_set')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('follower', 'author')

    def __str__(self):
        return f'{self.follower} \u2192 {self.author}'


class IPLog(models.Model):
    """IP addresses an account has used (sign-up, sign-in, book submissions,
    dashboard visits). Editors use it to spot one author behind several
    accounts."""

    EVENT_CHOICES = [('signup', 'Sign-up'), ('login', 'Sign-in'), ('submit', 'Book submission'), ('visit', 'Visit')]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='ip_logs')
    ip = models.GenericIPAddressField()
    first_event = models.CharField(max_length=10, choices=EVENT_CHOICES)
    last_event = models.CharField(max_length=10, choices=EVENT_CHOICES)
    user_agent = models.CharField(max_length=255, blank=True)
    hits = models.PositiveIntegerField(default=1)
    first_seen = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [('user', 'ip')]
        ordering = ['-last_seen']

    def __str__(self):
        return f'{self.user} \u00b7 {self.ip}'


def author_policy():
    """The Bonovela Author Policy (Content Integrity, Quality Control &
    Zero-Tolerance): {'title', 'blocks': [{'type': h1|h2|h3|p|li, 'text'}]}."""
    import json
    from pathlib import Path
    data = json.loads((Path(__file__).parent / 'data' / 'author_policy.json').read_text(encoding='utf-8'))
    # For pages: consecutive list items grouped into one 'ul' block.
    grouped = []
    for b in data['blocks']:
        if b['type'] == 'li':
            if not grouped or grouped[-1]['type'] != 'ul':
                grouped.append({'type': 'ul', 'items': []})
            grouped[-1]['items'].append(b['text'])
        else:
            grouped.append(b)
    data['grouped'] = grouped
    return data


class Referral(models.Model):
    """A reader invited another person. It counts toward the referrer's
    reward only once the invited account makes its first verified paid
    purchase ([qualified_at]); signing up alone doesn't count."""

    referrer = models.ForeignKey(User, on_delete=models.CASCADE, related_name='referrals')
    referred = models.OneToOneField(User, on_delete=models.CASCADE, related_name='referred_by')
    signup_ip = models.GenericIPAddressField(null=True, blank=True)
    # Not counted (e.g. signed up from the referrer's own IP address).
    blocked_reason = models.CharField(max_length=120, blank=True)
    qualified_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class ReferralReward(models.Model):
    """The referral reward, claimed once per reader."""

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='referral_reward')
    bonus = models.PositiveIntegerField()
    referrals = models.PositiveIntegerField()
    claimed_at = models.DateTimeField(auto_now_add=True)


class AccountDeletion(models.Model):
    """A request to delete an account (Google Play / privacy law).

    Most accounts are erased at once ([STATUS_DONE]). Accounts with a
    contract, dramas or money still owed are switched off at once and wait
    for staff to finish ([STATUS_REVIEW]); payment and contract records are
    kept as the law requires, without the person's details."""

    STATUS_REVIEW, STATUS_DONE = 'review', 'done'
    STATUS_CHOICES = [(STATUS_REVIEW, 'Waiting for staff'), (STATUS_DONE, 'Deleted')]
    SOURCE_CHOICES = [('app', 'App'), ('web', 'Website'), ('support', 'Support')]

    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='deletions')
    # SHA-256 of the email at request time, so support can confirm a request
    # without keeping the address.
    email_hash = models.CharField(max_length=64, db_index=True)
    role = models.CharField(max_length=10, blank=True)
    source = models.CharField(max_length=8, choices=SOURCE_CHOICES)
    reason = models.TextField(blank=True, max_length=1000)
    review_reasons = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=8, choices=STATUS_CHOICES, db_index=True)
    handled_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    requested_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['status', '-requested_at']

    def __str__(self):
        return f'Deletion #{self.pk} \u00b7 {self.get_status_display()}'


class DeviceToken(models.Model):
    """A phone's Firebase Cloud Messaging token, linked to the account
    signed in on it (empty for signed-out phones). Used to send pushes."""

    PLATFORM_CHOICES = [('android', 'Android'), ('ios', 'iOS')]

    token = models.CharField(max_length=512, unique=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name='devices')
    platform = models.CharField(max_length=8, choices=PLATFORM_CHOICES, default='android')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']

    def __str__(self):
        return f'{self.get_platform_display()} \u00b7 {self.user or "signed out"}'
