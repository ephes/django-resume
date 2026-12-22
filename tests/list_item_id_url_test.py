"""Stored list items stay editable whatever characters their ID holds."""

import pytest
from django.urls import resolve

from django_resume.plugins import plugin_registry
from tests.plugin_stale_edit_test import editor_resume as _editor_resume

editor_resume = _editor_resume

ITEM_IDS = ["2024/acme", "/", "a//b/", "100%2Fdone", "50%", "a?b#c", "ü b", "a\nb"]


def store_item(resume, item_id):
    resume.plugin_data["education"] = {
        "items": [{"id": item_id, "school_name": "Invented school", "position": 0}]
    }
    resume.save()


@pytest.mark.django_db
@pytest.mark.parametrize("item_id", ITEM_IDS)
def test_editor_pages_open_and_items_can_be_edited_and_deleted_inline(
    client, editor_resume, item_id
):
    store_item(editor_resume, item_id)

    page = client.get(f"/resume/{editor_resume.slug}/cv/?edit=true")
    assert page.status_code == 200
    (entry,) = page.context["education"]["ordered_entries"]
    form_response = client.get(entry["edit_url"])
    assert form_response.status_code == 200
    assert form_response.context["form"].initial["school_name"] == "Invented school"

    assert client.delete(entry["delete_url"]).status_code == 200
    editor_resume.refresh_from_db()
    assert editor_resume.plugin_data["education"]["items"] == []


@pytest.mark.django_db
@pytest.mark.parametrize("item_id", ITEM_IDS)
def test_admin_page_opens_and_items_can_be_deleted(client, editor_resume, item_id):
    store_item(editor_resume, item_id)
    admin = plugin_registry.get_plugin("education").admin

    page = client.get(admin.get_change_url(editor_resume.pk))
    assert page.status_code == 200
    (form,) = page.context["item_forms"]

    assert client.delete(form.delete_url).status_code == 200
    editor_resume.refresh_from_db()
    assert editor_resume.plugin_data["education"]["items"] == []


def test_urls_of_ordinary_item_ids_are_unchanged():
    inline = plugin_registry.get_plugin("education").inline
    item_id = "5b1c1d0e-0f5a-4c55-9d53-8d6a2f1f4a11"
    url = inline.get_edit_item_url(1, item_id)
    assert url.endswith(f"/1/plugin/education/edit/item/{item_id}")
    assert resolve(url).kwargs["item_id"] == item_id
