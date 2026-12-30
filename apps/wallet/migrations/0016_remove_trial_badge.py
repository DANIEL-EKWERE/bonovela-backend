"""The free 24-hour trial is switched off (Dec 2026): take its badge off the plans."""

from django.db import migrations


def apply(apps, schema_editor):
    SubscriptionPlan = apps.get_model('wallet', 'SubscriptionPlan')
    for plan in SubscriptionPlan.objects.exclude(badge=''):
        if 'trial' in plan.badge.lower():
            plan.badge = ''
            plan.save(update_fields=['badge'])


class Migration(migrations.Migration):

    dependencies = [('wallet', '0015_refunds_disputes')]

    operations = [migrations.RunPython(apply, migrations.RunPython.noop)]
