"""Coin Store and Short Story Membership as Bonovela specified (Dec 2026).

App prices come from Google Play / the App Store per country (the notes give
the Nigeria prices to set there); price_cents is the website's dollar price.
Old packages and plans are switched off, not deleted, so history stays."""

from django.db import migrations

# (coins, bonus, web cents, product, first-purchase product, first-purchase bonus, local note)
PACKAGES = [
    (50, 0, 55, 'coins_50', 'coins_50_first', 100, '\u20a6715 \u00b7 first purchase \u20a6660 (+100 bonus = 150 coins)'),
    (100, 0, 105, 'coins_100', '', 0, '\u20a61,510'),
    (400, 40, 420, 'coins_400', '', 0, '\u20a66,174'),
    (1000, 200, 1050, 'coins_1000', '', 0, '\u20a615,450'),
    (2000, 600, 2100, 'coins_2000', 'coins_2000_first', 0, '\u20a630,950 \u00b7 first purchase \u20a629,990'),
    (5000, 2000, 5250, 'coins_5000', '', 0, '\u20a677,950'),
]
# (name, days, web cents ~ the Naira price, product, period, local note)
PLANS = [
    ('Daily', 1, 147, 'membership_daily', 'day', '\u20a62,200 / 24 hours'),
    ('Weekly', 7, 1033, 'membership_weekly', 'week', '\u20a615,500 / 7 days'),
    ('Monthly', 30, 2300, 'membership_monthly', 'month', '\u20a634,500 / 30 days'),
]
BANDS = [[600, 899, 18], [900, 999, 22], [1000, 1299, 25], [1300, 1499, 28], [1500, 1699, 30], [1700, 2000, 35]]


def apply(apps, schema_editor):
    CoinPackage = apps.get_model('wallet', 'CoinPackage')
    SubscriptionPlan = apps.get_model('wallet', 'SubscriptionPlan')
    StoreSettings = apps.get_model('wallet', 'StoreSettings')

    kept = []
    for i, (coins, bonus, cents, pid, first, first_bonus, note) in enumerate(PACKAGES):
        pkg = CoinPackage.objects.filter(coins=coins).order_by('pk').first() or CoinPackage(coins=coins)
        pkg.bonus, pkg.price_cents, pkg.product_id = bonus, cents, pid
        pkg.first_purchase_product_id, pkg.first_purchase_bonus = first, first_bonus
        pkg.local_price_note, pkg.order, pkg.is_active = note, i, True
        pkg.tag = 'First purchase offer' if first else ''
        pkg.save()
        kept.append(pkg.pk)
    CoinPackage.objects.exclude(pk__in=kept).update(is_active=False)

    kept = []
    for i, (name, days, cents, pid, period, note) in enumerate(PLANS):
        plan = SubscriptionPlan.objects.filter(name=name).order_by('pk').first() or SubscriptionPlan(name=name)
        plan.days, plan.price_cents, plan.product_id, plan.period = days, cents, pid, period
        plan.old_price_cents, plan.local_price_note, plan.order, plan.is_active = None, note, i, True
        plan.billing_note = 'Renews automatically \u00b7 cancel any time in your store account'
        plan.badge = 'FREE TRIAL' if name == 'Daily' else ''
        plan.save()
        kept.append(plan.pk)
    SubscriptionPlan.objects.exclude(pk__in=kept).update(is_active=False)

    settings_row = StoreSettings.objects.first() or StoreSettings()
    settings_row.chapter_price_bands, settings_row.trial_hours = BANDS, 24
    settings_row.save()


class Migration(migrations.Migration):

    dependencies = [('wallet', '0012_store_purchases_membership')]

    operations = [migrations.RunPython(apply, migrations.RunPython.noop)]
