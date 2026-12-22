"""CV access tokens stay with the resume they were created for."""

import json
from copy import deepcopy

import pytest
from django.urls import reverse
from django.utils import timezone

from django_resume.formats.json_resume.export import export_resume
from django_resume.formats.json_resume.importer import import_resume_document
from django_resume.models import Resume


SECRET = "synthetic-access-token"


def token_data(*, required=True):
    return {
        "flat": {"token_required": required},
        "items": [
            {
                "id": "link",
                "token": SECRET,
                "receiver": "Example Corp",
                "created": timezone.now().isoformat(),
            }
        ],
    }


def document_with_tokens(**kwargs):
    """A document as exported by versions that still wrote the tokens."""
    return {
        "basics": {"name": "Synthetic"},
        "meta": {
            "django_resume": {
                "version": 1,
                "plugin_data": {
                    "identity": {"name": "Synthetic"},
                    "token": token_data(**kwargs),
                },
            }
        },
    }


def get_cv(client, resume):
    url = reverse("django_resume:cv", kwargs={"slug": resume.slug})
    return client.get(url, {"token": SECRET})


@pytest.mark.django_db
def test_link_of_the_original_does_not_open_the_imported_copy(client, user):
    user.save()
    document = document_with_tokens()
    source = deepcopy(document)

    result = import_resume_document(document, owner=user, slug="copy")

    copy = Resume.objects.get(slug="copy")
    assert get_cv(client, copy).status_code == 403
    assert copy.plugin_data["identity"] == {"name": "Synthetic"}
    assert copy.plugin_data["token"] == {"flat": {"token_required": True}, "items": []}
    assert SECRET not in json.dumps([copy.plugin_data, copy.integration_data])
    assert any("tokens are not imported" in note for note in result.report.notes)
    assert document == source


@pytest.mark.django_db
def test_imported_copy_of_a_public_cv_stays_public(client, user):
    user.save()
    import_resume_document(
        document_with_tokens(required=False), owner=user, slug="copy"
    )
    assert get_cv(client, Resume.objects.get(slug="copy")).status_code == 200


@pytest.mark.django_db
def test_export_leaves_out_tokens_and_keeps_the_stored_ones(client, user):
    user.save()
    original = Resume.objects.create(
        name="Synthetic",
        slug="original",
        owner=user,
        plugin_data={"token": token_data()},
    )

    exported = export_resume(original)

    assert SECRET not in json.dumps(exported.document)
    assert exported.document["meta"]["django_resume"]["plugin_data"]["token"] == {
        "flat": {"token_required": True},
        "items": [],
    }
    assert "CV access tokens are not exported" in exported.report.notes
    original.refresh_from_db()
    assert original.plugin_data["token"]["items"][0]["token"] == SECRET
    assert get_cv(client, original).status_code == 200


@pytest.mark.django_db
def test_export_leaves_out_tokens_of_a_source_document_stored_earlier(user):
    user.save()
    import_resume_document(document_with_tokens(), owner=user, slug="earlier")
    resume = Resume.objects.get(slug="earlier")
    # Earlier versions stored the tokens in all three places.
    resume.plugin_data["token"] = token_data()
    state = resume.integration_data["json_resume"]
    state["source_plugin_data"] = deepcopy(resume.plugin_data)
    state["source_document"] = document_with_tokens()
    resume.save()

    exported = export_resume(resume)

    assert any("re-exported unchanged source" in note for note in exported.report.notes)
    assert SECRET not in json.dumps(exported.document)
