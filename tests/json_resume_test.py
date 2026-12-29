import os
import shutil
import subprocess
import threading
import json
import json as _json
import http.client
import sys
import time
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, transaction
from django.urls import reverse

import django_resume.formats.json_resume as json_resume_pkg
import django_resume.formats.json_resume.url_fetch as json_resume_url_fetch
from django_resume.formats.json_resume.dates import is_valid_resume_date
from django_resume.formats.json_resume.export import export_resume
from django_resume.formats.json_resume.export import portable_document
from django_resume.formats.json_resume.importer import (
    JsonResumeImportError,
    MAX_INPUT_BYTES,
    import_resume_document,
    load_document_bytes,
    load_document_url,
    load_document,
)
from django_resume.formats.json_resume import (
    theme_cache,
    theme_process,
    themes as json_resume_themes,
)
from django_resume.formats.json_resume.themes import (
    JsonResumeThemeError,
    RenderedTheme,
    ThemeCatalogEntry,
    ThemeSearchResult,
    catalog_theme,
    dynamic_theme_install_allowed,
    install_catalog_theme,
    install_theme,
    render_theme,
    search_themes,
    selected_catalog_theme_key,
    selected_theme_name,
    set_selected_catalog_theme,
)
from django_resume.formats.json_resume.validation import validate_document
from django_resume.interchange.coordinator import (
    ResolvedAdapter,
    PathConflictError,
    build_document,
)
from django_resume.models import Resume
from django_resume.plugins import SimplePlugin, ListPlugin
from django_resume.plugins.about import AboutPlugin
from django_resume.plugins.awards import AwardsPlugin
from django_resume.plugins.education import EducationPlugin
from django_resume.plugins.identity import IdentityPlugin
from django_resume.plugins.languages import LanguagesPlugin
from django_resume.plugins.projects import ProjectsPlugin
from django_resume.plugins.skills import SkillsPlugin
from django_resume.plugins.timelines import (
    FreelanceTimelinePlugin,
    EmployedTimelinePlugin,
    TimelineJsonResumeAdapter,
)
from tests.process_helpers import (
    HANG_GUARD,
    assert_lock_holder_was_killed,
    hold_lock_code,
)


def load_official_schema_sample() -> dict:
    path = Path(__file__).parent / "fixtures" / "jsonresume_schema_sample.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_vendored_schema_is_present_and_loadable():
    schema_path = Path(json_resume_pkg.__file__).parent / "schema" / "schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    assert "basics" in schema["properties"]
    assert "work" in schema["properties"]
    assert "iso8601" in schema["definitions"]


def test_base_plugins_expose_empty_export_defaults(resume):
    assert SimplePlugin().get_structured_data(resume) == {}
    assert SimplePlugin().get_export_adapters() == {}
    assert SimplePlugin().get_import_adapters() == {}
    assert ListPlugin().get_structured_data(resume) == {}
    assert ListPlugin().get_export_adapters() == {}
    assert ListPlugin().get_import_adapters() == {}


def test_is_valid_resume_date_accepts_iso_forms():
    assert is_valid_resume_date("2020")
    assert is_valid_resume_date("2020-06")
    assert is_valid_resume_date("2020-06-29")


def test_is_valid_resume_date_rejects_placeholders_and_empty():
    assert not is_valid_resume_date("start")
    assert not is_valid_resume_date("")
    assert not is_valid_resume_date("2020/06")


def test_validate_document_accepts_minimal_valid_document():
    assert validate_document({"basics": {"name": "Jane"}}) == []


def test_validate_document_reports_bad_date_pattern():
    errors = validate_document({"work": [{"name": "ACME", "startDate": "nope"}]})
    assert errors
    assert any("startDate" in message or "0" in message for message in errors)


def test_identity_facts_and_adapter_map_to_basics(resume):
    plugin = IdentityPlugin()
    plugin.data.set_data(
        resume,
        {
            "name": "Jane Doe",
            "tagline": "Engineer",
            "email": "jane@example.com",
            "phone": "+1 555",
            "github": "https://github.com/jane",
            "linkedin": "https://linkedin.com/in/jane",
            "mastodon": "",
            "pronouns": "she/her",
            "location_name": "Berlin",
            "location_url": "https://maps.example/berlin",
            "avatar_alt": "Jane's headshot",
        },
    )
    facts = plugin.get_structured_data(resume)
    assert facts["name"] == "Jane Doe"
    adapter = plugin.get_export_adapters()["json_resume"]
    result = adapter.export(facts)
    contributions = dict(result.contributions)
    assert contributions["/basics/name"] == "Jane Doe"
    assert contributions["/basics/label"] == "Engineer"
    assert contributions["/basics/email"] == "jane@example.com"
    assert contributions["/basics/profiles"] == [
        {"network": "GitHub", "url": "https://github.com/jane"},
        {"network": "LinkedIn", "url": "https://linkedin.com/in/jane"},
    ]
    assert contributions["/basics/location"] == {"address": "Berlin"}
    assert any("pronouns" in note for note in result.notes)
    assert not any("location_name" in note for note in result.notes)
    assert any("location_url" in note for note in result.notes)
    assert any("avatar_alt" in note for note in result.notes)
    contributions = dict(adapter.export({"name": "Jane Doe"}).contributions)
    assert "/basics/location" not in contributions


def test_about_facts_and_adapter_map_to_summary(resume):
    plugin = AboutPlugin()
    plugin.data.set_data(resume, {"title": "About me", "text": "I build things."})
    facts = plugin.get_structured_data(resume)
    assert facts["summary"] == "I build things."
    adapter = plugin.get_export_adapters()["json_resume"]
    result = adapter.export(facts)
    assert result.contributions == [("/basics/summary", "I build things.")]
    assert any("about.title" in note for note in result.notes)


def test_skills_facts_and_adapter_map_to_skill_objects(resume):
    plugin = SkillsPlugin()
    plugin.data.set_data(resume, {"badges": ["Python", "Django", ""]})
    facts = plugin.get_structured_data(resume)
    assert facts["skills"] == ["Python", "Django", ""]
    adapter = plugin.get_export_adapters()["json_resume"]
    result = adapter.export(facts)
    assert result.contributions == [
        ("/skills", [{"name": "Python"}, {"name": "Django"}])
    ]


def test_education_adapter_maps_entries_in_position_order(resume):
    plugin = EducationPlugin()
    plugin.data.set_data(
        resume,
        {
            "flat": {"title": "Education"},
            "items": [
                {
                    "id": "second",
                    "school_name": "Graduate School",
                    "degree": "MSc",
                    "end": "2016",
                    "position": 1,
                },
                {
                    "id": "first",
                    "school_name": "State University",
                    "school_url": "https://uni.example",
                    "degree": "BSc",
                    "start": "2010",
                    "end": "2014",
                    "position": 0,
                },
            ],
        },
    )
    facts = plugin.get_structured_data(resume)
    adapter = plugin.get_export_adapters()["json_resume"]
    result = adapter.export(facts)
    assert result.contributions == [
        (
            "/education",
            [
                {
                    "institution": "State University",
                    "url": "https://uni.example",
                    "studyType": "BSc",
                    "startDate": "2010",
                    "endDate": "2014",
                },
                {
                    "institution": "Graduate School",
                    "studyType": "MSc",
                    "endDate": "2016",
                },
            ],
        )
    ]
    assert result.notes == []


def test_education_adapter_omits_and_reports_invalid_date(resume):
    plugin = EducationPlugin()
    plugin.data.set_data(
        resume,
        {"items": [{"id": "1", "school_name": "Uni", "start": "start", "end": ""}]},
    )
    facts = plugin.get_structured_data(resume)
    result = plugin.get_export_adapters()["json_resume"].export(facts)
    entry = dict(result.contributions)["/education"][0]
    assert entry == {"institution": "Uni"}
    assert any("start" in note for note in result.notes)


def test_education_adapter_exports_legacy_single_entry_data(resume):
    # Given education data stored before education became a list plugin
    plugin = EducationPlugin()
    resume.plugin_data = {
        "education": {
            "school_name": "Uni",
            "degree": "Diploma, with distinction",
            "start": "2010",
            "end": "2014",
        }
    }

    # When it is exported
    facts = plugin.get_structured_data(resume)
    result = plugin.get_export_adapters()["json_resume"].export(facts)

    # Then the single legacy entry is exported as one education entry
    assert dict(result.contributions)["/education"] == [
        {
            "institution": "Uni",
            "studyType": "Diploma, with distinction",
            "startDate": "2010",
            "endDate": "2014",
        }
    ]


def test_education_adapter_imports_all_entries():
    adapter = EducationPlugin().get_import_adapters()["json_resume"]
    result = adapter.import_data(
        {
            "education": [
                {
                    "institution": "Uni",
                    "studyType": "Bachelor",
                    "area": "Computer Science",
                    "startDate": "2010",
                },
                {"institution": "Second Uni", "studyType": "Master"},
            ]
        }
    )
    items = result.plugin_data["items"]
    assert [item["school_name"] for item in items] == ["Uni", "Second Uni"]
    assert items[0]["degree"] == "Bachelor"
    assert items[0]["area"] == "Computer Science"
    assert items[1]["degree"] == "Master"
    assert [item["position"] for item in items] == [0, 1]
    assert result.notes == []


def test_timeline_adapter_maps_items_to_work_and_omits_bad_dates(resume):
    plugin = FreelanceTimelinePlugin()
    plugin.data.set_data(
        resume,
        {
            "items": [
                {
                    "id": "1",
                    "company_name": "ACME",
                    "company_url": "https://acme.example",
                    "role": "Engineer",
                    "description": "Built things",
                    "start": "2019",
                    "end": "nope",
                    "badges": ["remote", "full-time"],
                    "position": 1,
                },
            ]
        },
    )
    facts = plugin.get_structured_data(resume)
    result = plugin.get_export_adapters()["json_resume"].export(facts)
    work = dict(result.contributions)["/work"]
    assert work == [
        {
            "name": "ACME",
            "url": "https://acme.example",
            "position": "Engineer",
            "summary": "Built things",
            "highlights": ["remote", "full-time"],
            "startDate": "2019",
        }
    ]
    assert any("end date" in note for note in result.notes)


def test_both_timeline_plugins_declare_multivalued_work():
    for plugin_cls in (FreelanceTimelinePlugin, EmployedTimelinePlugin):
        adapter = plugin_cls().get_export_adapters()["json_resume"]
        assert adapter.owned_paths == ("/work",)
        assert adapter.multivalued_paths == ("/work",)


def test_timeline_import_maps_work_highlights_to_description_bullets():
    adapter = TimelineJsonResumeAdapter()
    result = adapter.import_data(
        {
            "work": [
                {
                    "name": "Integrus AI",
                    "position": "Appointment Setter (Part-time)",
                    "startDate": "2025-01",
                    "endDate": "2026-02",
                    "highlights": [
                        "Managed scheduling and client communication",
                        "Demonstrated strong organization skills",
                    ],
                }
            ]
        }
    )

    [item] = result.plugin_data["items"]
    assert item["company_name"] == "Integrus AI"
    assert item["role"] == "Appointment Setter (Part-time)"
    assert item["badges"] == []
    assert item["description"] == (
        "- Managed scheduling and client communication\n"
        "- Demonstrated strong organization skills"
    )


def _work_document() -> dict:
    return {
        "basics": {"name": "Synthetic Person"},
        "work": [{"name": name} for name in ("Newest", "Middle", "Oldest")],
        "volunteer": [{"organization": "Synthetic Aid"}],
    }


def _shown_companies(resume) -> list[str]:
    plugin = EmployedTimelinePlugin()
    context = plugin.get_context(
        None, plugin.get_data(resume), resume.pk, context={}, edit=False
    )
    return [entry["company_name"] for entry in context["ordered_entries"]]


@pytest.mark.django_db
def test_work_order_matches_the_page_on_import_and_export(user):
    user.save()
    names = ["Newest", "Middle", "Oldest"]
    resume = import_resume_document(_work_document(), owner=user, slug="first").resume
    assert _shown_companies(resume) == names

    # An edit forces a new portable document instead of the stored source.
    resume.plugin_data["about"] = {"title": "About", "text": "Edited"}
    exported = export_resume(resume).document
    assert [entry["name"] for entry in exported["work"]] == names

    again = import_resume_document(
        exported, owner=user, slug="again", restore_django_resume_data=False
    ).resume
    assert _shown_companies(again) == names


@pytest.mark.django_db
@pytest.mark.parametrize("changed", [False, True])
def test_unchanged_import_stored_with_ascending_work_order_replays(user, changed):
    # Given a resume imported while work was stored and exported oldest first
    user.save()
    document = _work_document()
    resume = import_resume_document(document, owner=user, slug="legacy").resume
    state = resume.integration_data["json_resume"]
    for plugin_data in (resume.plugin_data, state["source_plugin_data"]):
        for position, item in enumerate(plugin_data["employed_timeline"]["items"]):
            item["position"] = position
    assert _shown_companies(resume) == ["Oldest", "Middle", "Newest"]
    if changed:
        resume.plugin_data["employed_timeline"]["items"][0]["position"] = 3

    # Then an unchanged resume still exports its source with every section
    exported = export_resume(resume).document
    if changed:
        assert "volunteer" not in exported
        assert [item["name"] for item in exported["work"]] == [
            "Newest",
            "Oldest",
            "Middle",
        ]
    else:
        assert exported == document


@pytest.mark.django_db
@pytest.mark.parametrize("restore", [True, False])
def test_import_reports_sections_that_are_not_imported(user, restore):
    user.save()
    document = {
        "basics": {"name": "Synthetic Person"},
        "work": [{"name": "Example"}],
        "skills": [{"name": "Testing", "keywords": ["pytest"]}],
        "volunteer": [{"organization": "Synthetic Aid"}],
        "certificates": [{"name": "Synthetic certificate"}],
        "publications": [{"name": "Synthetic paper"}],
        "interests": [],
        "references": [{"name": "Synthetic reference"}],
    }
    if restore:
        document["meta"] = {
            "django_resume": {
                "version": 1,
                "plugin_data": {
                    "identity": {"name": "Synthetic Person"},
                    "freelance_timeline": {"items": []},
                },
            }
        }

    result = import_resume_document(document, owner=user, slug="sections")

    [note] = [note for note in result.report.notes if "section(s)" in note]
    lost = ["certificates", "publications", "references"]
    if restore:
        lost.append("skills")  # The envelope has no skills plugin data.
    assert note == (
        f"section(s) {', '.join([*lost, 'volunteer'])} not imported into any plugin"
    )


def test_projects_adapter_maps_items(resume):
    plugin = ProjectsPlugin()
    plugin.data.set_data(
        resume,
        {
            "items": [
                {
                    "id": "1",
                    "title": "Cool Tool",
                    "url": "https://tool.example",
                    "description": "Does things",
                    "badges": ["python", ""],
                    "position": 0,
                },
            ]
        },
    )
    facts = plugin.get_structured_data(resume)
    result = plugin.get_export_adapters()["json_resume"].export(facts)
    assert result.contributions == [
        (
            "/projects",
            [
                {
                    "name": "Cool Tool",
                    "url": "https://tool.example",
                    "description": "Does things",
                    "keywords": ["python"],
                }
            ],
        )
    ]


@pytest.mark.django_db
def test_export_resume_assembles_validates_and_reports(user):
    user.save()
    resume = Resume.objects.create(name="Jane", slug="jane", owner=user)
    IdentityPlugin().data.set_data(
        resume,
        {
            "name": "Jane Doe",
            "email": "jane@example.com",
        },
    )
    AboutPlugin().data.set_data(resume, {"title": "About", "text": "Hello"})
    resume.save()

    result = export_resume(resume)

    assert result.document["basics"]["name"] == "Jane Doe"
    assert result.document["basics"]["summary"] == "Hello"
    assert result.document["meta"]["django_resume"]["plugin_data"]["about"] == {
        "title": "About",
        "text": "Hello",
    }
    assert result.report.valid
    assert result.report.validation_errors == []
    assert "identity" in result.report.mapped_plugins
    assert "cover" in result.report.omitted_plugins


@pytest.mark.django_db
def test_command_writes_valid_json_to_stdout(user):
    user.save()
    resume = Resume.objects.create(name="Jane", slug="jane-cli", owner=user)
    IdentityPlugin().data.set_data(resume, {"name": "Jane Doe"})
    resume.save()

    stdout, stderr = StringIO(), StringIO()
    call_command("export_json_resume", "jane-cli", stdout=stdout, stderr=stderr)

    document = _json.loads(stdout.getvalue())
    assert document["basics"]["name"] == "Jane Doe"
    assert "Mapped plugins" in stderr.getvalue()


@pytest.mark.django_db
def test_command_errors_on_unknown_slug():
    with pytest.raises(CommandError):
        call_command("export_json_resume", "does-not-exist")


@pytest.mark.django_db
def test_full_resume_exports_and_validates(user):
    user.save()
    resume = Resume.objects.create(name="Jane", slug="jane-full", owner=user)
    IdentityPlugin().data.set_data(
        resume,
        {
            "name": "Jane Doe",
            "email": "jane@example.com",
            "tagline": "Engineer",
            "github": "https://github.com/jane",
        },
    )
    AboutPlugin().data.set_data(resume, {"title": "About", "text": "Hello there."})
    SkillsPlugin().data.set_data(resume, {"badges": ["Python", "Django"]})
    EducationPlugin().data.set_data(
        resume,
        {
            "items": [
                {
                    "id": "uni",
                    "school_name": "Uni",
                    "school_url": "https://uni.example",
                    "start": "2010",
                    "end": "2014",
                    "position": 0,
                }
            ]
        },
    )
    FreelanceTimelinePlugin().data.set_data(
        resume,
        {
            "items": [
                {
                    "id": "f1",
                    "company_name": "Acme",
                    "company_url": "https://acme.example",
                    "role": "Dev",
                    "description": "work",
                    "start": "2015",
                    "end": "2018",
                    "badges": ["remote"],
                    "position": 1,
                },
            ]
        },
    )
    EmployedTimelinePlugin().data.set_data(
        resume,
        {
            "items": [
                {
                    "id": "e1",
                    "company_name": "BigCo",
                    "company_url": "https://bigco.example",
                    "role": "Lead",
                    "description": "work",
                    "start": "2018",
                    "end": "2022",
                    "badges": [],
                    "position": 1,
                },
            ]
        },
    )
    ProjectsPlugin().data.set_data(
        resume,
        {
            "items": [
                {
                    "id": "p1",
                    "title": "Tool",
                    "url": "https://tool.example",
                    "description": "does things",
                    "badges": ["python"],
                    "position": 0,
                },
            ]
        },
    )
    AwardsPlugin().data.set_data(
        resume,
        {"items": [{"id": "a1", "title": "Bronze", "year": "2024", "position": 0}]},
    )
    LanguagesPlugin().data.set_data(
        resume,
        {
            "items": [
                {
                    "id": "l1",
                    "name": "English",
                    "level": 100,
                    "note": "Native",
                    "position": 0,
                }
            ]
        },
    )
    resume.save()

    result = export_resume(resume)

    assert result.report.valid, result.report.validation_errors
    assert result.document["awards"] == [{"title": "Bronze", "date": "2024"}]
    assert result.document["languages"] == [
        {"language": "English", "fluency": "Native"}
    ]
    # Both timeline plugins contributed to a single concatenated work array.
    assert {entry["name"] for entry in result.document["work"]} == {"Acme", "BigCo"}
    assert result.document["education"][0]["institution"] == "Uni"
    assert result.document["skills"] == [{"name": "Python"}, {"name": "Django"}]
    assert result.document["meta"]["django_resume"]["plugin_data"] == resume.plugin_data


def test_skills_facts_parse_json_string_badges(resume):
    plugin = SkillsPlugin()
    plugin.data.set_data(resume, {"badges": '["Python", "Django"]'})
    facts = plugin.get_structured_data(resume)
    assert facts["skills"] == ["Python", "Django"]


def test_conflicting_scalar_adapters_raise(resume):
    class _A:
        owned_paths = ("/basics/name",)
        multivalued_paths = ()

        def export(self, facts):
            from django_resume.interchange.protocols import AdapterExport

            return AdapterExport(contributions=[("/basics/name", "x")])

    with pytest.raises(PathConflictError):
        build_document(
            [
                ResolvedAdapter("a", _A(), {}),
                ResolvedAdapter("b", _A(), {}),
            ]
        )


@pytest.mark.django_db
def test_import_resume_document_creates_resume_from_portable_json(user):
    user.save()
    document = {
        "basics": {
            "name": "Jane Doe",
            "label": "Engineer",
            "email": "jane@example.com",
            "phone": "+1",
            "url": "https://jane.example",
            "summary": "Hello",
            "profiles": [
                {"network": "GitHub", "url": "https://github.com/jane"},
                {"network": "Bluesky", "url": "https://bsky.app/profile/jane"},
            ],
        },
        "skills": [
            {"name": "Python", "level": "Senior", "keywords": ["Django", "pytest"]}
        ],
        "education": [
            {
                "institution": "Uni",
                "url": "https://uni.example",
                "startDate": "2010",
                "endDate": "2014",
            },
            {
                "institution": "Second Uni",
            },
        ],
        "work": [
            {
                "name": "Acme",
                "url": "https://acme.example",
                "position": "Dev",
                "summary": "Built things",
                "startDate": "2020",
                "highlights": ["Django"],
            }
        ],
        "projects": [
            {
                "name": "Tool",
                "url": "https://tool.example",
                "description": "Does things",
                "keywords": ["python"],
            }
        ],
    }

    result = import_resume_document(document, owner=user, slug="jane-imported")

    assert result.resume is not None
    imported = Resume.objects.get(slug="jane-imported")
    assert imported.name == "Jane Doe"
    assert imported.plugin_data["identity"]["github"] == "https://github.com/jane"
    assert imported.plugin_data["about"]["text"] == "Hello"
    assert imported.plugin_data["skills"]["badges"] == ["Django", "pytest"]
    education_items = imported.plugin_data["education"]["items"]
    assert [item["school_name"] for item in education_items] == ["Uni", "Second Uni"]
    assert education_items[0]["start"] == "2010"
    [work_item] = imported.plugin_data["employed_timeline"]["items"]
    assert work_item["company_name"] == "Acme"
    assert work_item["badges"] == []
    assert work_item["description"] == "Built things\n\n- Django"
    assert imported.plugin_data["projects"]["items"][0]["title"] == "Tool"
    assert "identity" in result.report.mapped_plugins
    notes = "\n".join(result.report.notes)
    assert imported.plugin_data["identity"]["website"] == "https://jane.example"
    assert "basics.url" not in notes
    assert "basics.profiles entry 'Bluesky' is not imported" in notes
    assert "about.title defaulted to 'About'" in notes
    assert "skills entry 'Python' level is not imported" in notes
    assert "skills entry 'Python' category name is not imported" in notes
    assert "freelance and employed" in notes
    assert "projects.flat.title defaulted to 'Projects'" in notes


@pytest.mark.django_db
def test_import_resume_document_maps_json_resume_skill_keywords_as_badges(user):
    user.save()
    document = {
        "basics": {"name": "Aly"},
        "skills": [
            {
                "name": "Programming Languages",
                "keywords": ["C", "C++", "Java", "Python", "Go"],
            },
            {
                "name": "Web & Backend",
                "keywords": ["Node.js", "Express", "React", "REST APIs"],
            },
            {"name": "Databases", "keywords": ["MySQL"]},
        ],
        "projects": [
            {
                "name": "Chess Game",
                "description": "Fully functional chess game",
                "keywords": ["Java", "Swing", "OOP"],
            }
        ],
    }

    result = import_resume_document(document, owner=user, slug="aly-skills")

    assert result.resume is not None
    imported = Resume.objects.get(slug="aly-skills")
    assert imported.plugin_data["skills"]["badges"] == [
        "C",
        "C++",
        "Java",
        "Python",
        "Go",
        "Node.js",
        "Express",
        "React",
        "REST APIs",
        "MySQL",
    ]
    assert imported.plugin_data["projects"]["items"][0]["badges"] == [
        "Java",
        "Swing",
        "OOP",
    ]
    notes = "\n".join(result.report.notes)
    assert "skills entry 'Programming Languages' category name is not imported" in notes


@pytest.mark.django_db
def test_portable_skill_round_trip_skips_blank_keywords_before_fallback(user):
    user.save()
    skills = [
        {"name": "Woodturning", "keywords": [" \t\u2003", ""]},
        {"name": "Fabrication", "keywords": ["Router", " \t", "Lathe"]},
    ]
    result = import_resume_document({"skills": skills}, owner=user, slug="workshop")

    assert result.resume is not None, result.report.validation_errors
    expected_badges = ["Woodturning", "Router", "Lathe"]
    assert result.resume.plugin_data["skills"]["badges"] == expected_badges
    assert (
        "skills entry 'Woodturning' blank keywords are not imported"
        in result.report.notes
    )
    assert (
        "skills entry 'Fabrication' blank keywords are not imported"
        in result.report.notes
    )
    assert (
        "skills entry 'Fabrication' category name is not imported"
        in result.report.notes
    )
    assert (
        "skills entry 'Woodturning' category name is not imported"
        not in result.report.notes
    )

    exported = export_resume(result.resume)
    assert exported.report.valid, exported.report.validation_errors
    portable = portable_document(exported.document)
    assert portable["skills"] == skills
    imported = import_resume_document(portable, owner=user, slug="workshop-roundtrip")
    assert imported.resume is not None, imported.report.validation_errors
    assert imported.resume.plugin_data["skills"]["badges"] == expected_badges


@pytest.mark.django_db
def test_import_resume_document_rejects_invalid_optional_dates(user):
    user.save()
    document = {"work": [{"name": "Acme", "startDate": "Present"}]}

    result = import_resume_document(document, owner=user, slug="bad-date")

    assert result.resume is None
    assert not result.report.valid
    assert result.report.validation_errors
    assert not Resume.objects.filter(slug="bad-date").exists()


@pytest.mark.django_db
def test_import_resume_document_rejects_existing_slug(user):
    user.save()
    Resume.objects.create(name="Existing", slug="existing-slug", owner=user)

    with pytest.raises(
        JsonResumeImportError,
        match="A resume with slug 'existing-slug' already exists",
    ):
        import_resume_document(
            {"basics": {"name": "Jane"}},
            owner=user,
            slug="existing-slug",
        )


@pytest.mark.django_db
def test_import_resume_document_wraps_slug_integrity_race(
    user, django_user_model, monkeypatch
):
    from django.db.models.query import QuerySet

    user.save()
    winner = django_user_model.objects.create_user(username="winner")
    Resume.objects.create(name="Winner", slug="race-slug", owner=winner)
    original_exists = QuerySet.exists
    checks = []

    def stale_first_check(self):
        # The competing insert lands after the importer's pre-check.
        checks.append(True)
        return False if len(checks) == 1 else original_exists(self)

    monkeypatch.setattr(QuerySet, "exists", stale_first_check)

    with pytest.raises(
        JsonResumeImportError,
        match="A resume with slug 'race-slug' already exists",
    ):
        import_resume_document(
            {"basics": {"name": "Jane"}},
            owner=user,
            slug="race-slug",
        )
    monkeypatch.undo()
    assert Resume.objects.get(slug="race-slug").owner_id == winner.pk


@pytest.mark.django_db
def test_import_resume_document_propagates_unrelated_integrity_error(user, monkeypatch):
    user.save()

    def broken_save(*args, **kwargs):
        raise IntegrityError("synthetic unrelated database failure")

    monkeypatch.setattr(Resume, "save", broken_save)
    with pytest.raises(IntegrityError, match="unrelated"):
        import_resume_document(
            {"basics": {"name": "Jane"}}, owner=user, slug="unrelated"
        )
    monkeypatch.undo()
    assert not Resume.objects.filter(slug="unrelated").exists()


@pytest.mark.django_db(databases=["default", "other"])
@pytest.mark.parametrize("existing_on", [None, "other", "default"])
def test_import_resume_document_writes_through_one_routed_alias(
    settings, django_user_model, monkeypatch, existing_on
):
    from django.db import connections

    owners = {
        alias: django_user_model.objects.db_manager(alias).create_user(username="owner")
        for alias in ("default", "other")
    }
    if existing_on is not None:
        Resume.objects.using(existing_on).create(
            name="Existing", slug="routed", owner=owners[existing_on]
        )

    class WriteRouter:
        def db_for_write(self, model, **hints):
            if model is Resume:
                return "other"
            return None

    settings.DATABASE_ROUTERS = [WriteRouter()]
    atomic_aliases = []
    original_atomic = transaction.atomic

    def recording_atomic(using=None, *args, **kwargs):
        atomic_aliases.append(using)
        return original_atomic(using, *args, **kwargs)

    monkeypatch.setattr(transaction, "atomic", recording_atomic)
    for alias in ("default", "other"):
        connections[alias].queries_log.clear()
        connections[alias].force_debug_cursor = True
    try:
        if existing_on == "other":
            with pytest.raises(JsonResumeImportError, match="already exists"):
                import_resume_document(
                    {"basics": {"name": "Jane"}},
                    owner=owners["other"],
                    slug="routed",
                )
            assert atomic_aliases == []
        else:
            result = import_resume_document(
                {"basics": {"name": "Jane"}},
                owner=owners["other"],
                slug="routed",
            )
            assert result.resume._state.db == "other"
            assert atomic_aliases == ["other"]
        default_resume_queries = [
            query["sql"]
            for query in connections["default"].queries
            if "django_resume_resume" in query["sql"]
        ]
    finally:
        for alias in ("default", "other"):
            connections[alias].force_debug_cursor = False
    assert default_resume_queries == []
    assert Resume.objects.using("other").filter(slug="routed").count() == 1
    expected_default = 1 if existing_on == "default" else 0
    assert (
        Resume.objects.using("default").filter(slug="routed").count()
        == expected_default
    )


@pytest.mark.django_db
def test_import_resume_document_restores_django_resume_plugin_data_for_round_trip(user):
    user.save()
    resume = Resume.objects.create(name="Cleo", slug="cleo", owner=user)
    resume.plugin_data = {
        "identity": {
            "name": "Queen Cleo",
            "pronouns": "she | her | Majesty",
            "tagline": "Royal coach",
        },
        "about": {"title": "About", "text": "Rule well."},
        "education": {
            "flat": {"title": "Education"},
            "items": [
                {
                    "id": "alexandria",
                    "school_name": "Alexandria",
                    "school_url": "https://alexandria.example",
                    "degree": "",
                    "start": "Ancient Times",
                    "end": "Cleopatra VII",
                    "position": 0,
                }
            ],
        },
        "pyramid": {"height": 230},
    }
    resume.save()
    before = export_resume(resume)
    assert before.report.valid, before.report.validation_errors

    result = import_resume_document(
        before.document,
        owner=user,
        slug="cleo-roundtrip",
        name="Cleo Round Trip",
    )

    assert result.resume is not None
    imported = Resume.objects.get(slug="cleo-roundtrip")
    assert imported.plugin_data == resume.plugin_data
    after = export_resume(imported)
    assert json.dumps(before.document, indent=2, ensure_ascii=False) == json.dumps(
        after.document, indent=2, ensure_ascii=False
    )
    assert "pyramid" in result.report.restored_plugins


@pytest.mark.django_db
def test_imported_official_schema_sample_renders_and_reexports_identically(
    client, user
):
    user.save()
    document = load_official_schema_sample()

    result = import_resume_document(
        document,
        owner=user,
        slug="jsonresume-schema-sample",
        restore_django_resume_data=False,
    )

    assert result.resume is not None
    client.force_login(user)
    response = client.get(
        reverse("django_resume:cv", kwargs={"slug": "jsonresume-schema-sample"})
    )
    assert response.status_code == 200
    content = response.content.decode("utf-8")
    assert "John Doe" in content
    assert "Company" in content
    export_response = client.get(
        reverse(
            "django_resume:json-resume", kwargs={"slug": "jsonresume-schema-sample"}
        )
    )
    assert export_response.status_code == 200
    assert export_response.headers["Content-Type"] == "application/json; charset=utf-8"
    assert (
        export_response.headers["Content-Disposition"]
        == 'attachment; filename="jsonresume-schema-sample.json"'
    )
    assert (
        export_response.headers["Cache-Control"]
        == "private, no-store, max-age=0, no-cache, must-revalidate"
    )
    assert json.loads(export_response.content) == document

    exported = export_resume(result.resume)
    assert exported.report.valid, exported.report.validation_errors
    assert exported.document == document
    assert any(
        "re-exported unchanged source JSON Resume document" in note
        for note in exported.report.notes
    )


@pytest.mark.django_db
def test_imported_source_document_is_not_reexported_after_mapped_data_changes(user):
    user.save()
    document = load_official_schema_sample()
    result = import_resume_document(
        document,
        owner=user,
        slug="jsonresume-schema-edited",
        restore_django_resume_data=False,
    )
    assert result.resume is not None
    resume = result.resume
    plugin_data = dict(resume.plugin_data)
    identity = dict(plugin_data["identity"])
    identity["name"] = "Jane Changed"
    plugin_data["identity"] = identity
    resume.plugin_data = plugin_data
    resume.save()

    exported = export_resume(resume)

    assert exported.document != document
    assert exported.document["basics"]["name"] == "Jane Changed"
    assert (
        exported.document["meta"]["django_resume"]["plugin_data"] == resume.plugin_data
    )


@pytest.mark.django_db
def test_imported_source_document_is_not_reexported_after_adapterless_data_changes(
    user,
):
    user.save()
    document = load_official_schema_sample()
    result = import_resume_document(
        document,
        owner=user,
        slug="jsonresume-schema-token-edited",
        restore_django_resume_data=False,
    )
    assert result.resume is not None
    resume = result.resume
    plugin_data = dict(resume.plugin_data)
    plugin_data["token"] = {"flat": {"token_required": False}}
    resume.plugin_data = plugin_data
    resume.save()

    exported = export_resume(resume)

    assert exported.document != document
    assert exported.document["meta"]["django_resume"]["plugin_data"]["token"] == {
        "flat": {"token_required": False}
    }


@pytest.mark.django_db
def test_portable_only_import_does_not_reemit_ignored_django_resume_plugin_data(user):
    user.save()
    resume = Resume.objects.create(name="Jane", slug="jane-private-token", owner=user)
    resume.plugin_data = {
        "identity": {"name": "Jane"},
        "token": {
            "flat": {"token_required": True},
            "items": [{"token": "secret-token", "receiver": "Hiring Manager"}],
        },
    }
    resume.save()
    source = export_resume(resume)
    assert "token" in source.document["meta"]["django_resume"]["plugin_data"]

    result = import_resume_document(
        source.document,
        owner=user,
        slug="jane-portable-only",
        restore_django_resume_data=False,
    )

    assert result.resume is not None
    imported = result.resume
    assert "token" not in imported.plugin_data
    exported = export_resume(imported)
    exported_plugin_data = exported.document["meta"]["django_resume"]["plugin_data"]
    assert "token" not in exported_plugin_data
    assert exported_plugin_data == imported.plugin_data
    notes = "\n".join(result.report.notes)
    assert "meta.django_resume.plugin_data was ignored" in notes


@pytest.mark.django_db
def test_json_resume_export_view_requires_resume_owner(client, user, django_user_model):
    user.save()
    other = django_user_model.objects.create_user(username="other", password="password")
    resume = Resume.objects.create(name="Jane", slug="jane-private-json", owner=user)
    IdentityPlugin().data.set_data(resume, {"name": "Jane"})
    resume.save()

    response = client.get(
        reverse("django_resume:json-resume", kwargs={"slug": resume.slug})
    )
    assert response.status_code == 302

    client.force_login(other)
    response = client.get(
        reverse("django_resume:json-resume", kwargs={"slug": resume.slug})
    )
    assert response.status_code == 404

    client.force_login(user)
    response = client.get(
        reverse("django_resume:json-resume", kwargs={"slug": resume.slug})
    )
    assert response.status_code == 200
    assert json.loads(response.content)["basics"]["name"] == "Jane"


@pytest.mark.django_db
def test_import_resume_document_rejects_malformed_restored_plugin_data(user):
    user.save()
    document = {
        "basics": {"name": "Jane"},
        "meta": {"django_resume": {"plugin_data": {"token": "not-a-dict"}}},
    }

    result = import_resume_document(document, owner=user, slug="bad-envelope")

    assert result.resume is None
    assert not result.report.valid
    assert result.report.validation_errors == [
        "meta.django_resume.plugin_data.token must be an object"
    ]
    assert not Resume.objects.filter(slug="bad-envelope").exists()


@pytest.mark.django_db
def test_import_resume_document_rejects_non_object_restored_plugin_data(user):
    user.save()
    document = {
        "basics": {"name": "Jane"},
        "meta": {"django_resume": {"plugin_data": "not-an-object"}},
    }

    result = import_resume_document(document, owner=user, slug="bad-envelope-type")

    assert result.resume is None
    assert not result.report.valid
    assert result.report.validation_errors == [
        "meta.django_resume.plugin_data must be an object"
    ]


@pytest.mark.django_db
def test_import_resume_document_rejects_render_crashing_plugin_data_shape(user):
    user.save()
    document = {
        "basics": {"name": "Jane"},
        "meta": {"django_resume": {"plugin_data": {"token": {"flat": "bad"}}}},
    }

    result = import_resume_document(document, owner=user, slug="bad-token-envelope")

    assert result.resume is None
    assert not result.report.valid
    assert result.report.validation_errors == [
        "meta.django_resume.plugin_data.token.flat must be an object"
    ]
    assert not Resume.objects.filter(slug="bad-token-envelope").exists()


@pytest.mark.django_db
def test_preserved_extensions_are_stored_and_reexported(user):
    user.save()
    document = {
        "basics": {"name": "Jane"},
        "meta": {
            "django_resume": {
                "preserved_extensions": [
                    {
                        "source_path": "/basics/x-third-party",
                        "payload": {"rating": "excellent"},
                        "origin": "third-party",
                    }
                ]
            }
        },
    }

    result = import_resume_document(
        document,
        owner=user,
        slug="jane-preserved",
        restore_django_resume_data=False,
    )

    assert result.resume is not None
    exported = export_resume(result.resume)
    assert exported.document["meta"]["django_resume"]["preserved_extensions"] == [
        {
            "source_path": "/basics/x-third-party",
            "payload": {"rating": "excellent"},
            "origin": "third-party",
        }
    ]


@pytest.mark.django_db
def test_import_resume_document_rejects_duplicate_source_path_adapters(user):
    user.save()

    class _Adapter:
        source_paths = ("/basics",)

        def import_data(self, document):
            from django_resume.interchange.protocols import AdapterImport

            return AdapterImport(plugin_data={"name": "Jane"})

    class _Plugin:
        def __init__(self, name):
            self.name = name

        def get_import_adapters(self):
            return {"json_resume": _Adapter()}

    class _Registry:
        @staticmethod
        def get_all_plugins():
            return [_Plugin("a"), _Plugin("b")]

    with pytest.raises(
        JsonResumeImportError,
        match="Multiple import adapters claim source path '/basics'",
    ):
        import_resume_document(
            {"basics": {"name": "Jane"}},
            owner=user,
            slug="conflict",
            registry=_Registry(),
            restore_django_resume_data=False,
        )


@pytest.mark.django_db
def test_import_resume_document_rejects_overlapping_source_path_adapters(user):
    user.save()

    class _Adapter:
        def __init__(self, source_paths):
            self.source_paths = source_paths

        def import_data(self, document):
            from django_resume.interchange.protocols import AdapterImport

            return AdapterImport(plugin_data={"name": "Jane"})

    class _Plugin:
        def __init__(self, name, source_paths):
            self.name = name
            self.source_paths = source_paths

        def get_import_adapters(self):
            return {"json_resume": _Adapter(self.source_paths)}

    class _Registry:
        @staticmethod
        def get_all_plugins():
            return [
                _Plugin("parent", ("/basics",)),
                _Plugin("child", ("/basics/name",)),
            ]

    with pytest.raises(
        JsonResumeImportError,
        match="Overlapping import source paths '/basics' and '/basics/name'",
    ):
        import_resume_document(
            {"basics": {"name": "Jane"}},
            owner=user,
            slug="overlap",
            registry=_Registry(),
            restore_django_resume_data=False,
        )


@pytest.mark.django_db
@pytest.mark.parametrize("source_path", ["/", "/basics/", "/a~1b", "basics", ""])
def test_import_resume_document_rejects_unsupported_source_path(user, source_path):
    user.save()
    called = []

    class _Adapter:
        source_paths = (source_path,)

        def import_data(self, document):
            called.append(True)
            raise AssertionError("adapter must not run")

    class _Plugin:
        name = "broken"

        @staticmethod
        def get_import_adapters():
            return {"json_resume": _Adapter()}

    class _Registry:
        @staticmethod
        def get_all_plugins():
            return [_Plugin()]

    with pytest.raises(
        JsonResumeImportError,
        match="Import adapter for plugin 'broken' declares an unsupported source path",
    ):
        import_resume_document(
            {"basics": {"name": "Jane"}},
            owner=user,
            slug="bad-pointer",
            registry=_Registry(),
            restore_django_resume_data=False,
        )
    assert called == []
    assert not Resume.objects.filter(slug="bad-pointer").exists()


@pytest.mark.django_db
def test_import_resume_document_rejects_adapter_without_source_paths(user):
    user.save()

    class _Adapter:
        def import_data(self, document):
            from django_resume.interchange.protocols import AdapterImport

            return AdapterImport(plugin_data={"name": "Jane"})

    class _Plugin:
        name = "broken"

        @staticmethod
        def get_import_adapters():
            return {"json_resume": _Adapter()}

    class _Registry:
        @staticmethod
        def get_all_plugins():
            return [_Plugin()]

    with pytest.raises(
        JsonResumeImportError,
        match="Import adapter for plugin 'broken' has no source_paths",
    ):
        import_resume_document(
            {"basics": {"name": "Jane"}},
            owner=user,
            slug="missing-source-paths",
            registry=_Registry(),
            restore_django_resume_data=False,
        )


def test_portable_document_strips_django_resume_private_envelope():
    document = {
        "basics": {"name": "Jane"},
        "meta": {
            "version": "v1.0.0",
            "django_resume": {"plugin_data": {"token": {"items": ["secret"]}}},
        },
    }

    result = portable_document(document)

    assert result == {"basics": {"name": "Jane"}, "meta": {"version": "v1.0.0"}}
    assert "django_resume" in document["meta"]


def test_portable_document_removes_empty_meta_after_stripping_envelope():
    document = {
        "basics": {"name": "Jane"},
        "meta": {"django_resume": {"plugin_data": {}}},
    }

    assert portable_document(document) == {"basics": {"name": "Jane"}}


def test_theme_catalog_has_valid_default_entries():
    catalog = json_resume_themes.theme_catalog()

    assert len(catalog) >= 4
    assert all(isinstance(entry, ThemeCatalogEntry) for entry in catalog)
    assert catalog_theme("even").package == "jsonresume-theme-even"
    assert catalog_theme("even").version == "0.26.1"
    assert catalog_theme("even").enabled is True


@pytest.mark.parametrize("key_field", [{}, {"key": "custom"}])
def test_theme_catalog_accepts_setting_override(settings, key_field):
    settings.DJANGO_RESUME_JSON_RESUME_THEME_CATALOG = {
        "custom": {
            **key_field,
            "package": "jsonresume-theme-even",
            "version": "0.26.1",
            "display_name": "Custom Even",
            "description": "Deployment approved theme.",
            "preview_image": "/static/themes/even.png",
            "registry_preview_url": "https://registry.example/even",
            "enabled": True,
        }
    }

    catalog = json_resume_themes.theme_catalog()

    assert [entry.key for entry in catalog] == ["custom"]
    assert catalog[0].display_name == "Custom Even"
    assert catalog_theme("custom") == catalog[0]


@pytest.mark.parametrize("as_object", [False, True])
def test_theme_catalog_rejects_mapping_key_mismatch(settings, as_object):
    metadata = {
        "key": "alternate",
        "package": "jsonresume-theme-even",
        "version": "0.26.1",
        "display_name": "Alternate Even",
        "description": "",
        "preview_image": "",
        "registry_preview_url": "",
        "enabled": True,
    }
    entry = ThemeCatalogEntry(**metadata) if as_object else metadata
    settings.DJANGO_RESUME_JSON_RESUME_THEME_CATALOG = {"custom": entry}

    with pytest.raises(JsonResumeThemeError, match=r"'custom'.*'alternate'"):
        catalog_theme("alternate")


def test_theme_catalog_rejects_invalid_entries(settings):
    settings.DJANGO_RESUME_JSON_RESUME_THEME_CATALOG = [
        {
            "key": "../bad",
            "package": "jsonresume-theme-even",
            "version": "0.26.1",
            "display_name": "Bad",
            "description": "",
            "preview_image": "",
            "registry_preview_url": "",
            "enabled": True,
        }
    ]

    with pytest.raises(
        JsonResumeThemeError, match="Invalid JSON Resume theme catalog key"
    ):
        json_resume_themes.theme_catalog()


def test_dynamic_theme_install_is_disabled_by_default(settings):
    if hasattr(settings, "DJANGO_RESUME_JSON_RESUME_ALLOW_DYNAMIC_THEME_INSTALL"):
        del settings.DJANGO_RESUME_JSON_RESUME_ALLOW_DYNAMIC_THEME_INSTALL

    assert dynamic_theme_install_allowed() is False

    settings.DJANGO_RESUME_JSON_RESUME_ALLOW_DYNAMIC_THEME_INSTALL = True

    assert dynamic_theme_install_allowed() is True


def test_search_themes_queries_npm_registry_and_filters_results(monkeypatch):
    payload = {
        "objects": [
            {
                "package": {
                    "name": "jsonresume-theme-even",
                    "version": "0.26.1",
                    "description": "Flat theme",
                    "keywords": ["jsonresume-theme"],
                }
            },
            {
                "package": {
                    "name": "@jsonresume/jsonresume-theme-professional",
                    "version": "1.0.0",
                    "description": "Official theme",
                    "keywords": ["jsonresume-theme"],
                }
            },
            {
                "package": {
                    "name": "not-a-theme",
                    "version": "1.0.0",
                    "description": "Nope",
                    "keywords": [],
                }
            },
        ]
    }
    seen_urls = []

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        @staticmethod
        def read():
            return json.dumps(payload).encode("utf-8")

    def fake_urlopen(url, timeout):
        seen_urls.append(url)
        assert timeout == 8.0
        return _Response()

    monkeypatch.setattr(json_resume_themes, "urlopen", fake_urlopen)

    results = search_themes("even")

    assert [result.name for result in results] == ["jsonresume-theme-even"]
    assert "keywords%3Ajsonresume-theme" in seen_urls[0]
    assert "even" not in seen_urls[0]

    results = search_themes("")

    assert [result.name for result in results] == [
        "jsonresume-theme-even",
        "@jsonresume/jsonresume-theme-professional",
    ]


def test_install_theme_runs_npm_install_in_configured_cache(
    tmp_path, settings, monkeypatch
):
    settings.DJANGO_RESUME_JSON_RESUME_THEME_DIR = tmp_path / "themes"
    commands = []

    monkeypatch.setattr(shutil, "which", lambda name: f"/bin/{name}")

    def fake_run(command, *, cwd, timeout):
        commands.append((command, cwd, timeout))
        from .theme_generation_test import fake_npm

        return fake_npm(command, cwd=cwd, timeout=timeout)

    monkeypatch.setattr(theme_process, "run_process", fake_run)

    install_theme("jsonresume-theme-even")

    command, cwd, timeout = commands[0]
    assert command[:2] == ["/bin/npm", "install"]
    assert "--ignore-scripts" in command
    assert "--save-exact" in command
    assert f"resumed@{json_resume_themes.RESUMED_VERSION}" in command
    assert "resumed" not in command
    assert "jsonresume-theme-even" in command
    assert cwd.parent == tmp_path / "themes"
    assert cwd.name.startswith("generation-")
    assert timeout == 90.0


def test_install_catalog_theme_uses_pinned_package_version(
    tmp_path, settings, monkeypatch
):
    settings.DJANGO_RESUME_JSON_RESUME_THEME_DIR = tmp_path / "themes"
    commands = []

    monkeypatch.setattr(shutil, "which", lambda name: f"/bin/{name}")

    def fake_run(command, *, cwd, timeout):
        commands.append(command)
        from .theme_generation_test import fake_npm

        return fake_npm(command, cwd=cwd, timeout=timeout)

    monkeypatch.setattr(theme_process, "run_process", fake_run)

    entry = install_catalog_theme("even")

    assert entry.package == "jsonresume-theme-even"
    assert commands[0][-1] == "jsonresume-theme-even@0.26.1"
    assert "jsonresume-theme-even" not in commands[0]


def test_install_theme_rejects_unsupported_package_name():
    with pytest.raises(JsonResumeThemeError, match="Unsupported JSON Resume theme"):
        install_theme("--ignore-scripts")


def test_install_uses_configured_exact_resumed_version(tmp_path, settings, monkeypatch):
    settings.DJANGO_RESUME_JSON_RESUME_THEME_DIR = tmp_path / "themes"
    settings.DJANGO_RESUME_JSON_RESUME_RESUMED_VERSION = "6.1.0"
    commands = []
    monkeypatch.setattr(shutil, "which", lambda name: f"/bin/{name}")

    def fake_run(command, *, cwd, timeout):
        commands.append(command)
        from .theme_generation_test import fake_npm

        return fake_npm(command, cwd=cwd, timeout=timeout)

    monkeypatch.setattr(theme_process, "run_process", fake_run)

    install_catalog_theme("even")

    assert "resumed@6.1.0" in commands[0]
    assert "--ignore-scripts" in commands[0]


@pytest.mark.parametrize("version", ["latest", "^7.0.0", "7", 7, ""])
def test_install_rejects_unpinned_resumed_version(
    tmp_path, settings, monkeypatch, version
):
    settings.DJANGO_RESUME_JSON_RESUME_THEME_DIR = tmp_path / "themes"
    settings.DJANGO_RESUME_JSON_RESUME_RESUMED_VERSION = version
    monkeypatch.setattr(shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(
        theme_process,
        "run_process",
        lambda *args, **kwargs: pytest.fail("npm must not run"),
    )

    with pytest.raises(JsonResumeThemeError, match="exact version"):
        install_catalog_theme("even")


def test_install_catalog_themes_installs_enabled_entries_in_one_command(
    tmp_path, settings, monkeypatch
):
    settings.DJANGO_RESUME_JSON_RESUME_THEME_DIR = tmp_path / "themes"
    commands = []
    monkeypatch.setattr(shutil, "which", lambda name: f"/bin/{name}")

    def fake_run(command, *, cwd, timeout):
        commands.append(command)
        from .theme_generation_test import fake_npm

        return fake_npm(command, cwd=cwd, timeout=timeout)

    monkeypatch.setattr(theme_process, "run_process", fake_run)
    out = StringIO()

    call_command("install_json_resume_catalog_themes", "even", "flat", stdout=out)

    assert len(commands) == 1
    assert "--ignore-scripts" in commands[0]
    assert commands[0][-2:] == [
        "jsonresume-theme-even@0.26.1",
        "jsonresume-theme-flat@0.3.7",
    ]
    assert "Installed jsonresume-theme-flat@0.3.7" in out.getvalue()

    commands.clear()
    call_command("install_json_resume_catalog_themes", stdout=StringIO())
    enabled = [entry for entry in json_resume_themes.theme_catalog() if entry.enabled]
    assert len(commands[0]) - commands[0].index(
        f"resumed@{json_resume_themes.RESUMED_VERSION}"
    ) - 1 == len(enabled)


def test_install_catalog_themes_command_reports_unknown_key(settings, tmp_path):
    settings.DJANGO_RESUME_JSON_RESUME_THEME_DIR = tmp_path / "themes"
    with pytest.raises(CommandError, match="Unknown JSON Resume theme catalog key"):
        call_command("install_json_resume_catalog_themes", "nope")


def test_install_catalog_themes_rejects_conflicting_enabled_pins(
    tmp_path, settings, monkeypatch
):
    from .theme_generation_test import fake_npm

    target = tmp_path / "themes"
    settings.DJANGO_RESUME_JSON_RESUME_THEME_DIR = target
    monkeypatch.setattr(shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(theme_process, "run_process", fake_npm)
    installed = install_catalog_theme("even")
    marker = target / ".current"
    active = marker.read_text()
    generations = sorted(target.glob("generation-*"))
    settings.DJANGO_RESUME_JSON_RESUME_THEME_CATALOG = [
        installed,
        {
            "key": "alternate",
            "package": installed.package,
            "version": "0.27.0",
            "display_name": "Alternate",
        },
    ]
    monkeypatch.setattr(
        theme_process,
        "run_process",
        lambda *args, **kwargs: pytest.fail("npm must not run"),
    )

    for keys in ((), ("even",)):
        with pytest.raises(CommandError, match=r"Conflicting.*jsonresume-theme-even"):
            call_command("install_json_resume_catalog_themes", *keys)
    assert marker.read_text() == active
    assert sorted(target.glob("generation-*")) == generations
    assert json_resume_themes.catalog_theme_installed(installed)


def test_catalog_accepts_same_version_alias_and_disabled_alternate(settings):
    entry = {"package": "jsonresume-theme-even", "display_name": "Even"}
    settings.DJANGO_RESUME_JSON_RESUME_THEME_CATALOG = [
        {**entry, "key": "even", "version": "0.26.1"},
        {**entry, "key": "alias", "version": "0.26.1"},
        {**entry, "key": "alternate", "version": "0.27.0", "enabled": False},
    ]

    assert catalog_theme("alias").version == catalog_theme("even").version
    assert catalog_theme("alternate", enabled_only=False).enabled is False


def _fake_installed_theme(target: Path, package: str, version: str) -> None:
    package_dir = target / "node_modules" / package
    package_dir.mkdir(parents=True)
    (package_dir / "package.json").write_text(
        _json.dumps({"name": package, "version": version}), encoding="utf-8"
    )
    bin_dir = target / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    theme_cache.resumed_bin(target).write_text("", encoding="utf-8")
    renderer_dir = target / "node_modules" / "resumed"
    renderer_dir.mkdir(exist_ok=True)
    (renderer_dir / "package.json").write_text(
        _json.dumps({"version": json_resume_themes.RESUMED_VERSION}), encoding="utf-8"
    )


def test_catalog_theme_installed_requires_pinned_version_and_resumed(
    tmp_path, settings
):
    target = tmp_path / "themes"
    settings.DJANGO_RESUME_JSON_RESUME_THEME_DIR = target
    entry = catalog_theme("even")

    assert json_resume_themes.catalog_theme_installed(entry) is False

    _fake_installed_theme(target, "jsonresume-theme-even", "0.25.0")
    assert json_resume_themes.catalog_theme_installed(entry) is False

    (target / "node_modules" / "jsonresume-theme-even" / "package.json").write_text(
        _json.dumps({"version": "0.26.1"}), encoding="utf-8"
    )
    assert json_resume_themes.catalog_theme_installed(entry) is True

    theme_cache.resumed_bin(target).unlink()
    assert json_resume_themes.catalog_theme_installed(entry) is False


@pytest.mark.parametrize("failure_at", ["wait", "second_thread_start"])
@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_run_process_cleans_owned_process_on_interruption(
    tmp_path, monkeypatch, failure_at, cleanup_fails
):
    from io import BytesIO
    from unittest.mock import Mock

    primary = (
        KeyboardInterrupt() if failure_at == "wait" else RuntimeError("start failed")
    )
    process = Mock(stdout=BytesIO(), stderr=BytesIO())
    process.wait.return_value = 0
    monkeypatch.setattr(
        theme_process,
        "_wait_process_exit",
        Mock(side_effect=primary if failure_at == "wait" else None),
    )
    threads = [Mock(), Mock()]
    for thread in threads:
        thread.is_alive.return_value = False
    if failure_at == "second_thread_start":
        threads[1].start.side_effect = primary
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=process))
    monkeypatch.setattr(threading, "Thread", Mock(side_effect=threads))
    terminate = Mock(side_effect=OSError("cleanup failed") if cleanup_fails else None)
    monkeypatch.setattr(theme_process, "_terminate_process_tree", terminate)

    with pytest.raises(type(primary)) as caught:
        theme_process.run_process(["synthetic-renderer"], cwd=tmp_path, timeout=5)

    assert caught.value is primary
    terminate.assert_called_once_with(process)
    assert (
        process.wait.call_args.kwargs["timeout"] == theme_process._READER_JOIN_TIMEOUT
    )
    assert process.stdout.closed
    assert process.stderr.closed
    threads[0].join.assert_called_once_with(timeout=theme_process._READER_JOIN_TIMEOUT)
    if failure_at == "second_thread_start":
        threads[1].join.assert_not_called()
    else:
        threads[1].join.assert_called_once_with(
            timeout=theme_process._READER_JOIN_TIMEOUT
        )


def test_run_process_rejects_oversized_child_output(settings):
    settings.DJANGO_RESUME_JSON_RESUME_PROCESS_OUTPUT_MAX_BYTES = 32

    with pytest.raises(JsonResumeThemeError, match="stdout exceeded maximum size"):
        theme_process.run_process(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.write('x' * 1000); sys.stdout.flush()",
            ],
            cwd=Path.cwd(),
            timeout=HANG_GUARD,
        )


def test_run_process_timeout_kills_descendants_holding_output_pipes(
    tmp_path, monkeypatch
):
    lock, ready = tmp_path / "descendant.lock", tmp_path / "ready"
    readings = []

    def monotonic():
        # The time limit passes as soon as the descendant holds the pipes.
        passed = HANG_GUARD if readings and ready.exists() else 0
        readings.append(time.monotonic() + passed)
        return readings[-1]

    monkeypatch.setattr(
        theme_process, "time", SimpleNamespace(monotonic=monotonic, sleep=time.sleep)
    )
    with pytest.raises(JsonResumeThemeError, match="timed out"):
        theme_process.run_process(
            [
                sys.executable,
                "-c",
                "import subprocess, sys; "
                f"subprocess.run([sys.executable, '-c', {hold_lock_code(lock, ready)!r}])",
            ],
            cwd=tmp_path,
            timeout=HANG_GUARD,
        )

    assert_lock_holder_was_killed(lock, ready)


@pytest.mark.django_db
def test_render_theme_writes_portable_resume_and_returns_html(
    tmp_path, settings, monkeypatch, user
):
    settings.DJANGO_RESUME_JSON_RESUME_THEME_DIR = tmp_path / "themes"
    target = json_resume_themes.cache_dir()
    resumed_bin = target / "node_modules" / ".bin" / "resumed"
    resumed_bin.parent.mkdir(parents=True)
    resumed_bin.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    user.save()
    resume = Resume.objects.create(name="Jane", slug="jane-theme", owner=user)
    IdentityPlugin().data.set_data(resume, {"name": "Jane Dœ"})
    resume.save()
    written_resume = {}

    def fake_run(command, *, cwd, timeout, file_size_limit):
        resume_path = Path(command[2])
        output_path = Path(command[command.index("--output") + 1])
        input_bytes = resume_path.read_bytes()
        assert "Jane Dœ".encode("utf-8") in input_bytes
        written_resume.update(json.loads(input_bytes.decode("utf-8")))
        output_path.write_text("<html><body>Even Jane</body></html>", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(theme_process, "run_process", fake_run)

    rendered = render_theme(resume, "jsonresume-theme-even")

    assert rendered.html == "<html><body>Even Jane</body></html>"
    assert rendered.theme_name == "jsonresume-theme-even"
    assert written_resume["basics"]["name"] == "Jane Dœ"
    assert written_resume["basics"]["location"] == {
        "address": "",
        "postalCode": "",
        "city": "",
        "region": "",
        "countryCode": "",
    }
    assert written_resume["basics"]["website"] == ""
    assert written_resume["basics"]["picture"] == ""
    assert "django_resume" not in written_resume.get("meta", {})


@pytest.mark.django_db
def test_render_theme_normalizes_document_for_brittle_theme_shapes(
    tmp_path, settings, monkeypatch, user
):
    settings.DJANGO_RESUME_JSON_RESUME_THEME_DIR = tmp_path / "themes"
    target = json_resume_themes.cache_dir()
    resumed_bin = target / "node_modules" / ".bin" / "resumed"
    resumed_bin.parent.mkdir(parents=True)
    resumed_bin.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    user.save()
    resume = Resume.objects.create(name="Jane", slug="jane-a11y-theme", owner=user)
    IdentityPlugin().data.set_data(
        resume,
        {
            "name": "Jane Doe",
            "location_name": "Berlin",
            "avatar_img": "avatars/jane.png",
        },
    )
    resume.save()
    written_resume = {}

    def fake_run(command, *, cwd, timeout, file_size_limit):
        resume_path = Path(command[2])
        output_path = Path(command[command.index("--output") + 1])
        written_resume.update(json.loads(resume_path.read_text(encoding="utf-8")))
        output_path.write_text("<html><body>A11y Jane</body></html>", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(theme_process, "run_process", fake_run)

    render_theme(resume, "jsonresume-theme-a11y")

    basics = written_resume["basics"]
    assert basics["location"] == {
        "address": "Berlin",
        "postalCode": "",
        "city": "",
        "region": "",
        "countryCode": "",
    }
    assert basics["picture"] == basics["image"]
    assert basics["website"] == ""


@pytest.mark.django_db
def test_selected_catalog_theme_uses_key_storage_and_resolves_package(user):
    user.save()
    resume = Resume.objects.create(name="Jane", slug="jane-catalog-key", owner=user)

    set_selected_catalog_theme(resume, "even")

    resume.refresh_from_db()
    assert resume.integration_data["json_resume"]["theme"] == {
        "key": "even",
        "package": "jsonresume-theme-even",
        "version": "0.26.1",
    }
    assert selected_catalog_theme_key(resume) == "even"
    assert selected_theme_name(resume) == "jsonresume-theme-even"


@pytest.mark.django_db
def test_selected_theme_name_keeps_legacy_package_fallback(user):
    user.save()
    resume = Resume.objects.create(
        name="Jane",
        slug="jane-legacy-theme",
        owner=user,
        integration_data={
            "json_resume": {"theme": {"package": "jsonresume-theme-even"}}
        },
    )

    assert selected_catalog_theme_key(resume) is None
    assert selected_theme_name(resume) == "jsonresume-theme-even"


@pytest.mark.django_db
def test_json_resume_theme_selector_shows_catalog_without_dynamic_search(
    client, user, monkeypatch
):
    user.save()
    resume = Resume.objects.create(name="Jane", slug="jane-selector", owner=user)
    client.force_login(user)

    monkeypatch.setattr(
        "django_resume.views.search_themes",
        lambda query: pytest.fail("default selector must not search npm"),
    )

    response = client.get(
        reverse("django_resume:json-resume-themes", kwargs={"slug": resume.slug})
    )

    assert response.status_code == 200
    content = response.content.decode("utf-8")
    assert "jsonresume-theme-even" in content
    assert "Use render theme" in content
    assert "Preview render" in content
    assert "may use different resume data or theme package versions" in content
    assert "Development discovery" not in content
    assert "Install and apply" not in content


@pytest.mark.django_db
def test_json_resume_theme_selector_shows_dynamic_search_when_enabled(
    client, user, settings, monkeypatch
):
    settings.DJANGO_RESUME_JSON_RESUME_ALLOW_DYNAMIC_THEME_INSTALL = True
    user.save()
    resume = Resume.objects.create(
        name="Jane", slug="jane-dynamic-selector", owner=user
    )
    client.force_login(user)
    seen_queries = []

    def fake_search(query):
        seen_queries.append(query)
        return [
            ThemeSearchResult(
                name="jsonresume-theme-even",
                version="0.26.1",
                description="Flat theme",
                keywords=("jsonresume-theme",),
            )
        ]

    monkeypatch.setattr("django_resume.views.search_themes", fake_search)

    response = client.get(
        reverse("django_resume:json-resume-themes", kwargs={"slug": resume.slug}),
        {"q": "even"},
    )

    assert response.status_code == 200
    content = response.content.decode("utf-8")
    assert "Development discovery" in content
    assert "Install and apply" in content
    assert seen_queries == ["even"]


@pytest.mark.django_db
def test_json_resume_theme_selector_requires_owner(client, user, django_user_model):
    user.save()
    other = django_user_model.objects.create_user(username="other", password="pw")
    resume = Resume.objects.create(name="Jane", slug="jane-theme-private", owner=user)

    response = client.get(
        reverse("django_resume:json-resume-themes", kwargs={"slug": resume.slug})
    )
    assert response.status_code == 302

    client.force_login(other)
    response = client.get(
        reverse("django_resume:json-resume-themes", kwargs={"slug": resume.slug})
    )
    assert response.status_code == 404


@pytest.mark.django_db
def test_dynamic_install_json_resume_theme_view_rejects_by_default(
    client, user, monkeypatch
):
    user.save()
    resume = Resume.objects.create(
        name="Jane", slug="jane-install-theme-disabled", owner=user
    )
    client.force_login(user)

    monkeypatch.setattr(
        "django_resume.views.install_theme",
        lambda package_name: pytest.fail("dynamic install must be disabled"),
    )

    response = client.post(
        reverse(
            "django_resume:json-resume-theme-install", kwargs={"slug": resume.slug}
        ),
        {"package": "jsonresume-theme-even"},
    )

    assert response.status_code == 404
    resume.refresh_from_db()
    assert selected_theme_name(resume) is None


@pytest.mark.django_db
def test_dynamic_install_json_resume_theme_view_applies_when_enabled(
    client, user, settings, monkeypatch
):
    settings.DJANGO_RESUME_JSON_RESUME_ALLOW_DYNAMIC_THEME_INSTALL = True
    user.save()
    resume = Resume.objects.create(name="Jane", slug="jane-install-theme", owner=user)
    client.force_login(user)
    installed = []

    def fake_install(package_name):
        installed.append(package_name)

    monkeypatch.setattr("django_resume.views.install_theme", fake_install)

    response = client.post(
        reverse(
            "django_resume:json-resume-theme-install", kwargs={"slug": resume.slug}
        ),
        {"package": "jsonresume-theme-even", "q": "even & clean"},
    )

    assert response.status_code == 302
    assert response["Location"].endswith("?q=even+%26+clean")
    assert installed == ["jsonresume-theme-even"]
    resume.refresh_from_db()
    assert selected_theme_name(resume) == "jsonresume-theme-even"


@pytest.mark.django_db
def test_preview_catalog_theme_renders_without_persisting_selection(
    client, user, settings, monkeypatch
):
    settings.DJANGO_RESUME_JSON_RESUME_ALLOW_CATALOG_THEME_INSTALL = True
    user.save()
    resume = Resume.objects.create(name="Jane", slug="jane-preview-theme", owner=user)
    client.force_login(user)
    installed = []

    monkeypatch.setattr(
        "django_resume.views.install_catalog_theme",
        lambda key: installed.append(key) or catalog_theme(key),
    )
    monkeypatch.setattr(
        "django_resume.views.render_catalog_theme",
        lambda resume, key: RenderedTheme(
            html=f"<html><body>{key} preview</body></html>",
            theme_name="jsonresume-theme-even",
            notes=(),
        ),
    )

    response = client.post(
        reverse(
            "django_resume:json-resume-theme-preview",
            kwargs={"slug": resume.slug, "key": "even"},
        )
    )

    assert response.status_code == 200
    assert response.content == b"<html><body>even preview</body></html>"
    assert (
        response.headers["Cache-Control"]
        == "private, no-store, max-age=0, no-cache, must-revalidate"
    )
    csp = response.headers["Content-Security-Policy"]
    assert "script-src" not in csp
    assert "https://fonts.googleapis.com" not in csp
    assert installed == ["even"]
    resume.refresh_from_db()
    assert selected_theme_name(resume) is None


@pytest.mark.django_db
def test_use_catalog_theme_persists_catalog_key(client, user, settings, monkeypatch):
    settings.DJANGO_RESUME_JSON_RESUME_ALLOW_CATALOG_THEME_INSTALL = True
    user.save()
    resume = Resume.objects.create(name="Jane", slug="jane-use-theme", owner=user)
    client.force_login(user)
    installed = []

    monkeypatch.setattr(
        "django_resume.views.install_catalog_theme",
        lambda key: installed.append(key) or catalog_theme(key),
    )

    response = client.post(
        reverse(
            "django_resume:json-resume-theme-use",
            kwargs={"slug": resume.slug, "key": "even"},
        )
    )

    assert response.status_code == 302
    assert installed == ["even"]
    resume.refresh_from_db()
    assert selected_catalog_theme_key(resume) == "even"
    assert selected_theme_name(resume) == "jsonresume-theme-even"


@pytest.mark.django_db
def test_catalog_install_disabled_by_default_refuses_uninstalled_theme(
    client, user, settings, tmp_path, monkeypatch
):
    settings.DJANGO_RESUME_JSON_RESUME_THEME_DIR = tmp_path / "themes"
    assert not hasattr(
        settings, "DJANGO_RESUME_JSON_RESUME_ALLOW_CATALOG_THEME_INSTALL"
    )
    user.save()
    resume = Resume.objects.create(name="Jane", slug="jane-no-install", owner=user)
    client.force_login(user)
    monkeypatch.setattr(
        "django_resume.views.install_catalog_theme",
        lambda key: pytest.fail("catalog install must be disabled by default"),
    )
    monkeypatch.setattr(
        "django_resume.views.render_catalog_theme",
        lambda resume, key: pytest.fail("uninstalled theme must not render"),
    )

    preview_response = client.post(
        reverse(
            "django_resume:json-resume-theme-preview",
            kwargs={"slug": resume.slug, "key": "even"},
        )
    )
    use_response = client.post(
        reverse(
            "django_resume:json-resume-theme-use",
            kwargs={"slug": resume.slug, "key": "even"},
        )
    )
    selector_response = client.get(
        reverse("django_resume:json-resume-themes", kwargs={"slug": resume.slug})
    )

    assert preview_response.status_code == 403
    assert b"not installed" in preview_response.content
    assert use_response.status_code == 403
    assert "not installed" in use_response.content.decode()
    resume.refresh_from_db()
    assert selected_catalog_theme_key(resume) is None
    assert "Installing catalog themes from the browser is disabled" in (
        selector_response.content.decode()
    )


@pytest.mark.django_db
def test_catalog_install_disabled_still_uses_operator_installed_theme(
    client, user, settings, tmp_path, monkeypatch
):
    target = tmp_path / "themes"
    settings.DJANGO_RESUME_JSON_RESUME_THEME_DIR = target
    settings.DJANGO_RESUME_JSON_RESUME_ALLOW_CATALOG_THEME_INSTALL = False
    _fake_installed_theme(target, "jsonresume-theme-even", "0.26.1")
    user.save()
    resume = Resume.objects.create(name="Jane", slug="jane-preinstalled", owner=user)
    client.force_login(user)
    monkeypatch.setattr(
        "django_resume.views.install_catalog_theme",
        lambda key: pytest.fail("catalog install is disabled"),
    )
    monkeypatch.setattr(
        "django_resume.views.render_catalog_theme",
        lambda resume, key: RenderedTheme(
            html="<html><body>preinstalled</body></html>",
            theme_name="jsonresume-theme-even",
            notes=(),
        ),
    )

    preview_response = client.post(
        reverse(
            "django_resume:json-resume-theme-preview",
            kwargs={"slug": resume.slug, "key": "even"},
        )
    )
    use_response = client.post(
        reverse(
            "django_resume:json-resume-theme-use",
            kwargs={"slug": resume.slug, "key": "even"},
        )
    )

    assert preview_response.status_code == 200
    assert use_response.status_code == 302
    resume.refresh_from_db()
    assert selected_catalog_theme_key(resume) == "even"


@pytest.mark.django_db
def test_catalog_theme_routes_reject_unknown_or_disabled_keys(
    client, user, settings, monkeypatch
):
    settings.DJANGO_RESUME_JSON_RESUME_THEME_CATALOG = [
        {
            "key": "disabled",
            "package": "jsonresume-theme-even",
            "version": "0.26.1",
            "display_name": "Disabled",
            "description": "",
            "preview_image": "",
            "registry_preview_url": "",
            "enabled": False,
        }
    ]
    user.save()
    resume = Resume.objects.create(name="Jane", slug="jane-disabled-theme", owner=user)
    client.force_login(user)
    monkeypatch.setattr(
        "django_resume.views.install_catalog_theme",
        lambda key: pytest.fail("disabled catalog theme must not install"),
    )

    preview_response = client.post(
        reverse(
            "django_resume:json-resume-theme-preview",
            kwargs={"slug": resume.slug, "key": "disabled"},
        )
    )
    use_response = client.post(
        reverse(
            "django_resume:json-resume-theme-use",
            kwargs={"slug": resume.slug, "key": "unknown"},
        )
    )

    assert preview_response.status_code == 404
    assert use_response.status_code == 404


@pytest.mark.django_db
def test_catalog_theme_preview_and_use_require_owner(
    client, user, django_user_model, monkeypatch
):
    user.save()
    other = django_user_model.objects.create_user(username="other", password="pw")
    resume = Resume.objects.create(name="Jane", slug="jane-private-preview", owner=user)
    preview_url = reverse(
        "django_resume:json-resume-theme-preview",
        kwargs={"slug": resume.slug, "key": "even"},
    )
    use_url = reverse(
        "django_resume:json-resume-theme-use",
        kwargs={"slug": resume.slug, "key": "even"},
    )
    monkeypatch.setattr(
        "django_resume.views.install_catalog_theme",
        lambda key: pytest.fail("unauthorized routes must not install"),
    )

    assert client.post(preview_url).status_code == 302
    assert client.post(use_url).status_code == 302

    client.force_login(other)
    assert client.post(preview_url).status_code == 404
    assert client.post(use_url).status_code == 404


@pytest.mark.django_db
def test_render_json_resume_theme_view_returns_theme_html(client, user, monkeypatch):
    user.save()
    resume = Resume.objects.create(name="Jane", slug="jane-render-theme", owner=user)
    client.force_login(user)

    monkeypatch.setattr(
        "django_resume.views.render_selected_theme",
        lambda resume: RenderedTheme(
            html="<html><body>Themed Jane</body></html>",
            theme_name="jsonresume-theme-even",
            notes=(),
        ),
    )

    response = client.get(
        reverse("django_resume:json-resume-rendered", kwargs={"slug": resume.slug})
    )

    assert response.status_code == 200
    assert response.content == b"<html><body>Themed Jane</body></html>"
    assert (
        response.headers["Cache-Control"]
        == "private, no-store, max-age=0, no-cache, must-revalidate"
    )
    assert "Content-Security-Policy" in response.headers
    csp = response.headers["Content-Security-Policy"]
    assert "img-src 'self' data: https:" in csp
    assert "style-src 'unsafe-inline'" in csp
    assert "script-src" not in csp
    assert "https://fonts.googleapis.com" not in csp


@pytest.mark.django_db
@pytest.mark.parametrize(
    "output_kind",
    [
        "invalid_utf8",
        "directory",
        "missing",
        "oversized",
        "stat_error",
        "read_error",
        "symlink",
        "valid",
    ],
)
def test_render_json_resume_theme_output_contract(
    client, user, tmp_path, settings, monkeypatch, output_kind
):
    settings.DJANGO_RESUME_JSON_RESUME_THEME_DIR = tmp_path / "themes"
    settings.DJANGO_RESUME_JSON_RESUME_RENDER_MAX_BYTES = 64
    target = json_resume_themes.cache_dir()
    resumed_bin = target / "node_modules" / ".bin" / "resumed"
    resumed_bin.parent.mkdir(parents=True)
    resumed_bin.write_text("fake renderer", encoding="utf-8")
    user.save()
    resume = Resume.objects.create(
        name="Jane",
        slug="output-contract",
        owner=user,
        integration_data={
            "json_resume": {"theme": {"package": "jsonresume-theme-even"}}
        },
    )
    IdentityPlugin().data.set_data(resume, {"name": "Jane Doe"})
    resume.save()
    client.force_login(user)
    output_paths = []
    faults = []
    original_lstat = Path.lstat
    original_stat = Path.stat

    def fake_run(command, *, cwd, timeout, file_size_limit):
        output = Path(command[command.index("--output") + 1])
        output_paths.append(output)
        assert output.parent.stat().st_mode & 0o777 == 0o700
        if output_kind == "directory":
            output.mkdir()
        elif output_kind == "symlink":
            linked_html = output.parent / "linked.html"
            linked_html.write_text("<html>Jane</html>", encoding="utf-8")
            output.symlink_to(linked_html)
        elif output_kind != "missing":
            content = b"\xff" if output_kind == "invalid_utf8" else b"<html>Jane</html>"
            if output_kind == "oversized":
                content = b"x" * 65
            output.write_bytes(content)
        return subprocess.CompletedProcess(command, 0, "", "")

    def failing_lstat(path, *args, **kwargs):
        if path in output_paths:
            faults.append("stat")
            raise OSError("private renderer path and content")
        return original_lstat(path, *args, **kwargs)

    def failing_stat(path, *args, **kwargs):
        if path in output_paths:
            faults.append("stat")
            raise OSError("private renderer path and content")
        return original_stat(path, *args, **kwargs)

    def failing_read(descriptor, size):
        faults.append("read")
        raise PermissionError("private renderer path and content")

    monkeypatch.setattr(theme_process, "run_process", fake_run)
    if output_kind == "stat_error":
        monkeypatch.setattr(Path, "lstat", failing_lstat)
        monkeypatch.setattr(Path, "stat", failing_stat)
    if output_kind == "read_error":
        monkeypatch.setattr(os, "read", failing_read)

    response = client.get(
        reverse("django_resume:json-resume-rendered", kwargs={"slug": resume.slug})
    )

    assert len(output_paths) == 1
    assert not output_paths[0].parent.exists()
    if output_kind == "valid":
        assert response.status_code == 200
        assert response.content == b"<html>Jane</html>"
        assert (
            response.headers["Cache-Control"]
            == "private, no-store, max-age=0, no-cache, must-revalidate"
        )
        assert "default-src 'none'" in response.headers["Content-Security-Policy"]
        assert response.headers["X-Frame-Options"] == "SAMEORIGIN"
    else:
        assert response.status_code == 422
        assert response.headers["Content-Type"] == "text/plain; charset=utf-8"
        expected_messages = {
            "invalid_utf8": "Theme render output could not be read as UTF-8 HTML",
            "directory": "Theme render output must be a regular file",
            "symlink": "Theme render output must be a regular file",
            "missing": "Theme render did not write an HTML output file",
            "oversized": "Theme render output exceeds maximum size of 64 bytes",
            "stat_error": "Theme render output could not be read as UTF-8 HTML",
            "read_error": "Theme render output could not be read as UTF-8 HTML",
        }
        assert response.content.decode() == expected_messages[output_kind]
        assert len(response.content) < 200
        assert b"private renderer" not in response.content
        assert str(output_paths[0]).encode() not in response.content
        assert b"Jane" not in response.content
    if output_kind in {"stat_error", "read_error"}:
        assert faults == ["stat" if output_kind == "stat_error" else "read"]


@pytest.mark.django_db
def test_render_json_resume_theme_view_can_allow_theme_scripts(
    client, user, settings, monkeypatch
):
    settings.DJANGO_RESUME_JSON_RESUME_ALLOW_THEME_SCRIPTS = True
    user.save()
    resume = Resume.objects.create(
        name="Jane", slug="jane-render-theme-scripts", owner=user
    )
    client.force_login(user)

    monkeypatch.setattr(
        "django_resume.views.render_selected_theme",
        lambda resume: RenderedTheme(
            html='<html><body><script type="module">customElements</script></body></html>',
            theme_name="jsonresume-theme-even",
            notes=(),
        ),
    )

    response = client.get(
        reverse("django_resume:json-resume-rendered", kwargs={"slug": resume.slug})
    )

    assert response.status_code == 200
    csp = response.headers["Content-Security-Policy"]
    assert "style-src 'unsafe-inline' https://fonts.googleapis.com" in csp
    assert "script-src 'unsafe-inline';" in csp
    script_src = csp.split("script-src", 1)[1].split(";", 1)[0]
    assert "'self'" not in script_src
    assert "https:" not in script_src


@pytest.mark.django_db
def test_preview_json_resume_catalog_theme_can_allow_theme_scripts(
    client, user, settings, monkeypatch
):
    settings.DJANGO_RESUME_JSON_RESUME_ALLOW_THEME_SCRIPTS = True
    settings.DJANGO_RESUME_JSON_RESUME_ALLOW_CATALOG_THEME_INSTALL = True
    user.save()
    resume = Resume.objects.create(
        name="Jane", slug="jane-preview-theme-scripts", owner=user
    )
    client.force_login(user)

    monkeypatch.setattr(
        "django_resume.views.install_catalog_theme", lambda key: catalog_theme(key)
    )
    monkeypatch.setattr(
        "django_resume.views.render_catalog_theme",
        lambda resume, key: RenderedTheme(
            html="<html><body>preview with scripts</body></html>",
            theme_name="jsonresume-theme-even",
            notes=(),
        ),
    )

    response = client.post(
        reverse(
            "django_resume:json-resume-theme-preview",
            kwargs={"slug": resume.slug, "key": "even"},
        )
    )

    assert response.status_code == 200
    csp = response.headers["Content-Security-Policy"]
    assert "style-src 'unsafe-inline' https://fonts.googleapis.com" in csp
    assert "script-src 'unsafe-inline';" in csp
    script_src = csp.split("script-src", 1)[1].split(";", 1)[0]
    assert "'self'" not in script_src
    assert "https:" not in script_src


@pytest.mark.django_db
def test_import_json_resume_command_creates_resume(tmp_path, user):
    user.save()
    path = tmp_path / "resume.json"
    path.write_text(
        json.dumps({"basics": {"name": "CLI Jane", "email": "jane@example.com"}}),
        encoding="utf-8",
    )
    stdout, stderr = StringIO(), StringIO()

    call_command(
        "import_json_resume",
        str(path),
        "--owner",
        user.username,
        "--slug",
        "cli-jane",
        stdout=stdout,
        stderr=stderr,
    )

    assert Resume.objects.get(slug="cli-jane").name == "CLI Jane"
    assert "Imported" in stdout.getvalue()
    assert "Mapped plugins" in stderr.getvalue()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "fault",
    [
        "stderr-write",
        "stderr-missing",
        "stdout-write",
        "stdout-flush",
        "stdout-missing",
    ],
)
def test_import_json_resume_command_reports_creation_after_output_failure(
    tmp_path, user, monkeypatch, fault
):
    user.save()
    path = tmp_path / "resume.json"
    path.write_text('{"basics": {"name": "Synthetic Resume"}}', encoding="utf-8")
    slug = "synthetic-output-fault"
    stdout, stderr = StringIO(), StringIO()

    def broken_pipe(*args):
        raise BrokenPipeError("synthetic output failure")

    streams = {"stdout": stdout, "stderr": stderr}
    stream, operation = fault.split("-")
    if operation == "missing":
        monkeypatch.setattr(f"sys.{stream}", None)
        del streams[stream]
    else:
        monkeypatch.setattr(streams[stream], operation, broken_pipe)

    def run():
        call_command(
            "import_json_resume", str(path), owner=user.username, slug=slug, **streams
        )

    if stream == "stderr":
        run()
        assert f"as resume {slug!r}" in stdout.getvalue()
    else:
        with pytest.raises(CommandError, match=f"Resume {slug!r} was created.*receipt"):
            run()
    assert Resume.objects.get(slug=slug).name == "Synthetic Resume"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "mode", ["atomic", "manual-open", "manual-fresh", "manual-atomic"]
)
def test_import_receipt_failure_inside_caller_transaction_is_not_settled(
    tmp_path, user, monkeypatch, mode
):
    user.save()
    path = tmp_path / "resume.json"
    path.write_text('{"basics": {"name": "Synthetic Resume"}}', encoding="utf-8")
    slug = "synthetic-outer-transaction"
    stdout = StringIO()

    def broken_pipe(*args):
        raise BrokenPipeError("synthetic output failure")

    monkeypatch.setattr(stdout, "write", broken_pipe)

    def run():
        call_command(
            "import_json_resume",
            str(path),
            owner=user.username,
            slug=slug,
            stdout=stdout,
            stderr=StringIO(),
        )

    if mode == "atomic":
        with pytest.raises(CommandError, match="open outer transaction.*commits"):
            with transaction.atomic():
                run()
        assert not Resume.objects.filter(slug=slug).exists()
        return

    transaction.set_autocommit(False)
    try:
        if mode == "manual-open":
            # A prior write opens the caller's transaction (SQLite does so on DML).
            user.save()
        with pytest.raises(
            CommandError, match="autocommit disabled.*check whether.*committed"
        ):
            if mode == "manual-atomic":
                with transaction.atomic():
                    run()
            else:
                run()
    finally:
        transaction.rollback()
        transaction.set_autocommit(True)
    survived = Resume.objects.filter(slug=slug).exists()
    if mode == "manual-open":
        assert not survived
    elif mode == "manual-fresh" and connection.vendor == "sqlite":
        # SQLite commits the importer's savepoint when no transaction was open.
        assert survived


@pytest.mark.django_db
def test_import_json_resume_command_errors_on_unknown_owner(tmp_path):
    path = tmp_path / "resume.json"
    path.write_text(json.dumps({"basics": {"name": "Jane"}}), encoding="utf-8")
    with pytest.raises(CommandError):
        call_command(
            "import_json_resume",
            str(path),
            "--owner",
            "missing",
            "--slug",
            "jane",
        )


@pytest.mark.django_db
def test_import_json_resume_command_errors_on_missing_file(user):
    user.save()
    with pytest.raises(CommandError, match="Could not read"):
        call_command(
            "import_json_resume",
            "/tmp/does-not-exist-json-resume.json",
            "--owner",
            user.username,
            "--slug",
            "missing-file",
        )


@pytest.mark.django_db
def test_import_json_resume_command_errors_on_invalid_slug(tmp_path, user):
    user.save()
    path = tmp_path / "resume.json"
    path.write_text(json.dumps({"basics": {"name": "Jane"}}), encoding="utf-8")

    with pytest.raises(CommandError, match="Invalid resume slug"):
        call_command(
            "import_json_resume",
            str(path),
            "--owner",
            user.username,
            "--slug",
            "bad slug",
        )


@pytest.mark.django_db
def test_import_json_resume_command_errors_on_overlong_name(tmp_path, user):
    user.save()
    path = tmp_path / "resume.json"
    path.write_text(
        json.dumps({"basics": {"name": "J" * 256}}),
        encoding="utf-8",
    )

    with pytest.raises(CommandError, match="Resume name exceeds maximum length"):
        call_command(
            "import_json_resume",
            str(path),
            "--owner",
            user.username,
            "--slug",
            "overlong-name",
        )


def test_load_document_rejects_duplicate_keys(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text('{"basics": {"name": "Jane", "name": "Janet"}}', encoding="utf-8")
    with pytest.raises(JsonResumeImportError, match="Duplicate JSON object key"):
        load_document(path)


def test_load_document_rejects_missing_file():
    with pytest.raises(JsonResumeImportError, match="Could not read"):
        load_document("/tmp/does-not-exist-json-resume.json")


def test_load_document_rejects_directory(tmp_path):
    with pytest.raises(JsonResumeImportError, match="Could not read"):
        load_document(tmp_path)


def test_load_document_rejects_unreadable_file(tmp_path):
    path = tmp_path / "unreadable.json"
    path.write_text("{}", encoding="utf-8")
    path.chmod(0)
    try:
        with pytest.raises(JsonResumeImportError, match="Could not read"):
            load_document(path)
    finally:
        path.chmod(0o600)


def test_load_document_rejects_oversize_file(tmp_path):
    path = tmp_path / "oversize.json"
    path.write_text(" " * (MAX_INPUT_BYTES + 1), encoding="utf-8")
    with pytest.raises(JsonResumeImportError, match="Input exceeds maximum size"):
        load_document(path)


def test_load_document_rejects_invalid_json(tmp_path):
    path = tmp_path / "invalid.json"
    path.write_text('{"basics": ', encoding="utf-8")
    with pytest.raises(JsonResumeImportError, match="Invalid JSON"):
        load_document(path)


def test_load_document_bytes_rejects_duplicate_keys():
    with pytest.raises(JsonResumeImportError, match="Duplicate JSON object key"):
        load_document_bytes(b'{"basics": {"name": "Jane", "name": "Janet"}}')


def test_load_document_bytes_rejects_oversize_input():
    with pytest.raises(JsonResumeImportError, match="Input exceeds maximum size"):
        load_document_bytes(b" " * (MAX_INPUT_BYTES + 1))


def test_load_document_url_rejects_non_http_url():
    with pytest.raises(JsonResumeImportError, match="must use http or https") as exc:
        load_document_url("file:///tmp/resume.json")
    assert exc.value.field == "source_url"


def test_load_document_url_rejects_invalid_port():
    with pytest.raises(
        JsonResumeImportError, match="Invalid JSON Resume URL authority"
    ):
        load_document_url("https://example.com:99999/resume.json")


def test_load_document_url_rejects_localhost():
    with pytest.raises(JsonResumeImportError, match="must resolve to a public address"):
        load_document_url("http://localhost/resume.json")


def test_import_url_address_check_rejects_ipv4_mapped_private_addresses():
    assert not json_resume_url_fetch._is_public_address("::ffff:127.0.0.1")
    assert not json_resume_url_fetch._is_public_address("::ffff:169.254.169.254")
    assert json_resume_url_fetch._is_public_address("::ffff:8.8.8.8")


def test_load_document_url_does_not_read_redirect_response_body(monkeypatch):
    class FakeResponse:
        def __init__(self, status, *, location=None, body=b""):
            self.status = status
            self._location = location
            self._body = body
            self.headers = {}

        def getheader(self, name):
            if name == "Location":
                return self._location
            return None

        def close(self):
            pass

        def read1(self, amount):
            if self.status in {301, 302, 303, 307, 308}:
                raise AssertionError("redirect response body should not be read")
            result, self._body = self._body[:amount], self._body[amount:]
            return result

    class FakeConnection:
        sock = None

        def connect(self):
            pass

        def __init__(self, response):
            self.response = response

        def request(self, *args, **kwargs):
            pass

        def getresponse(self):
            return self.response

        def close(self):
            pass

    def validate(url):
        return json_resume_url_fetch._ResolvedImportURL(
            url=url,
            scheme="https",
            hostname="example.com",
            port=443,
            address="93.184.216.34",
            request_target="/resume.json",
            host_header="example.com",
        )

    connections = iter(
        [
            FakeConnection(
                FakeResponse(
                    302,
                    location="https://example.com/redirected-resume.json",
                )
            ),
            FakeConnection(
                FakeResponse(200, body=b'{"basics": {"name": "Redirect Jane"}}')
            ),
        ]
    )
    monkeypatch.setattr(json_resume_url_fetch, "_validate_import_url", validate)
    monkeypatch.setattr(
        json_resume_url_fetch,
        "_connection_for_url",
        lambda _url: next(connections),
    )

    document = load_document_url("https://example.com/resume.json")

    assert document["basics"]["name"] == "Redirect Jane"


def test_load_document_url_wraps_malformed_http_response(monkeypatch):
    class BadConnection:
        sock = None

        def connect(self):
            pass

        def request(self, *args, **kwargs):
            pass

        def getresponse(self):
            raise http.client.BadStatusLine("not http")

        def close(self):
            pass

    def validate(url):
        return json_resume_url_fetch._ResolvedImportURL(
            url=url,
            scheme="https",
            hostname="example.com",
            port=443,
            address="93.184.216.34",
            request_target="/resume.json",
            host_header="example.com",
        )

    monkeypatch.setattr(json_resume_url_fetch, "_validate_import_url", validate)
    monkeypatch.setattr(
        json_resume_url_fetch,
        "_connection_for_url",
        lambda _url: BadConnection(),
    )

    with pytest.raises(
        JsonResumeImportError, match="Could not read JSON Resume URL"
    ) as exc:
        load_document_url("https://example.com/resume.json")
    assert exc.value.field == "source_url"


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e400", "-1e400"])
@pytest.mark.parametrize("source", ["file", "bytes"])
def test_json_resume_loader_rejects_nonfinite_numbers(tmp_path, number, source):
    payload = (
        '{"basics":{"name":"Synthetic"},"meta":{"vendor":{"score":' + number + "}}}"
    ).encode()
    with pytest.raises(JsonResumeImportError, match="Non-finite JSON number"):
        if source == "bytes":
            load_document_bytes(payload)
        else:
            path = tmp_path / "synthetic.json"
            path.write_bytes(payload)
            load_document(path)


@pytest.mark.django_db
def test_import_command_rejects_nonfinite_json_before_creating_resume(tmp_path, user):
    user.save()
    path = tmp_path / "synthetic.json"
    path.write_text('{"basics":{"name":"Synthetic"},"meta":{"vendor":{"score":NaN}}}')
    before = Resume.objects.count()
    with pytest.raises(CommandError, match="Non-finite JSON number"):
        call_command(
            "import_json_resume", str(path), owner=user.username, slug="nonfinite-input"
        )
    assert Resume.objects.count() == before


def test_json_resume_loader_preserves_finite_numbers_and_literal_strings():
    document = load_document_bytes(
        b'{"meta":{"zero":0,"fraction":1.25,"exponent":1e100,"label":"NaN","infinity":"Infinity"}}'
    )
    assert document["meta"] == {
        "zero": 0,
        "fraction": 1.25,
        "exponent": 1e100,
        "label": "NaN",
        "infinity": "Infinity",
    }
