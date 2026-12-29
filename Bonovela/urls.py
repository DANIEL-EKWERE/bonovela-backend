from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path, re_path
from django.views.generic import TemplateView
from django.views.static import serve
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

from apps.users import views as user_views

urlpatterns = [
    # Raw Django admin, kept off the obvious URL.
    path('bv-admin/database/', admin.site.urls),
    path('api/schema/', SpectacularAPIView.as_view(), name='schema'),
    path('api/docs/', SpectacularSwaggerView.as_view(url_name='schema'), name='swagger-ui'),
    path('api/', include('apps.api.urls')),
    # Public legal pages (linked from sign-up; the apps can link here too).
    path('terms/', TemplateView.as_view(template_name='legal/terms.html', extra_context={'updated': '7 December 2026'}),
         name='terms'),
    path('privacy/', TemplateView.as_view(template_name='legal/privacy.html',
                                          extra_context={'updated': '7 December 2026'}), name='privacy'),
    # Account deletion (the link listed on Google Play).
    path('account/delete/', user_views.delete_request, name='account_delete'),
    path('account/delete/<uidb64>/<token>/', user_views.delete_confirm, name='account_delete_confirm'),
    path('', include('apps.dashboard.urls')),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
elif settings.SERVE_MEDIA:
    # Uploads on Render's persistent disk. Fine for modest traffic; switch to
    # object storage (AWS_STORAGE_BUCKET_NAME) for heavy video use.
    urlpatterns += [re_path(r'^media/(?P<path>.*)$', serve, {'document_root': settings.MEDIA_ROOT})]
