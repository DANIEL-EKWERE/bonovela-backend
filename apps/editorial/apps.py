from django.apps import AppConfig


class EditorialConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.editorial'

    def ready(self):
        from django.db.models.signals import post_delete, post_save

        from apps.catalog.models import Chapter

        from .similarity import refresh_index

        def _changed(sender, **kwargs):
            refresh_index()

        def _published(sender, instance, **kwargs):
            # A newly published chapter may make a signed book Pay-to-Read eligible.
            if instance.status == Chapter.STATUS_PUBLISHED:
                from django.db import transaction

                from .services import check_pay_to_read_eligibility
                story_id = instance.story_id
                transaction.on_commit(lambda: check_pay_to_read_eligibility(story_id))

        post_save.connect(_changed, sender=Chapter, dispatch_uid='editorial-similarity-save')
        post_save.connect(_published, sender=Chapter, dispatch_uid='editorial-pay-to-read-eligible')
        post_delete.connect(_changed, sender=Chapter, dispatch_uid='editorial-similarity-delete')
