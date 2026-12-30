"""One-off repair for the live server (Dec 2026): migrations were once created
on the server itself, so its database already has the project's tables and
columns, recorded under the server's own migration names. For every project
app this marks the project's migrations as applied, after checking that the
database really matches the models, and runs the data steps those
migrations carry. A migration with a data step this command doesn't know is
never skipped: the command stops and changes nothing.

    python manage.py repair_migrations            # report only, changes nothing
    python manage.py repair_migrations --apply    # do it
"""

import importlib

from django.apps import apps as django_apps
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, migrations as ops, models, transaction
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django.utils import timezone


def _run_apply(app, name):
    importlib.import_module(f'apps.{app}.migrations.{name}').apply(django_apps, None)


def _promotions_announced():
    """editorial 0017, gently: promotions that started/ended before the
    notices existed and were never announced are marked as announced, so the
    scheduled job doesn't send old "live"/"ended" notices. Announced ones keep
    their dates."""
    Promotion = django_apps.get_model('editorial', 'Promotion')
    now = timezone.now()
    live = Promotion.objects.filter(starts_at__lte=now, live_notified_at__isnull=True).update(live_notified_at=now)
    ended = Promotion.objects.filter(ends_at__lte=now, ended_notified_at__isnull=True).update(ended_notified_at=now)
    return f'{live} started and {ended} ended promotion(s) marked as already announced'


# Data steps this command knows: (app, migration) -> (what it is, how to run it here).
DATA_STEPS = {
    ('wallet', '0013_final_corrections_store'): (
        'Coin packages, membership plans and chapter prices',
        lambda: _run_apply('wallet', '0013_final_corrections_store')),
    ('editorial', '0021_final_corrections_shelves'): (
        'Discover tabs and Short Stories shelves', lambda: _run_apply('editorial', '0021_final_corrections_shelves')),
    ('wallet', '0016_remove_trial_badge'): (
        'Take the free-trial badge off the plans', lambda: _run_apply('wallet', '0016_remove_trial_badge')),
    ('editorial', '0017_promotion_dates_and_notices'): (
        'Mark old promotions as already announced', _promotions_announced),
}


def project_apps():
    return [c.label for c in django_apps.get_app_configs() if c.name.startswith('apps.')]


def has_data_step(migration):
    return any(isinstance(op, (ops.RunPython, ops.RunSQL)) for op in migration.operations)


class Command(BaseCommand):
    help = 'Record the project migrations whose tables already exist, then run their data steps.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Make the changes (default: report only).')

    def handle(self, *args, apply=False, **opts):
        loader = MigrationLoader(connection)
        pending = self._pending(loader)
        # editorial 0017 may have been recorded by the first version of this
        # command without its data step: its gentle fix is safe to repeat.
        extra = []
        if ('editorial', '0017_promotion_dates_and_notices') not in pending and self._unannounced_promotions():
            extra.append(('editorial', '0017_promotion_dates_and_notices'))
        if not pending and not extra:
            self.stdout.write(self.style.SUCCESS('Nothing to repair: every migration is recorded.'))
            return
        if pending:
            self.stdout.write('Migrations to record as applied (their tables already exist):')
            for app, name in pending:
                self.stdout.write(f'  {app}.{name}')
        unknown = [key for key in pending if has_data_step(loader.graph.nodes[key]) and key not in DATA_STEPS]
        if unknown:
            raise CommandError('These migrations carry data steps this command does not know, so nothing was '
                               'changed. Send this output: ' + ', '.join(f'{a}.{n}' for a, n in unknown))
        problems = self._schema_problems()
        if problems:
            for p in problems:
                self.stdout.write(self.style.ERROR(f'  MISSING {p}'))
            raise CommandError('The database does not match the models: nothing was changed. Send this output.')
        self.stdout.write(self.style.SUCCESS('Database tables and columns match the models.'))
        steps = [key for key in pending if key in DATA_STEPS] + extra
        for key in steps:
            self.stdout.write(f'Data step to run: {DATA_STEPS[key][0]} ({key[0]}.{key[1]})')
        if ('editorial', '0021_final_corrections_shelves') in steps:
            for line in self._shelf_picks_removed():
                self.stdout.write(self.style.WARNING(f'  Picks on a shelf the spec removes: {line}'))
        if not apply:
            self.stdout.write(self.style.WARNING('Report only. Run again with --apply to make these changes.'))
            return
        recorder = MigrationRecorder(connection)
        with transaction.atomic():
            for app, name in pending:
                recorder.record_applied(app, name)
            for key in steps:
                result = DATA_STEPS[key][1]()
                self.stdout.write(f'  ran: {DATA_STEPS[key][0]}' + (f' ({result})' if result else ''))
        left = self._pending(MigrationLoader(connection))
        if left:
            raise CommandError(f'Still not recorded: {left}')
        self.stdout.write(self.style.SUCCESS('Done. "python manage.py migrate" now has nothing to apply.'))

    def _pending(self, loader):
        """Every project migration the database hasn't recorded, in order."""
        labels = set(project_apps())
        out = []
        for leaf in loader.graph.leaf_nodes():
            if leaf[0] not in labels:
                continue
            for key in loader.graph.forwards_plan(leaf):
                if key[0] in labels and key not in loader.applied_migrations and key not in out:
                    out.append(key)
        return out

    def _unannounced_promotions(self):
        Promotion = django_apps.get_model('editorial', 'Promotion')
        now = timezone.now()
        try:
            return (Promotion.objects.filter(starts_at__lte=now, live_notified_at__isnull=True).exists()
                    or Promotion.objects.filter(ends_at__lte=now, ended_notified_at__isnull=True).exists())
        except Exception:  # noqa: BLE001 - columns not there yet: nothing to fix here
            return False

    def _schema_problems(self):
        problems = []
        with connection.cursor() as c:
            tables = set(connection.introspection.table_names(c))
            for label in project_apps():
                for model in django_apps.get_app_config(label).get_models():
                    meta = model._meta
                    if not meta.managed or meta.proxy:
                        continue
                    if meta.db_table not in tables:
                        problems.append(f'table {meta.db_table}')
                        continue
                    cols = {d.name: d for d in connection.introspection.get_table_description(c, meta.db_table)}
                    for field in meta.local_fields:
                        if not field.column:
                            continue
                        if field.column not in cols:
                            problems.append(f'column {meta.db_table}.{field.column}')
                        elif isinstance(field, models.CharField) and field.max_length:
                            # PostgreSQL reports a varchar's length as display_size, SQLite as internal_size.
                            size = cols[field.column].display_size or cols[field.column].internal_size or 0
                            if size not in (0, -1, field.max_length) and size < field.max_length:
                                problems.append(f'length of {meta.db_table}.{field.column} '
                                                f'({size}, needs {field.max_length})')
                    for m2m in meta.local_many_to_many:
                        through = m2m.remote_field.through
                        if through._meta.auto_created and through._meta.db_table not in tables:
                            problems.append(f'table {through._meta.db_table}')
        return problems

    def _shelf_picks_removed(self):
        """Books the Chief Editor placed on shelves the spec replaces."""
        spec = importlib.import_module('apps.editorial.migrations.0021_final_corrections_shelves')
        ShelfCategory = django_apps.get_model('editorial', 'ShelfCategory')
        ShelfBook = django_apps.get_model('editorial', 'ShelfBook')
        going = []
        for name, _, sections in spec.NOVEL_TABS:
            keep = {t.lower() for t, _ in sections}
            for cat in ShelfCategory.objects.filter(kind='novel', name__iexact=name):
                going += [s for s in cat.shelves.all() if s.title.strip().lower() not in keep]
        names = [n for n, _ in spec.SHORT_GROUPS]
        for cat in ShelfCategory.objects.filter(kind='short', name__in=spec.OLD_SHORT_DEFAULTS).exclude(name__in=names):
            going += list(cat.shelves.all())
        for name, sections in spec.SHORT_GROUPS:
            keep = {t.lower() for t, _ in sections}
            for cat in ShelfCategory.objects.filter(kind='short', name__iexact=name):
                going += [s for s in cat.shelves.all() if s.title.strip().lower() not in keep]
        out = []
        for shelf in going:
            n = ShelfBook.objects.filter(shelf=shelf).count()
            if n:
                titles = ', '.join(ShelfBook.objects.filter(shelf=shelf).values_list('story__title', flat=True)[:10])
                out.append(f'{shelf.category.name} > {shelf.title}: {n} book(s) ({titles})')
        return out
