from django.urls import path
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.generic import RedirectView

from . import views
from .pages import page_registry


@method_decorator(never_cache, name="dispatch")
class CvRedirectView(RedirectView):
    permanent = True
    pattern_name = "django_resume:cv"
    query_string = True

    def get(self, request, *args, **kwargs):
        response = super().get(request, *args, **kwargs)
        response["Referrer-Policy"] = "no-referrer"
        return response


app_name = "django_resume"
urlpatterns = [
    # resumes (non-page routes)
    path("", views.resume_list, name="list"),
    path("json-resume/import/", views.import_json_resume, name="json-resume-import"),
    path(
        "snapshots/<int:pk>/docx/",
        views.download_snapshot,
        {"extension": "docx"},
        name="snapshot-docx",
    ),
    path(
        "snapshots/<int:pk>/pdf/",
        views.download_snapshot,
        {"extension": "pdf"},
        name="snapshot-pdf",
    ),
    path("snapshots/<int:pk>/delete/", views.delete_snapshot, name="snapshot-delete"),
    path("<slug:slug>/delete/", views.resume_delete, name="delete"),
    path("<slug:slug>/json-resume/", views.export_json_resume, name="json-resume"),
    path(
        "<slug:slug>/json-resume/themes/",
        views.json_resume_theme_selector,
        name="json-resume-themes",
    ),
    path(
        "<slug:slug>/json-resume/themes/install/",
        views.install_json_resume_theme,
        name="json-resume-theme-install",
    ),
    path(
        "<slug:slug>/json-resume/themes/<slug:key>/preview/",
        views.preview_json_resume_catalog_theme,
        name="json-resume-theme-preview",
    ),
    path(
        "<slug:slug>/json-resume/themes/<slug:key>/use/",
        views.use_json_resume_catalog_theme,
        name="json-resume-theme-use",
    ),
    path(
        "<slug:slug>/json-resume/rendered/",
        views.render_json_resume_theme,
        name="json-resume-rendered",
    ),
    path("cv/<slug:slug>/", CvRedirectView.as_view(), name="cv-redirect"),
    # cover, cv and 403 pages (generated; bare "<slug:slug>/" catch-all is last)
    *page_registry.get_urls(),
]
