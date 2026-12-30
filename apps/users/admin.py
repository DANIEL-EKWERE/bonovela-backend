from django.contrib import admin
from django.contrib.auth.admin import UserAdmin

from .models import AccountDeletion, DeviceToken, Follow, User


@admin.register(User)
class BonovelaUserAdmin(UserAdmin):
    list_display = ('email', 'username', 'pen_name', 'role', 'is_suspended', 'date_joined')
    list_filter = ('role', 'is_suspended', 'provider', 'is_staff')
    search_fields = ('email', 'username', 'pen_name')
    ordering = ('-date_joined',)
    fieldsets = UserAdmin.fieldsets + (
        ('Bonovela', {'fields': ('role', 'pen_name', 'about', 'avatar', 'provider', 'email_verified',
                                 'reader_type', 'language', 'is_suspended')}),
    )


admin.site.register(Follow)


@admin.register(AccountDeletion)
class AccountDeletionAdmin(admin.ModelAdmin):
    list_display = ('id', 'status', 'role', 'source', 'requested_at', 'completed_at', 'handled_by')
    list_filter = ('status', 'source', 'role')
    readonly_fields = ('user', 'email_hash', 'role', 'source', 'reason', 'review_reasons', 'requested_at',
                       'completed_at', 'handled_by')
    actions = ['finish_deletion']

    @admin.action(description='Finish deletion (after settling contracts and payouts)')
    def finish_deletion(self, request, queryset):
        from .deletion import delete_account
        done = 0
        for rec in queryset.filter(status=AccountDeletion.STATUS_REVIEW, user__isnull=False):
            delete_account(rec.user, source=rec.source, reason=rec.reason, handled_by=request.user)
            done += 1
        self.message_user(request, f'Finished {done} deletion(s).')


@admin.register(DeviceToken)
class DeviceTokenAdmin(admin.ModelAdmin):
    list_display = ('user', 'platform', 'updated_at')
    list_filter = ('platform',)
    search_fields = ('user__email',)
    raw_id_fields = ('user',)
