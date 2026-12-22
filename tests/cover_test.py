from tests.editor_helpers import post_current_editor
from copy import deepcopy
import re
import pytest
from bs4 import BeautifulSoup
from django.contrib.auth.models import AnonymousUser
from django.core.files.storage import InMemoryStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from django_resume.formats.json_resume.export import export_resume
from django_resume.pages.base import build_base_context
from django_resume.pages.builtins import CoverLetterPage
from django_resume.plugins import plugin_registry
from django_resume.plugins.cover import CoverFlatForm

from .conftest import png_bytes


LETTER_DETAILS = {
    "title": "Application",
    "recipient": "Example Corp\nHiring Team\nMain Street 1\n12345 Example City",
    "place_date": "Example City, 2026-01-01",
    "subject": "Application as Senior Designer",
    "salutation": "Dear hiring team,",
    "closing": "Best regards",
    "signature_name": "Jane Doe",
}


def test_cover_flat_form_context_carries_letter_details():
    context = CoverFlatForm.set_context(
        {**LETTER_DETAILS, "signature_img": ""}, {"edit_flat_url": "#"}
    )

    cover = context["cover"]
    assert cover["subject"] == "Application as Senior Designer"
    assert cover["place_date"] == "Example City, 2026-01-01"
    assert "Main Street 1" in cover["recipient"]
    assert cover["salutation"] == "Dear hiring team,"
    assert cover["closing"] == "Best regards"
    assert cover["signature_name"] == "Jane Doe"
    assert cover["signature_img_url"] == ""


def test_cover_flat_form_defaults_closing():
    assert CoverFlatForm().fields["closing"].initial == "Kind regards"


@pytest.mark.django_db
@pytest.mark.parametrize("theme", ["plain", "headwind", "editorial"])
@pytest.mark.parametrize("edit", [False, True])
def test_repeated_cover_render_preserves_markdown_for_export_and_save(
    resume, rf, theme, edit
):
    resume.owner.save()
    resume.plugin_data = {
        "theme": {"name": theme},
        "cover": {
            "flat": dict(LETTER_DETAILS),
            "items": [
                {
                    "id": "first",
                    "title": "First paragraph",
                    "text": "**Synthetic emphasis** and [a link](https://example.org/)",
                },
                {
                    "id": "second",
                    "title": "Second paragraph",
                    "text": "Literal <strong>markup</strong> and *more emphasis*.",
                },
            ],
        },
    }
    resume.save()
    before = deepcopy(resume.plugin_data)
    request = rf.get("/cover/", {"edit": "true"} if edit else {})
    request.user = resume.owner if edit else AnonymousUser()
    page = CoverLetterPage()
    rendered = []
    for _ in range(2):
        context = page.get_context(
            request, resume, base_context=build_base_context(request, resume)
        )["cover"]
        assert resume.plugin_data == before
        entries = context["ordered_entries"]
        assert context["first_item"] is entries[0]
        assert "<strong>Synthetic emphasis</strong>" in entries[0]["text"]
        assert 'href="https://example.org/"' in entries[0]["text"]
        assert "<em>more emphasis</em>" in entries[1]["text"]
        assert all(("edit_url" in item) is edit for item in entries)
        response = page.serve(request, resume, build_base_context(request, resume))
        assert response.status_code == 200
        assert b"<em>more emphasis</em>" in response.content
        # Page frames include fresh CSRF masks; compare rendered paragraph HTML.
        rendered.append([item["text"] for item in entries])
        assert resume.plugin_data == before

    assert rendered[0] == rendered[1]
    exported = export_resume(resume)
    assert exported.document["meta"]["django_resume"]["plugin_data"] == before
    resume.save()
    resume.refresh_from_db()
    assert resume.plugin_data == before


@pytest.mark.django_db
@pytest.mark.parametrize("theme", ["plain", "headwind"])
def test_cover_flat_form_template_posts_letter_details(client, resume, theme):
    resume.owner.save()
    resume.plugin_data = {
        "theme": {"name": theme},
        "cover": {"flat": dict(LETTER_DETAILS)},
    }
    resume.save()
    client.force_login(resume.owner)
    plugin = plugin_registry.get_plugin("cover")

    response = client.get(plugin.inline.get_edit_flat_url(resume.pk))

    content = response.content.decode()
    for field in ("recipient", "place_date", "subject", "salutation", "closing"):
        assert f'name="{field}"' in content
    assert 'name="signature_name"' in content
    assert "Application as Senior Designer" in content


class StrictImageStorage(InMemoryStorage):
    def url(self, name):
        if not name:
            raise ValueError("An image name is required")
        return super().url(name)


@pytest.fixture
def strict_image_storage(settings, in_memory_storage):
    settings.STORAGES = {
        **settings.STORAGES,
        "default": {"BACKEND": "tests.cover_test.StrictImageStorage"},
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "images",
    [
        {},
        {"avatar_img": None, "signature_img": None},
        {"avatar_img": "", "signature_img": ""},
    ],
)
def test_cover_renders_without_optional_images(
    client, resume, strict_image_storage, images
):
    resume.owner.save()
    resume.plugin_data = {"cover": {"flat": {**LETTER_DETAILS, **images}}}
    resume.save()
    url = reverse("resume:detail", kwargs={"slug": resume.slug})

    public = client.get(url)
    assert public.status_code == 200
    assert public.context["cover"]["avatar_img_url"] == ""
    assert public.context["cover"]["signature_img_url"] == ""
    assert b'class="cover-avatar-image"' not in public.content

    client.force_login(resume.owner)
    inline = plugin_registry.get_plugin("cover").inline
    editor = client.get(inline.get_edit_flat_url(resume.pk))
    assert editor.status_code == 200
    assert editor.context["form"].avatar_img_url == ""
    assert editor.context["form"].signature_img_url == ""


@pytest.mark.django_db
def test_cover_clearing_images_updates_preview_and_public_page(
    client, resume, strict_image_storage
):
    resume.owner.save()
    resume.plugin_data = {
        "cover": {
            "flat": {
                **LETTER_DETAILS,
                "avatar_img": "uploads/avatar.png",
                "signature_img": "uploads/signature.png",
            }
        }
    }
    resume.save()
    url = reverse("resume:detail", kwargs={"slug": resume.slug})
    public = client.get(url)
    assert public.status_code == 200
    assert public.context["cover"]["avatar_img_url"].endswith("/uploads/avatar.png")
    assert public.context["cover"]["signature_img_url"].endswith(
        "/uploads/signature.png"
    )

    client.force_login(resume.owner)
    inline = plugin_registry.get_plugin("cover").inline
    preview = post_current_editor(
        client,
        inline.get_edit_flat_post_url(resume.pk),
        {**LETTER_DETAILS, "clear_avatar": "on", "clear_signature": "on"},
    )
    assert preview.status_code == 200
    assert b'id="cover-flat"' in preview.content
    resume.refresh_from_db()
    assert resume.plugin_data["cover"]["flat"]["avatar_img"] is None
    assert resume.plugin_data["cover"]["flat"]["signature_img"] is None

    client.logout()
    public = client.get(url)
    assert public.status_code == 200
    for response in (preview, public):
        assert response.context["cover"]["avatar_img_url"] == ""
        assert response.context["cover"]["signature_img_url"] == ""
        assert b'class="cover-avatar-image"' not in response.content


@pytest.mark.django_db
def test_cover_signature_upload_without_avatar_is_kept_on_next_save(
    client, resume, in_memory_storage
):
    resume.owner.save()
    resume.save()
    client.force_login(resume.owner)
    plugin = plugin_registry.get_plugin("cover")
    url = plugin.inline.get_edit_flat_post_url(resume.pk)

    # When a signature is uploaded on a cover letter without an avatar
    response = post_current_editor(
        client,
        url,
        {
            **LETTER_DETAILS,
            "signature_img": SimpleUploadedFile(
                "signature.png", png_bytes(12, 4), content_type="image/png"
            ),
        },
    )

    # Then the upload is stored with its own dimensions
    assert response.status_code == 200
    resume.refresh_from_db()
    flat = resume.plugin_data["cover"]["flat"]
    assert re.fullmatch(r"uploads/[0-9a-f]{32}\.png", flat["signature_img"])
    assert (flat["signature_img_width"], flat["signature_img_height"]) == (12, 4)
    assert flat["closing"] == "Best regards"

    # And saving the letter again without a new upload keeps the signature
    post_current_editor(client, url, {**LETTER_DETAILS, "subject": "Updated subject"})
    resume.refresh_from_db()
    flat = resume.plugin_data["cover"]["flat"]
    assert flat["subject"] == "Updated subject"
    assert re.fullmatch(r"uploads/[0-9a-f]{32}\.png", flat["signature_img"])


@pytest.mark.django_db
def test_cover_admin_flat_save_keeps_signature(client, resume, in_memory_storage):
    # Given a cover letter with a stored signature image
    resume.owner.is_staff = True
    resume.owner.is_superuser = True
    resume.owner.save()
    client.force_login(resume.owner)
    resume.plugin_data = {
        "cover": {
            "flat": {
                **LETTER_DETAILS,
                "signature_img": "uploads/signature.png",
                "avatar_img": "uploads/avatar.png",
            }
        }
    }
    resume.save()
    plugin = plugin_registry.get_plugin("cover")

    # When the flat data is saved in the Django admin without a new upload
    response = post_current_editor(
        client,
        plugin.admin.get_change_flat_post_url(resume.pk),
        {**LETTER_DETAILS, "signature_name": "J. Doe"},
    )

    # Then both stored images are kept
    assert response.status_code == 200
    resume.refresh_from_db()
    flat = resume.plugin_data["cover"]["flat"]
    assert flat["signature_name"] == "J. Doe"
    assert flat["signature_img"] == "uploads/signature.png"
    assert flat["avatar_img"] == "uploads/avatar.png"


@pytest.mark.django_db
def test_cover_rejects_svg_signature_upload(client, resume, in_memory_storage):
    # Given the owner editing a cover letter
    resume.owner.save()
    resume.save()
    client.force_login(resume.owner)
    plugin = plugin_registry.get_plugin("cover")
    url = plugin.inline.get_edit_flat_post_url(resume.pk)

    # When an SVG with a script is uploaded under an image name
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    response = post_current_editor(
        client,
        url,
        {
            **LETTER_DETAILS,
            "signature_img": SimpleUploadedFile(
                "signature.png", svg, content_type="image/png"
            ),
        },
    )

    # Then the form is shown again with an error and nothing is stored
    assert response.status_code == 200
    assert "Upload a valid image" in response.context["form"].errors["signature_img"][0]
    resume.refresh_from_db()
    assert "signature_img" not in resume.plugin_data.get("cover", {}).get("flat", {})


@pytest.mark.django_db
def test_cover_shows_error_when_replacing_avatar_with_svg(
    client, resume, in_memory_storage
):
    # Given a cover letter with a stored avatar
    resume.plugin_data = {
        "cover": {"flat": {**LETTER_DETAILS, "avatar_img": "uploads/avatar.png"}}
    }
    resume.owner.save()
    resume.save()
    client.force_login(resume.owner)
    plugin = plugin_registry.get_plugin("cover")

    # When the avatar is replaced with an SVG
    response = post_current_editor(
        client,
        plugin.inline.get_edit_flat_post_url(resume.pk),
        {
            **LETTER_DETAILS,
            "avatar_img": SimpleUploadedFile(
                "avatar.svg", b"<svg></svg>", content_type="image/svg+xml"
            ),
        },
    )

    # Then the rendered form shows the validation error and the avatar is kept
    assert "Upload a valid image" in response.content.decode()
    resume.refresh_from_db()
    assert resume.plugin_data["cover"]["flat"]["avatar_img"] == "uploads/avatar.png"


@pytest.mark.django_db
def test_plain_cover_removes_first_section_until_an_item_is_added(client, resume):
    resume.owner.save()
    resume.plugin_data = {
        "theme": {"name": "plain"},
        "cover": {
            "flat": dict(LETTER_DETAILS),
            "items": [{"id": "last", "title": "Old heading", "text": "Old paragraph."}],
        },
    }
    resume.save()
    url = reverse("resume:detail", kwargs={"slug": resume.slug})
    inline = plugin_registry.get_plugin("cover").inline

    client.force_login(resume.owner)
    editor = client.get(url, {"edit": "true"})
    delete_url = editor.context["cover"]["first_item"]["delete_url"]
    assert client.delete(delete_url).status_code == 200

    client.logout()
    public = client.get(url)
    assert public.status_code == 200
    # The browser prints this same page with the print stylesheet.
    html = BeautifulSoup(public.content, "html.parser")
    assert html.select_one('link[media="print"]')
    flat = html.select_one("#cover-flat")
    assert flat.select_one("h1").get_text(strip=True) == LETTER_DETAILS["title"]
    assert flat.select_one("h2") is None
    assert flat.select_one(".pretty") is None

    client.force_login(resume.owner)
    editor = client.get(url, {"edit": "true"})
    html = BeautifulSoup(editor.content, "html.parser")
    assert html.select_one('#cover-flat [hx-get][hx-target="#cover-flat"]')
    form = client.get(inline.get_edit_item_url(resume.pk)).context["form"]
    added = client.post(
        inline.get_post_item_url(resume.pk),
        {
            "id": form.item_id,
            "edit_revision": form["edit_revision"].value(),
            "title": "Replacement heading",
            "text": "Replacement paragraph.",
        },
    )
    assert added.status_code == 200

    client.logout()
    public = client.get(url)
    assert public.status_code == 200
    html = BeautifulSoup(public.content, "html.parser")
    assert (
        html.select_one("#cover-flat h2").get_text(strip=True) == "Replacement heading"
    )
    assert [
        heading.get_text(strip=True)
        for heading in html.select("#cover-flat h2, #cover-items h3")
    ] == ["Replacement heading"]
    assert (
        html.select_one("#cover-flat .pretty").get_text(strip=True)
        == "Replacement paragraph."
    )
    assert public.content.count(b"Replacement paragraph.") == 1


@pytest.mark.django_db
@pytest.mark.parametrize("theme", ["plain", "headwind", "editorial"])
@pytest.mark.parametrize("count", [1, 3])
def test_cover_letter_shows_every_section_once(client, resume, theme, count):
    resume.owner.save()
    texts = [f"Synthetic paragraph {number}." for number in range(count)]
    resume.plugin_data = {
        "theme": {"name": theme},
        "cover": {
            "flat": dict(LETTER_DETAILS),
            "items": [
                {
                    "id": f"section-{number}",
                    "title": f"Heading {number}",
                    "text": text,
                    "position": count - number,  # the highest comes first
                }
                for number, text in enumerate(texts)
            ],
        },
    }
    resume.save()

    public = client.get(reverse("resume:detail", kwargs={"slug": resume.slug}))

    assert public.status_code == 200
    content = public.content.decode()
    positions = [content.find(text) for text in texts]
    assert -1 not in positions
    assert positions == sorted(positions)
    assert [content.count(text) for text in texts] == [1] * count
