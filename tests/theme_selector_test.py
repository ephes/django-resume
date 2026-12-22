"""The selector page after a failed install or selection of a theme."""

import pytest
from django.urls import reverse

from django_resume import views
from django_resume.formats.json_resume.themes import (
    JsonResumeThemeError,
    ThemeSearchResult,
)

FOUND = ThemeSearchResult(
    name="jsonresume-theme-synthetic",
    version="1.2.3",
    description="Synthetic search result",
    keywords=("jsonresume-theme",),
)


def fail(*args, **kwargs):
    raise JsonResumeThemeError("synthetic <failure>")


@pytest.fixture
def owned(client, resume, settings):
    settings.DJANGO_RESUME_JSON_RESUME_ALLOW_DYNAMIC_THEME_INSTALL = True
    settings.DJANGO_RESUME_JSON_RESUME_ALLOW_CATALOG_THEME_INSTALL = True
    resume.owner.save()
    resume.save()
    client.force_login(resume.owner)
    return resume


@pytest.mark.django_db
@pytest.mark.parametrize("search_works", [True, False])
def test_failed_dynamic_install_keeps_the_search(
    client, owned, monkeypatch, search_works
):
    monkeypatch.setattr(views, "install_theme", fail)
    monkeypatch.setattr(
        views, "search_themes", (lambda query: [FOUND]) if search_works else fail
    )
    response = client.post(
        reverse("django_resume:json-resume-theme-install", args=[owned.slug]),
        {"package": FOUND.name, "q": "synthetic"},
    )
    assert response.status_code == 400
    assert "no-store" in response["Cache-Control"]
    assert response.context["query"] == "synthetic"
    assert list(response.context["results"]) == ([FOUND] if search_works else [])
    content = response.content.decode()
    assert "synthetic &lt;failure&gt;" in content
    assert ("Synthetic search result" in content) is search_works
    owned.refresh_from_db()
    assert not owned.integration_data


@pytest.mark.django_db
def test_failed_catalog_install_shows_the_catalog_without_a_search(
    client, owned, monkeypatch
):
    monkeypatch.setattr(views, "install_catalog_theme", fail)
    monkeypatch.setattr(views, "search_themes", lambda query: pytest.fail("searched"))
    response = client.post(
        reverse("django_resume:json-resume-theme-use", args=[owned.slug, "even"])
    )
    assert response.status_code == 400
    assert "no-store" in response["Cache-Control"]
    assert response.context["query"] == ""
    assert list(response.context["results"]) == []
    assert response.context["allow_dynamic_install"] is True
    assert response.context["allow_catalog_install"] is True
    assert [entry.key for entry in response.context["catalog"]][0] == "even"
    assert "synthetic &lt;failure&gt;" in response.content.decode()
    owned.refresh_from_db()
    assert not owned.integration_data
