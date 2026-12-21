"""Reader referrals: every registered reader has a referral code (their
account code) and link. A referral counts when the invited person signs up
with the code AND completes a verified paid purchase. After REQUIRED
qualifying referrals the reader can claim REWARD bonus, once. Everything is
decided here on the server."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import IPLog, Referral, ReferralReward, User

REQUIRED = 24
REWARD = 350
REWARD_DAYS = 30  # how long the claimed bonus stays usable


def code_for(user):
    if not user.public_id:
        user.assign_public_id()
    return user.public_id


def link_for(user):
    return settings.SITE_URL.rstrip('/') + f'/signup/?ref={code_for(user)}'


def attach(new_user, code, ip=None):
    """Called right after sign-up with the code the person used. Unknown
    codes, self-referrals and second referrals are ignored."""
    code = (code or '').strip().upper()
    if not code:
        return None
    referrer = User.objects.filter(public_id=code, is_active=True).exclude(pk=new_user.pk).first()
    if not referrer or Referral.objects.filter(referred=new_user).exists():
        return None
    blocked = ''
    if ip and IPLog.objects.filter(user=referrer, ip=ip).exists():
        blocked = "Signed up from the referrer's own IP address"
    try:
        return Referral.objects.create(referrer=referrer, referred=new_user, signup_ip=ip, blocked_reason=blocked)
    except IntegrityError:
        return None


def purchase_made(user):
    """A verified paid purchase: the first one makes the referral count."""
    Referral.objects.filter(referred=user, qualified_at__isnull=True, blocked_reason='').update(
        qualified_at=timezone.now())


def status(user):
    done = Referral.objects.filter(referrer=user, qualified_at__isnull=False, blocked_reason='').count()
    claimed = ReferralReward.objects.filter(user=user).exists()
    return {
        'code': code_for(user), 'link': link_for(user), 'required': REQUIRED, 'reward': REWARD,
        'qualified': min(done, REQUIRED), 'invited': Referral.objects.filter(referrer=user).count(),
        'claimable': done >= REQUIRED and not claimed, 'claimed': claimed,
    }


@transaction.atomic
def claim(user):
    from apps.wallet.services import grant_bonus
    User.objects.select_for_update().get(pk=user.pk)  # one claim at a time
    if ReferralReward.objects.filter(user=user).exists():
        raise ValidationError('You have already claimed your referral reward.')
    done = Referral.objects.filter(referrer=user, qualified_at__isnull=False, blocked_reason='').count()
    if done < REQUIRED:
        raise ValidationError(f'{REQUIRED - done} more successful referral(s) to go.')
    ReferralReward.objects.create(user=user, bonus=REWARD, referrals=done)
    grant_bonus(user, REWARD, 'Invite Friends & Earn', days=REWARD_DAYS)
    return REWARD
