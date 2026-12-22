"""Visitors of the ``headwind`` theme never see text nobody has written."""

import json

import pytest
from django.urls import reverse

from django_resume.plugins import plugin_registry
from tests.editor_helpers import post_current_editor

INITIAL_TEXTS = [
    "Your name",
    "your/pronouns",
    "Some tagline text.",
    "City, Country, Timezone",
    "foobar",
    "555",
    "Some Skill",
    "Another Skill",
    "No skills added yet.",
]


LIST_SECTIONS = ["employed_timeline", "freelance_timeline", "education", "projects"]


@pytest.fixture
def headwind_resume(resume):
    resume.owner.save()
    resume.plugin_data = {
        "theme": {"name": "headwind"},
        "token": {"flat": {"token_required": False}},
    }
    resume.save()
    return resume


def cv(client, resume, **query):
    response = client.get(reverse("resume:cv", kwargs={"slug": resume.slug}), query)
    assert response.status_code == 200
    return response.content.decode()


@pytest.mark.django_db
def test_visitors_do_not_see_initial_data_of_empty_sections(client, headwind_resume):
    content = cv(client, headwind_resume)
    assert [text for text in INITIAL_TEXTS if text in content] == []
    assert "<section" not in content
    detail = client.get(
        reverse("resume:detail", kwargs={"slug": headwind_resume.slug})
    ).content.decode()
    assert "Your name" not in detail

    # The owner still gets every section to fill in.
    client.force_login(headwind_resume.owner)
    editing = cv(client, headwind_resume, edit="true")
    for section in ("identity", "about", "skills"):
        assert f'<section id="{section}"' in editing
    for name in LIST_SECTIONS:
        inline = plugin_registry.get_plugin(name).inline
        assert inline.get_edit_item_url(headwind_resume.pk) in editing
    assert "Your name" in editing


@pytest.mark.django_db
def test_visitors_see_saved_sections(client, headwind_resume):
    headwind_resume.plugin_data |= {
        "identity": {"name": "Synthetic Person"},
        "about": {"title": "Synthetic about", "text": "Synthetic text"},
        "skills": {"badges": ["Synthetic skill"]},
    }
    headwind_resume.save()
    content = cv(client, headwind_resume)
    assert "<title>Synthetic Person - CV</title>" in content
    assert '<meta name="author" content="Synthetic Person">' in content
    for text in ("Synthetic about", "Synthetic text", "Synthetic skill"):
        assert text in content


@pytest.mark.django_db
def test_visitors_do_not_see_a_section_without_skills(client, headwind_resume):
    headwind_resume.plugin_data["skills"] = {"badges": []}
    headwind_resume.save()
    assert '<section id="skills"' not in cv(client, headwind_resume)

    client.force_login(headwind_resume.owner)
    assert "No skills added yet." in cv(client, headwind_resume, edit="true")


@pytest.mark.django_db
@pytest.mark.parametrize("name", ["employed_timeline", "freelance_timeline"])
@pytest.mark.parametrize("badges", [["Some Badge"], []])
def test_timeline_form_has_a_badge_editor(client, headwind_resume, name, badges):
    client.force_login(headwind_resume.owner)
    inline = plugin_registry.get_plugin(name).inline
    form = client.get(inline.get_edit_item_url(headwind_resume.pk)).content.decode()
    assert form.count("<badge-editor") == 1

    item = {
        "id": "synthetic",
        "company_name": "Synthetic company",
        "company_url": "",
        "role": "Synthetic role",
        "description": "Synthetic description",
        "start": "2020",
        "end": "2024",
        "position": 0,
        "badges": badges,
    }
    headwind_resume.plugin_data[name] = {"items": [item]}
    headwind_resume.save()
    form = client.get(
        inline.get_edit_item_url(headwind_resume.pk, "synthetic")
    ).content.decode()
    assert f'input-field-id="{name}-item-badges-synthetic"' in form


@pytest.mark.django_db
@pytest.mark.parametrize(
    "name", ["employed_timeline", "freelance_timeline", "projects"]
)
def test_visitors_do_not_see_untouched_initial_badges(client, headwind_resume, name):
    client.force_login(headwind_resume.owner)
    plugin = plugin_registry.get_plugin(name)
    initial = plugin.get_form_classes()["item"].get_initial()
    post_current_editor(
        client,
        plugin.inline.get_post_item_url(headwind_resume.pk),
        {
            **initial,
            "id": "synthetic",
            "position": 0,
            "badges": json.dumps([*initial["badges"], "Synthetic badge"]),
        },
    )
    headwind_resume.refresh_from_db()
    (item,) = headwind_resume.plugin_data[name]["items"]
    assert item["badges"] == [*initial["badges"], "Synthetic badge"]
    # The owner sees them while editing and can remove them.
    editing = cv(client, headwind_resume, edit="true")
    assert "Some Badge" in editing and "Synthetic badge" in editing

    client.logout()
    content = cv(client, headwind_resume)
    assert "Synthetic badge" in content
    for badge in initial["badges"]:
        assert badge not in content


@pytest.mark.django_db
def test_editor_opens_without_the_skills_plugin(client, headwind_resume, monkeypatch):
    plugins = [p for p in plugin_registry.get_all_plugins() if p.name != "skills"]
    monkeypatch.setattr(plugin_registry, "get_all_plugins", lambda: plugins)
    client.force_login(headwind_resume.owner)
    assert '<section id="skills"' not in cv(client, headwind_resume, edit="true")
