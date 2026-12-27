from django.conf import settings
from django.contrib import admin
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, resolve_url
from django.urls import include, path
from django.views.decorators.cache import never_cache

from accounts import invitation_views
from accounts import views as account_views
from core import (
    announcement_views,
    lab_access,
    lab_profile_views,
    lookups,
    menu_views,
    notice_views,
    performance_views,
    preferences,
    views,
)


@never_cache
def admin_login(request, extra_context=None):
    """Send admin sign-in to the application's sign-in page.

    Django's own admin login accepts a password alone, so it would skip the sign-in rate limits
    and an enrolled second factor. It is never called: anonymous visitors go to the normal
    sign-in, and a signed-in account either may use the admin or is refused.
    """
    if not request.user.is_authenticated:
        target = request.GET.get("next") or resolve_url("admin:index")
        return redirect_to_login(target, resolve_url(settings.LOGIN_URL))
    if request.user.is_active and request.user.is_staff:
        return redirect("admin:index")
    raise PermissionDenied


admin.site.login = admin_login

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path(
        "dashboard/performance/", performance_views.performance_page, name="laboratory-performance"
    ),
    path("dashboard/<slug:page>/", views.dashboard_page, name="dashboard-page"),
    path("health/", views.health, name="health"),
    path("whats-new/", views.whats_new, name="whats-new"),
    path("lab/record-retention/", views.record_retention, name="record-retention"),
    path("lab/announcements/", announcement_views.announcement_list, name="announcement-list"),
    path(
        "lab/announcements/new/",
        announcement_views.announcement_edit,
        name="announcement-create",
    ),
    path(
        "lab/announcements/<int:pk>/",
        announcement_views.announcement_edit,
        name="announcement-edit",
    ),
    path(
        "lab/announcements/<int:pk>/withdraw/",
        announcement_views.announcement_withdraw,
        name="announcement-withdraw",
    ),
    path("lab/client-notices/", notice_views.client_notice_list, name="client-notice-list"),
    path(
        "lab/client-notices/settings/",
        notice_views.client_notice_settings,
        name="client-notice-settings",
    ),
    path(
        "lab/client-notices/<int:pk>/resend/",
        notice_views.client_notice_resend,
        name="client-notice-resend",
    ),
    path("lab/switch/<int:pk>/", lab_access.switch_lab, name="switch-lab"),
    path("lab/profile/", lab_profile_views.lab_profile, name="lab-profile"),
    path("lab/profile/edit/", lab_profile_views.lab_profile_edit, name="lab-profile-edit"),
    path("lab/profile/logo/", lab_profile_views.lab_logo_edit, name="lab-logo-edit"),
    path("lab/profile/logo/remove/", lab_profile_views.lab_logo_remove, name="lab-logo-remove"),
    path(
        "lab/profile/logo/<str:sha256>/",
        lab_profile_views.lab_logo_image,
        name="lab-logo-image",
    ),
    path(
        "lab/profile/certificates/new/",
        lab_profile_views.lab_certificate_edit,
        name="lab-certificate-create",
    ),
    path(
        "lab/profile/certificates/<int:pk>/",
        lab_profile_views.lab_certificate_edit,
        name="lab-certificate-edit",
    ),
    path(
        "lab/profile/certificates/<int:pk>/remove/",
        lab_profile_views.lab_certificate_remove,
        name="lab-certificate-remove",
    ),
    path("ready/", views.ready, name="ready"),
    path("lookups/<slug:name>/", lookups.lookup, name="lookup"),
    path("preferences/", preferences.preference, name="preference"),
    path("menu/defaults/", menu_views.edit_defaults, name="menu-defaults"),
    path("accounts/password/", account_views.password, name="account_password"),
    path("accounts/notices/", notice_views.account_notices, name="account_notices"),
    path("accounts/notices/edit/", notice_views.account_notices_edit, name="account_notices_edit"),
    path("portal/accept-invitation/", invitation_views.accept, name="portal_invitation_accept"),
    path("accounts/", include("allauth.urls")),
    path("admin/", admin.site.urls),
    path("", include("receipt.urls")),
    path("catalog/", include("catalog.urls")),
    path("commercial/", include("commercial.urls")),
    path("analytical/", include("analytical.urls")),
    path("laboratory/", include("laboratory.urls")),
    path("reports/", include("reporting.urls")),
    path("setup/import/", include("dataimport.urls")),
    path("portal/", include("reporting.portal_urls")),
    path("portal/", include("commercial.portal_urls")),
    path("field/", include("commercial.field_urls")),
]
