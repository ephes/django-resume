import html
import re
from datetime import timedelta

from tests.editor_helpers import post_current_editor

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.test import override_settings
from django.utils import timezone

from django_resume.plugins.tokens import (
    TOKEN_ALPHABET,
    TokenPlugin,
    generate_random_string,
    get_token_ttl,
)


def test_generate_random_string_has_requested_length_and_uses_expected_charset():
    generated = generate_random_string(10)

    assert len(generated) == 10
    assert all(character in TOKEN_ALPHABET for character in generated)


@pytest.mark.django_db
def test_tokens_check_permissions_request_authenticated(resume, rf):
    # Given a request by the resume owner
    resume.owner.save()
    resume.save()
    request = rf.get("/")
    request.user = resume.owner

    # When we call the check_permissions method
    permitted_if_none = TokenPlugin.check_permissions(
        request, {"flat": {"token_required": True}}, resume
    )

    # Then the method should return None
    assert permitted_if_none is None


def test_tokens_check_permissions_rejects_missing_token(rf):
    request = rf.get("/")
    request.user = AnonymousUser()

    with pytest.raises(PermissionDenied, match="Token required to access this page."):
        TokenPlugin.check_permissions(request, {"flat": {"token_required": True}})


def test_tokens_check_permissions_rejects_invalid_token(rf):
    request = rf.get("/", {"token": "wrong-token"})
    request.user = AnonymousUser()

    with pytest.raises(PermissionDenied, match="Invalid token."):
        TokenPlugin.check_permissions(
            request,
            {
                "flat": {"token_required": True},
                "items": [{"token": "expected-token"}],
            },
        )


def test_tokens_check_permissions_accepts_valid_token_for_anonymous_user(rf):
    request = rf.get("/", {"token": "expected-token"})
    request.user = AnonymousUser()

    permitted_if_none = TokenPlugin.check_permissions(
        request,
        {
            "flat": {"token_required": True},
            "items": [{"token": "expected-token"}],
        },
    )

    assert permitted_if_none is None


@override_settings(DJANGO_RESUME_TOKEN_TTL=timedelta(seconds=1))
def test_tokens_check_permissions_accepts_legacy_token_without_created(rf):
    request = rf.get("/", {"token": "legacy-token"})
    request.user = AnonymousUser()

    permitted_if_none = TokenPlugin.check_permissions(
        request,
        {
            "flat": {"token_required": True},
            "items": [{"token": "legacy-token"}],
        },
    )

    assert permitted_if_none is None


def test_tokens_check_permissions_skips_token_when_not_required(rf):
    request = rf.get("/")
    request.user = AnonymousUser()

    permitted_if_none = TokenPlugin.check_permissions(
        request, {"flat": {"token_required": False}}
    )

    assert permitted_if_none is None


@override_settings(DJANGO_RESUME_TOKEN_TTL=timedelta(minutes=5))
def test_tokens_check_permissions_rejects_expired_token(rf):
    request = rf.get("/", {"token": "expired-token"})
    request.user = AnonymousUser()
    expired_created = (timezone.now() - timedelta(minutes=6)).isoformat()

    with pytest.raises(PermissionDenied, match="Token expired."):
        TokenPlugin.check_permissions(
            request,
            {
                "flat": {"token_required": True},
                "items": [{"token": "expired-token", "created": expired_created}],
            },
        )


@override_settings(DJANGO_RESUME_TOKEN_TTL=timedelta(minutes=5))
def test_tokens_check_permissions_accepts_unexpired_token(rf):
    request = rf.get("/", {"token": "fresh-token"})
    request.user = AnonymousUser()
    fresh_created = (timezone.now() - timedelta(minutes=4)).isoformat()

    permitted_if_none = TokenPlugin.check_permissions(
        request,
        {
            "flat": {"token_required": True},
            "items": [{"token": "fresh-token", "created": fresh_created}],
        },
    )

    assert permitted_if_none is None


@override_settings(DJANGO_RESUME_TOKEN_TTL=None)
def test_tokens_check_permissions_accepts_expired_token_when_ttl_disabled(rf):
    request = rf.get("/", {"token": "non-expiring-token"})
    request.user = AnonymousUser()
    expired_created = (timezone.now() - timedelta(days=365)).isoformat()

    permitted_if_none = TokenPlugin.check_permissions(
        request,
        {
            "flat": {"token_required": True},
            "items": [{"token": "non-expiring-token", "created": expired_created}],
        },
    )

    assert permitted_if_none is None


@override_settings(DJANGO_RESUME_TOKEN_TTL="30d")
def test_get_token_ttl_rejects_invalid_setting_type():
    with pytest.raises(ImproperlyConfigured, match="DJANGO_RESUME_TOKEN_TTL"):
        get_token_ttl()


def test_tokens_check_permissions_ignores_malformed_items(rf):
    request = rf.get("/", {"token": "expected-token"})
    request.user = AnonymousUser()

    permitted_if_none = TokenPlugin.check_permissions(
        request,
        {
            "flat": {"token_required": True},
            "items": [42, None, {"receiver": "test"}, {"token": "expected-token"}],
        },
    )

    assert permitted_if_none is None


def test_tokens_check_permissions_rejects_non_ascii_token(rf):
    request = rf.get("/", {"token": "\u00e4"})
    request.user = AnonymousUser()

    with pytest.raises(PermissionDenied, match="Invalid token."):
        TokenPlugin.check_permissions(
            request,
            {
                "flat": {"token_required": True},
                "items": [{"token": "expected-token"}, {"token": "\u00f6"}],
            },
        )


def test_tokens_check_permissions_accepts_matching_non_ascii_stored_token(rf):
    request = rf.get("/", {"token": "t\u00f6ken"})
    request.user = AnonymousUser()

    permitted_if_none = TokenPlugin.check_permissions(
        request,
        {"flat": {"token_required": True}, "items": [{"token": "t\u00f6ken"}]},
    )

    assert permitted_if_none is None


@pytest.mark.django_db
def test_tokens_check_permissions_rejects_other_logged_in_user(
    resume, rf, django_user_model
):
    resume.owner.save()
    resume.save()
    other = django_user_model.objects.create_user(username="other", password="x")
    request = rf.get("/")
    request.user = other

    with pytest.raises(PermissionDenied, match="Token required to access this page."):
        TokenPlugin.check_permissions(
            request, {"flat": {"token_required": True}}, resume
        )


@pytest.mark.django_db
def test_tokens_check_permissions_without_resume_does_not_bypass_for_owner(resume, rf):
    # Legacy two-argument callers cannot identify the owner, so only staff
    # users skip the token check.
    resume.owner.save()
    resume.save()
    request = rf.get("/")
    request.user = resume.owner

    with pytest.raises(PermissionDenied):
        TokenPlugin.check_permissions(request, {"flat": {"token_required": True}})


@pytest.mark.django_db
@pytest.mark.parametrize("pass_resume", [True, False])
def test_tokens_check_permissions_staff_user_bypasses_token(
    resume, rf, django_user_model, pass_resume
):
    resume.owner.save()
    resume.save()
    staff = django_user_model.objects.create_user(
        username="staff", password="x", is_staff=True
    )
    request = rf.get("/")
    request.user = staff

    args = (resume,) if pass_resume else ()
    assert (
        TokenPlugin.check_permissions(
            request, {"flat": {"token_required": True}}, *args
        )
        is None
    )


@pytest.mark.django_db
@pytest.mark.parametrize("required", [True, False])
@pytest.mark.parametrize("theme", ["plain", "headwind", "editorial"])
def test_owner_edits_token_requirement(client, resume, required, theme):
    resume.owner.save()
    resume.plugin_data = {
        "theme": {"name": theme},
        "token": {
            "flat": {"token_required": not required},
            "items": [{"id": "existing"}],
        },
    }
    resume.save()
    assert resume.current_theme == theme
    client.force_login(resume.owner)
    plugin = TokenPlugin()
    edit_url = plugin.inline.get_edit_flat_url(resume.pk)
    form = client.get(edit_url)
    assert form.status_code == 200
    response = post_current_editor(
        client,
        plugin.inline.get_edit_flat_post_url(resume.pk),
        {"token_required": "on"} if required else {},
    )
    assert response.status_code == 200
    assert response.context["token"] == {
        "token_required": required,
        "edit_flat_url": edit_url,
    }
    assert f"Token required: {'Yes' if required else 'No'}" in response.content.decode()
    assert edit_url in response.content.decode()
    resume.refresh_from_db()
    assert plugin.data.get_data(resume)["flat"]["token_required"] is required
    assert plugin.data.get_data(resume)["items"] == [{"id": "existing"}]


@pytest.mark.django_db
def test_other_user_cannot_edit_token_requirement(client, resume, django_user_model):
    resume.owner.save()
    resume.save()
    other = django_user_model.objects.create_user(username="other-editor")
    client.force_login(other)
    response = post_current_editor(
        client, TokenPlugin().inline.get_edit_flat_post_url(resume.pk), {}
    )
    assert response.status_code == 403
    resume.refresh_from_db()
    assert resume.plugin_data == {}


@pytest.mark.django_db
def test_unstored_token_requirement_starts_checked(client, resume):
    resume.owner.save()
    resume.save()
    client.force_login(resume.owner)
    plugin = TokenPlugin()
    response = client.get(plugin.inline.get_edit_flat_url(resume.pk))
    assert response.status_code == 200
    assert response.context["form"]["token_required"].value() is True
    assert "checked" in str(response.context["form"]["token_required"])
    response = post_current_editor(
        client,
        plugin.inline.get_edit_flat_post_url(resume.pk),
        {"token_required": "on"},
    )
    assert response.status_code == 200
    resume.refresh_from_db()
    assert resume.plugin_data["token"]["flat"] == {"token_required": True}


@pytest.mark.django_db
def test_admin_unstored_token_requirement_starts_checked(client, resume):
    resume.owner.is_staff = True
    resume.owner.save()
    resume.save()
    client.force_login(resume.owner)
    response = client.get(TokenPlugin().admin.get_change_url(resume.pk))
    assert response.status_code == 200
    assert response.context["flat_form"]["token_required"].value() is True


def _hidden_values(content: str) -> dict[str, str]:
    values = {}
    for tag in re.findall(r"<input[^>]*>", content):
        attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', tag))
        if "name" in attrs:
            values[attrs["name"]] = html.unescape(attrs.get("value", ""))
    return values


@pytest.mark.django_db
def test_owner_creates_and_updates_token_in_admin(client, resume):
    """The link widget submits nothing, so the bound form renders it empty."""
    resume.owner.is_staff = True
    resume.owner.save()
    resume.save()
    client.force_login(resume.owner)
    admin = TokenPlugin().admin
    post_url = admin.get_change_item_post_url(resume.pk)

    add_form = client.get(admin.get_item_add_form_url(resume.pk)).content.decode()
    created = _hidden_values(add_form) | {"receiver": "Synthetic Receiver"}
    response = client.post(post_url, created)
    assert response.status_code == 200
    resume.refresh_from_db()
    [item] = resume.plugin_data["token"]["items"]
    assert (item["token"], item["receiver"]) == (
        created["token"],
        "Synthetic Receiver",
    )

    updated = _hidden_values(response.content.decode()) | {"receiver": "Renamed"}
    assert client.post(post_url, updated).status_code == 200
    resume.refresh_from_db()
    [item] = resume.plugin_data["token"]["items"]
    assert (item["token"], item["receiver"]) == (created["token"], "Renamed")
