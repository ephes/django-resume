"""Replaced and removed images are deleted once nothing uses them any more."""

import pytest
from django import forms
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction

from django_resume.images import delete_unused_images
from django_resume.models import Resume
from django_resume.plugins import plugin_registry

from .conftest import png_bytes
from .editor_helpers import post_current_editor
from .images_test import LogoListPlugin, stored_uploads

# Deletion runs after the commit and looks for uses in every database.
pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "other"])

OLD = "uploads/0123456789ab4def8123456789abcdef.png"
SURFACES = [
    ("identity", "avatar_img", "clear_avatar", "admin"),
    ("identity", "avatar_img", "clear_avatar", "inline"),
    ("permission_denied", "avatar_img", "clear_avatar", "admin"),
    ("permission_denied", "avatar_img", "clear_avatar", "inline"),
    ("cover", "avatar_img", "clear_avatar", "admin"),
    ("cover", "avatar_img", "clear_avatar", "inline"),
    ("cover", "signature_img", "clear_signature", "admin"),
    ("cover", "signature_img", "clear_signature", "inline"),
]
POSTED = {
    "name": "Synthetic",
    "title": "Title",
    "sub_title": "Sub-title",
    "email": "synthetic@example.com",
    "text": "Text",
    "avatar_alt": "Photo",
}


def plugin_data(plugin: str, field: str, filename: str) -> dict:
    data = {"name": "Synthetic", field: filename}
    return {plugin: {"flat": data, "items": []} if plugin == "cover" else data}


def stored_name(resume: Resume, plugin: str, field: str) -> str | None:
    resume.refresh_from_db()
    data = resume.plugin_data[plugin]
    return (data["flat"] if plugin == "cover" else data).get(field)


def post_url(resume: Resume, plugin_name: str, surface: str) -> str:
    editor = getattr(plugin_registry.get_plugin(plugin_name), surface)
    method = {
        ("cover", "admin"): "get_change_flat_post_url",
        ("cover", "inline"): "get_edit_flat_post_url",
    }.get((plugin_name, surface)) or {
        "admin": "get_change_post_url",
        "inline": "get_post_url",
    }[surface]
    return getattr(editor, method)(resume.pk)


@pytest.fixture
def owned_resume(resume, client, in_memory_storage, settings):
    settings.DJANGO_RESUME_DELETE_REPLACED_IMAGES = True
    resume.owner.is_staff = True
    resume.owner.is_superuser = True
    resume.owner.save()
    default_storage.save(OLD, ContentFile(png_bytes(3, 3)))
    resume.plugin_data = plugin_data("identity", "avatar_img", OLD)
    resume.save()
    client.force_login(resume.owner)
    return resume


def remove_avatar(client, resume, **extra):
    url = post_url(resume, "identity", "inline")
    return post_current_editor(client, url, {**POSTED, "clear_avatar": "on", **extra})


@pytest.mark.parametrize("plugin, field, clear, surface", SURFACES)
@pytest.mark.parametrize("change", ["remove", "replace", "keep"])
def test_old_image_is_deleted_after_the_save(
    client, owned_resume, plugin, field, clear, surface, change
):
    owned_resume.plugin_data = plugin_data(plugin, field, OLD)
    owned_resume.save()
    data = dict(POSTED)
    if change == "remove":
        data[clear] = "on"
    elif change == "replace":
        data[field] = SimpleUploadedFile("new.png", png_bytes(2, 2))

    response = post_current_editor(
        client, post_url(owned_resume, plugin, surface), data
    )

    assert response.status_code == 200
    current = stored_name(owned_resume, plugin, field)
    if change == "keep":
        assert current == OLD
    elif change == "remove":
        assert not current
    else:
        assert current and current != OLD
    assert stored_uploads() == ([current.split("/")[1]] if current else [])


@pytest.mark.parametrize("database", ["default", "other"])
@pytest.mark.parametrize(
    "data",
    [
        {"plugin_data": plugin_data("cover", "signature_img", OLD)},
        {"plugin_data": {"about": {"text": f"![me](/media/{OLD})"}}},
        {"integration_data": {"json_resume": {"source_plugin_data": {"x": [OLD]}}}},
    ],
)
def test_image_used_by_another_resume_is_kept(
    client, owned_resume, django_user_model, database, data
):
    owner = django_user_model.objects.using(database).create(username="someone")
    other = Resume(name="Other", slug="other", owner=owner, **data)
    other.save(using=database)

    remove_avatar(client, owned_resume)

    assert not stored_name(owned_resume, "identity", "avatar_img")
    assert default_storage.exists(OLD)


def test_image_in_a_database_without_migrations_is_kept(
    client, owned_resume, django_user_model, settings
):
    class NoMigrations:
        def allow_migrate(self, db, app_label, **hints):
            return db == "default"

    owner = django_user_model.objects.using("other").create(username="someone")
    data = plugin_data("identity", "avatar_img", OLD)
    Resume(name="Other", slug="other", owner=owner, plugin_data=data).save(
        using="other"
    )
    settings.DATABASE_ROUTERS = [NoMigrations()]

    remove_avatar(client, owned_resume)

    assert default_storage.exists(OLD)


@pytest.mark.parametrize("manual", [False, True])
def test_image_is_kept_if_another_database_has_an_open_transaction(
    client, owned_resume, django_user_model, manual
):
    owner = django_user_model.objects.using("other").create(username="someone")
    data = plugin_data("identity", "avatar_img", OLD)
    other = Resume(name="Other", slug="other", owner=owner, plugin_data=data)
    other.save(using="other")

    if manual:
        transaction.set_autocommit(False, using="other")
        try:
            Resume.objects.using("other").update(plugin_data={})
            remove_avatar(client, owned_resume)
        finally:
            transaction.rollback(using="other")
            transaction.set_autocommit(True, using="other")
    else:
        with transaction.atomic(using="other"):
            Resume.objects.using("other").update(plugin_data={})
            remove_avatar(client, owned_resume)
            transaction.set_rollback(True, using="other")

    other.refresh_from_db()
    assert other.plugin_data == data
    assert default_storage.exists(OLD)


def test_image_used_elsewhere_in_the_same_resume_is_kept_until_the_last_use(
    client, owned_resume
):
    owned_resume.plugin_data |= plugin_data("cover", "avatar_img", OLD)
    owned_resume.save()

    remove_avatar(client, owned_resume)
    assert default_storage.exists(OLD)

    post_current_editor(
        client,
        post_url(owned_resume, "cover", "inline"),
        {**POSTED, "clear_avatar": "on"},
    )
    assert not default_storage.exists(OLD)


@pytest.mark.parametrize(
    "filename",
    [
        "uploads/photo.png",
        f"uploads/{'a' * 32}.png",
        "documents/synthetic.pdf",
        OLD + ".bak",
    ],
)
def test_file_with_a_foreign_name_is_never_deleted(client, owned_resume, filename):
    # A host template or an import can name any file in the storage.
    default_storage.save(filename, ContentFile(b"synthetic"))
    owned_resume.plugin_data = plugin_data("identity", "avatar_img", filename)
    owned_resume.save()

    remove_avatar(client, owned_resume)

    assert not stored_name(owned_resume, "identity", "avatar_img")
    assert default_storage.exists(filename)


@pytest.mark.parametrize("value", [None, False, 1, "True"])
def test_files_are_kept_unless_deletion_is_enabled(
    client, owned_resume, settings, value
):
    # Another deployment with its own database may use the same storage.
    if value is None:
        del settings.DJANGO_RESUME_DELETE_REPLACED_IMAGES
    else:
        settings.DJANGO_RESUME_DELETE_REPLACED_IMAGES = value

    remove_avatar(client, owned_resume)

    assert not stored_name(owned_resume, "identity", "avatar_img")
    assert default_storage.exists(OLD)


def test_failed_save_keeps_the_old_image(client, owned_resume, monkeypatch):
    def fail_save(self, *args, **kwargs):
        raise OSError("database unavailable")

    monkeypatch.setattr(Resume, "save", fail_save)
    with pytest.raises(OSError, match="database unavailable"):
        remove_avatar(client, owned_resume)

    assert default_storage.exists(OLD)


def test_rejected_form_keeps_the_old_image(client, owned_resume):
    remove_avatar(client, owned_resume, name="")

    assert stored_name(owned_resume, "identity", "avatar_img") == OLD
    assert default_storage.exists(OLD)


def test_image_is_kept_until_the_outer_transaction_commits(client, owned_resume):
    with pytest.raises(RuntimeError, match="rolled back"):
        with transaction.atomic():
            remove_avatar(client, owned_resume)
            assert default_storage.exists(OLD)
            raise RuntimeError("rolled back")

    assert stored_name(owned_resume, "identity", "avatar_img") == OLD
    assert default_storage.exists(OLD)


def test_storage_failure_is_logged_and_does_not_fail_the_save(
    client, owned_resume, monkeypatch, caplog
):
    def fail_delete(name):
        raise PermissionError("synthetic-delete-secret")

    monkeypatch.setattr(default_storage, "delete", fail_delete)

    assert remove_avatar(client, owned_resume).status_code == 200

    assert not stored_name(owned_resume, "identity", "avatar_img")
    (record,) = [r for r in caplog.records if r.name == "django_resume.images"]
    assert "PermissionError" in record.message
    assert "synthetic-delete-secret" not in record.message
    assert OLD not in record.message


def test_image_is_kept_if_its_uses_cannot_be_checked(owned_resume, monkeypatch, caplog):
    owned_resume.delete()

    def fail(*args, **kwargs):
        raise OSError("database unavailable")

    monkeypatch.setattr("django_resume.images._is_used_by_a_resume", fail)
    delete_unused_images([OLD])

    assert default_storage.exists(OLD)
    assert "OSError" in caplog.text


@pytest.mark.parametrize("surface", ["admin", "inline"])
def test_replaced_item_image_is_deleted(owned_resume, surface):
    editor = getattr(LogoListPlugin(), surface)
    owned_resume.plugin_data = {"logo_list": {"items": [{"id": "1", "logo": OLD}]}}
    owned_resume.save()

    class Request:
        user = owned_resume.owner

    with editor.locked_form_save(Request(), owned_resume.pk) as (resume, saving):
        form = editor.form_classes["item"](
            {"id": "1", "name": "Synthetic", "clear_logo": "on"},
            initial=editor.data.get_item_by_id(resume, "1"),
            resume=resume,
            existing_items=[],
        )
        assert isinstance(form, forms.Form)
        saving.append(form)
        assert form.is_valid(), form.errors
        editor.save_item(resume, form)
        assert default_storage.exists(OLD)

    assert not default_storage.exists(OLD)
