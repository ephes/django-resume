"""What owners see in the editors: messages, links and controls that work."""

import re
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.management import CommandError, call_command
from django.urls import reverse

from django_resume.admin import ResumeAdminForm
from django_resume.forms import JsonResumeImportForm, ResumeForm
from django_resume.models import Resume
from django_resume.plugins import plugin_registry
from django_resume.plugins.projects import ProjectItemForm
from django_resume.plugins.tokens import TokenPlugin
from tests.editor_helpers import post_current_editor

THEMES = ("plain", "headwind", "editorial")
TOO_LONG = "x" * 1000
REFUSED = [
    ("identity", {"name": ""}, "This field is required."),
    ("identity", {"name": "Synthetic", "pronouns": TOO_LONG}, "at most"),
    ("identity", {"name": "Synthetic", "tagline": TOO_LONG}, "at most"),
    ("cover:flat", {"title": TOO_LONG}, "at most"),
    ("education:item", {"school_name": "S", "school_url": "no link"}, "valid URL"),
    ("education:item", {"school_name": "S", "degree": TOO_LONG}, "at most"),
    ("languages:item", {"name": "L", "level": "5", "note": TOO_LONG}, "at most"),
]


@pytest.fixture
def owner_client(client, resume):
    resume.owner.is_staff = True
    resume.owner.save()
    resume.save()
    client.force_login(resume.owner)
    return client


@pytest.mark.django_db
@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize("target, data, message", REFUSED)
def test_refused_inline_forms_say_why(
    owner_client, resume, theme, target, data, message
):
    resume.plugin_data = {"theme": {"name": theme}}
    resume.save()
    plugin_name, _, kind = target.partition(":")
    inline = plugin_registry.get_plugin(plugin_name).inline
    url = {
        "": lambda: inline.get_post_url(resume.pk),
        "flat": lambda: inline.get_edit_flat_post_url(resume.pk),
        "item": lambda: inline.get_post_item_url(resume.pk),
    }[kind]()

    content = post_current_editor(owner_client, url, data).content.decode()

    messages = re.findall(
        r'<p class="(?:error|[^"]*text-red-600[^"]*)">([^<]*)</p>', content
    )
    assert any(message in text for text in messages), messages


def test_items_sharing_an_imported_position_can_be_edited(resume):
    items = [
        {"id": "a", "title": "A", "description": "x", "position": 0},
        {"id": "b", "title": "B", "description": "x", "position": 0},
        {"id": "c", "title": "C", "description": "x", "position": 1},
    ]

    def form(position):
        data = {"id": "b", "title": "B2", "description": "x", "position": position}
        return ProjectItemForm(data=data, resume=resume, existing_items=items)

    unchanged = form(0)
    assert unchanged.is_valid(), unchanged.errors
    assert unchanged.cleaned_data["position"] == 0
    assert form(1).errors["position"] == ["Position must be unique - take 2 instead."]


@pytest.mark.parametrize("form_class", [ResumeForm, JsonResumeImportForm])
@pytest.mark.django_db
def test_slug_of_the_old_cv_address_is_refused(form_class):
    form = form_class({"name": "Synthetic", "slug": "cv"})
    assert "Choose a different slug." in form.errors["slug"][0]
    assert "slug" not in form_class({"name": "Synthetic", "slug": "cv-2"}).errors


@pytest.mark.django_db
def test_admin_refuses_the_slug_of_the_old_cv_address(user, resume):
    user.save()
    data = {"name": "Synthetic", "slug": "cv", "owner": user.pk}
    assert "Choose a different slug." in ResumeAdminForm(data).errors["slug"][0]
    resume.save()
    assert "slug" in ResumeAdminForm(data, instance=resume).errors
    # A resume that already has the slug can still be edited.
    existing = Resume.objects.create(name="Old", slug="cv", owner=user)
    assert "slug" not in ResumeAdminForm(data, instance=existing).errors


@pytest.mark.django_db
def test_import_command_refuses_the_slug_of_the_old_cv_address(user, tmp_path):
    user.save()
    path = tmp_path / "resume.json"
    path.write_text('{"basics": {"name": "Synthetic"}}')
    with pytest.raises(CommandError, match="Choose a different slug"):
        call_command("import_json_resume", str(path), owner=user.username, slug="cv")
    assert not Resume.objects.exists()


def shown_tokens(content: str) -> list[str]:
    links = re.findall(r'<a href="([^"]*/cv/\?token=[^"]*)"', content)
    return [parse_qs(urlsplit(link).query)["token"][0] for link in links]


@pytest.mark.django_db
def test_saved_admin_token_form_shows_the_link_to_share(owner_client, resume):
    admin = TokenPlugin().admin
    url = admin.get_change_item_post_url(resume.pk)
    data = {"id": "a", "token": "first", "receiver": "Synthetic"}

    created = post_current_editor(owner_client, url, data)
    assert shown_tokens(created.content.decode()) == ["first"]

    resume.refresh_from_db()
    replaced = post_current_editor(owner_client, url, {**data, "token": "second+ü"})
    assert shown_tokens(replaced.content.decode()) == ["second+ü"]
    resume.refresh_from_db()
    (item,) = resume.plugin_data["token"]["items"]
    assert item["token"] == "second+ü" and "cv_link" not in item

    # A refused form must not offer a link that does not work.
    refused = post_current_editor(
        owner_client, url, {**data, "token": "third", "receiver": " "}
    )
    assert shown_tokens(refused.content.decode()) == ["second+ü"]


@pytest.mark.django_db
def test_admin_plugin_page_links_to_the_history(owner_client, resume):
    url = plugin_registry.get_plugin("token").admin.get_change_url(resume.pk)
    content = owner_client.get(url).content.decode()
    history = reverse("admin:django_resume_resume_history", args=[resume.pk])
    assert f'<a href="{history}" class="historylink">' in content
    # Failed requests are reported there too.
    assert "django_resume/js/edit.js" in content


@pytest.mark.django_db
@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize("page", ["detail", "cv", "403"])
def test_editor_script_is_loaded_once(owner_client, resume, theme, page):
    resume.plugin_data = {"theme": {"name": theme}}
    resume.save()
    url = reverse(f"resume:{page}", kwargs={"slug": resume.slug})
    content = owner_client.get(url, {"edit": "true"}).content.decode()
    assert content.count("django_resume/js/edit.js") == 1


@pytest.mark.django_db
def test_overview_names_its_inputs_and_buttons(owner_client, resume):
    content = owner_client.get(reverse("resume:list")).content.decode()
    for name in ("name", "slug"):
        assert f'<label for="{name}">' in content
        assert f'<input type="text" id="{name}" name="{name}"' in content
    assert 'aria-label="Create resume"' in content
    assert "django_resume/js/edit.js" in content


def inline(plugin_name):
    return plugin_registry.get_plugin(plugin_name).inline


def admin(plugin_name):
    return plugin_registry.get_plugin(plugin_name).admin


HTMX_FORMS = {
    "inline-open": ("get", lambda pk: inline("about").get_edit_url(pk)),
    "inline-save": ("post", lambda pk: inline("about").get_post_url(pk)),
    "inline-list": ("post", lambda pk: inline("cover").get_post_item_url(pk)),
    "admin-simple": ("post", lambda pk: admin("about").get_change_post_url(pk)),
    "admin-add": ("get", lambda pk: admin("cover").get_item_add_form_url(pk)),
    "admin-item": ("post", lambda pk: admin("cover").get_change_item_post_url(pk)),
    "admin-flat": ("post", lambda pk: admin("cover").get_change_flat_post_url(pk)),
    "create": ("post", lambda pk: reverse("resume:list")),
    "import": ("post", lambda pk: reverse("resume:json-resume-import")),
}


@pytest.mark.django_db
@pytest.mark.parametrize("name", HTMX_FORMS)
def test_expired_login_does_not_replace_the_form_with_the_login_page(
    client, resume, name
):
    # htmx follows a redirect and would put the login page where the form is.
    resume.owner.save()
    resume.save()
    method, url = HTMX_FORMS[name]

    response = client.generic(method.upper(), url(resume.pk), HTTP_HX_REQUEST="true")

    assert response.status_code == 403


@pytest.mark.django_db
@pytest.mark.parametrize("headers", [{}, {"HX-Request": "true", "HX-Boosted": "true"}])
def test_opening_a_page_without_login_still_leads_to_the_login_page(client, headers):
    response = client.get(reverse("resume:list"), headers=headers)

    assert response.status_code == 302
    assert "login" in response.url
