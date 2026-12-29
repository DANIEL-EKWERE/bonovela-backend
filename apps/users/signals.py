from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import User


@receiver(post_save, sender=User)
def welcome_new_user(sender, instance, created, **kwargs):
    """Every account gets an empty wallet and a welcome note (no welcome
    coins or bonus)."""
    if not created:
        return
    from apps.engagement.models import InboxMessage
    from apps.wallet.models import Wallet

    Wallet.objects.get_or_create(user=instance, defaults={'coins': 0})
    InboxMessage.objects.create(
        user=instance,
        title='Welcome to Bonovela \U0001f497',
        body='Happy reading! The first chapters of every novel are free.',
    )
