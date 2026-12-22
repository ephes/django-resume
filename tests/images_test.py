from tests.editor_helpers import post_current_editor, revision_data
import re
import struct
import zlib

import pytest
from django import forms
from django.core.files.uploadedfile import SimpleUploadedFile, TemporaryUploadedFile
from django.db import transaction
from django.http import HttpResponse

from django_resume.images import (
    IMAGE_UPLOAD_ACCEPT,
    MAX_IMAGE_UPLOAD_SIZE,
    ImageFormMixin,
    detect_image_format,
)
from django_resume.plugins import base
from django_resume.plugins.base import ListItemFormMixin, ListPlugin

from .conftest import png_bytes, raster_bytes


class TwoImageForm(ImageFormMixin, forms.Form):
    avatar_img = forms.FileField(required=False)
    clear_avatar = forms.BooleanField(required=False)
    signature_img = forms.FileField(required=False)
    clear_signature = forms.BooleanField(required=False)
    image_fields = [
        ("avatar_img", "clear_avatar"),
        ("signature_img", "clear_signature"),
    ]


def test_second_image_field_records_its_own_dimensions(in_memory_storage):
    # Given a form with two image fields and an upload only for the second one
    upload = SimpleUploadedFile(
        "signature.png", png_bytes(7, 3), content_type="image/png"
    )
    form = TwoImageForm(data={}, files={"signature_img": upload})

    # When the form is cleaned
    assert form.is_valid(), form.errors

    # Then the dimensions come from the uploaded signature, not the avatar field
    assert re.fullmatch(
        r"uploads/[0-9a-f]{32}\.png", form.cleaned_data["signature_img"]
    )
    assert form.cleaned_data["signature_img_width"] == 7
    assert form.cleaned_data["signature_img_height"] == 3
    assert "avatar_img_width" not in form.cleaned_data


def stored_uploads() -> list[str]:
    from django.core.files.storage import default_storage

    try:
        return default_storage.listdir("uploads")[1]
    except FileNotFoundError:
        return []


class OneImageForm(ImageFormMixin, forms.Form):
    avatar_img = forms.FileField(required=False)
    clear_avatar = forms.BooleanField(required=False)
    image_fields = [("avatar_img", "clear_avatar")]


def gif_bytes(width: int, height: int) -> bytes:
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00" * 20 + b";"


def jpeg_bytes(width: int, height: int) -> bytes:
    sof = b"\xff\xc0" + struct.pack(">HBHH", 11, 8, height, width) + b"\x01\x11\x00"
    return b"\xff\xd8" + sof + b"\xff\xda\x00\x02" + b"\x00" * 8 + b"\xff\xd9"


def webp_vp8x_bytes(width: int, height: int) -> bytes:
    payload = (
        b"\x00\x00\x00\x00"
        + (width - 1).to_bytes(3, "little")
        + (height - 1).to_bytes(3, "little")
    )
    chunk = b"VP8X" + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


@pytest.mark.parametrize(
    "name, content",
    [
        ("evil.png", b"<html><script>alert(1)</script></html>"),
        ("evil.html", b"<!doctype html><script>alert(1)</script>"),
        (
            "evil.svg",
            b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
        ),
        ("bitmap.bmp", b"BM" + b"\x00" * 40),
        ("truncated.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR"),
        ("noframe.jpg", b"\xff\xd8\xff\xda\x00\x02"),
    ],
)
def test_non_image_uploads_are_rejected(in_memory_storage, name, content):
    # Given an upload that is not an allowed raster image, whatever its name
    upload = SimpleUploadedFile(name, content, content_type="image/png")
    form = OneImageForm(data={}, files={"avatar_img": upload})

    # Then the form is invalid with an error on the field and nothing is stored
    assert not form.is_valid()
    assert "Upload a valid image" in form.errors["avatar_img"][0]
    assert stored_uploads() == []


def test_oversize_upload_is_rejected(in_memory_storage):
    content = png_bytes(1, 1) + b"\x00" * (MAX_IMAGE_UPLOAD_SIZE + 1)
    upload = SimpleUploadedFile("big.png", content, content_type="image/png")
    form = OneImageForm(data={}, files={"avatar_img": upload})

    assert not form.is_valid()
    assert "too large" in form.errors["avatar_img"][0]
    assert stored_uploads() == []


def test_valid_png_is_saved_under_generated_name(in_memory_storage):
    # Given a valid PNG whose client filename tries to escape the upload dir
    upload = SimpleUploadedFile(
        "../../evil.html", png_bytes(5, 6), content_type="text/html"
    )
    form = OneImageForm(data={}, files={"avatar_img": upload})

    assert form.is_valid(), form.errors
    path = form.cleaned_data["avatar_img"]
    assert re.fullmatch(r"uploads/[0-9a-f]{32}\.png", path)
    assert (
        form.cleaned_data["avatar_img_width"],
        form.cleaned_data["avatar_img_height"],
    ) == (5, 6)
    assert stored_uploads() == [path.removeprefix("uploads/")]


@pytest.mark.parametrize(
    "content, extension, size",
    [
        (raster_bytes("GIF", 3, 4), "gif", (3, 4)),
        (raster_bytes("JPEG", 640, 480), "jpg", (640, 480)),
        (raster_bytes("WEBP", 10, 70), "webp", (10, 70)),
    ],
)
def test_allowed_formats_use_detected_extension(
    in_memory_storage, content, extension, size
):
    upload = SimpleUploadedFile("photo.png", content, content_type="image/png")
    form = OneImageForm(data={}, files={"avatar_img": upload})

    assert form.is_valid(), form.errors
    assert form.cleaned_data["avatar_img"].endswith(f".{extension}")
    assert (
        form.cleaned_data["avatar_img_width"],
        form.cleaned_data["avatar_img_height"],
    ) == size


def test_temporary_file_upload_is_validated_and_saved(in_memory_storage):
    # Uploads above the in-memory threshold arrive as TemporaryUploadedFile
    upload = TemporaryUploadedFile("photo.png", "image/png", 0, None)
    upload.write(png_bytes(2, 9))
    upload.size = upload.tell()
    upload.seek(0)
    form = OneImageForm(data={}, files={"avatar_img": upload})

    assert form.is_valid(), form.errors
    assert re.fullmatch(r"uploads/[0-9a-f]{32}\.png", form.cleaned_data["avatar_img"])
    assert form.cleaned_data["avatar_img_height"] == 9
    upload.close()


def test_one_invalid_upload_stores_nothing(in_memory_storage):
    # Given a valid avatar and an invalid signature in the same form
    form = TwoImageForm(
        data={},
        files={
            "avatar_img": SimpleUploadedFile("a.png", png_bytes(1, 1)),
            "signature_img": SimpleUploadedFile("s.svg", b"<svg></svg>"),
        },
    )

    # Then the form is invalid and the valid avatar was not stored either
    assert not form.is_valid()
    assert "signature_img" in form.errors
    assert stored_uploads() == []


def test_upload_widget_advertises_allowed_types():
    form = OneImageForm()
    assert form.fields["avatar_img"].widget.attrs["accept"] == IMAGE_UPLOAD_ACCEPT


@pytest.mark.parametrize(
    "content, expected",
    [
        (png_bytes(1, 1), "png"),
        (b"GIF87a\x01\x00\x01\x00", "gif"),
        (b"\xff\xd8\xff\xe0", "jpeg"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "webp"),
        (b"<svg/>", None),
        (b"BM\x00\x00", None),
        (b"", None),
    ],
)
def test_detect_image_format(content, expected):
    assert detect_image_format(content) == expected


def test_second_storage_failure_removes_first_upload(in_memory_storage, monkeypatch):
    from django.core.files.storage import default_storage

    original_save = default_storage.save
    calls = []

    def fail_second(name, content):
        calls.append(name)
        if len(calls) == 2:
            raise OSError("storage unavailable")
        return original_save(name, content)

    monkeypatch.setattr(default_storage, "save", fail_second)
    form = TwoImageForm(
        data={},
        files={
            "avatar_img": SimpleUploadedFile("a.png", png_bytes(1, 1)),
            "signature_img": SimpleUploadedFile("s.png", png_bytes(2, 2)),
        },
    )
    with pytest.raises(OSError, match="storage unavailable"):
        form.is_valid()
    assert len(calls) == 2
    assert stored_uploads() == []


@pytest.mark.django_db
@pytest.mark.parametrize("surface", ["admin", "inline", "cover_admin", "cover_inline"])
@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_failed_resume_save_preserves_old_images(
    client, resume, in_memory_storage, monkeypatch, surface, cleanup_fails, caplog
):
    from django.core.files.base import ContentFile
    from django.core.files.storage import default_storage
    from django_resume.models import Resume
    from django_resume.plugins import plugin_registry

    resume.owner.is_staff = True
    resume.owner.is_superuser = True
    resume.owner.save()
    old_bytes = png_bytes(3, 3)
    old_path = default_storage.save("uploads/old.png", ContentFile(old_bytes))
    is_cover = surface.startswith("cover")
    field = "signature_img" if is_cover else "avatar_img"
    old_data = (
        {"cover": {"flat": {field: old_path}, "items": []}}
        if is_cover
        else {"identity": {"name": "Old", field: old_path}}
    )
    resume.plugin_data = old_data
    resume.save()
    client.force_login(resume.owner)
    plugin = plugin_registry.get_plugin("cover" if is_cover else "identity")
    urls = {
        "admin": lambda: plugin.admin.get_change_post_url(resume.pk),
        "inline": lambda: plugin.inline.get_post_url(resume.pk),
        "cover_admin": lambda: plugin.admin.get_change_flat_post_url(resume.pk),
        "cover_inline": lambda: plugin.inline.get_edit_flat_post_url(resume.pk),
    }
    calls = []

    def fail_save(self, *args, **kwargs):
        calls.append(self.pk)
        raise OSError("database unavailable")

    deleted = []
    original_delete = default_storage.delete

    def delete_upload(name):
        deleted.append(name)
        if cleanup_fails:
            raise PermissionError("synthetic-delete-secret")
        original_delete(name)

    monkeypatch.setattr(default_storage, "delete", delete_upload)
    monkeypatch.setattr(Resume, "save", fail_save)
    with pytest.raises(OSError, match="database unavailable"):
        post_current_editor(
            client,
            urls[surface](),
            {"name": "New", field: SimpleUploadedFile("new.png", png_bytes(2, 2))},
        )
    assert calls == [resume.pk]
    resume.refresh_from_db()
    assert resume.plugin_data == old_data
    assert len(deleted) == 1
    if cleanup_fails:
        from hashlib import sha256

        records = [r for r in caplog.records if r.name == "django_resume.images"]
        assert len(records) == 1
        assert sha256(deleted[0].encode()).hexdigest()[:16] in records[0].message
        assert "PermissionError" in records[0].message
        assert "synthetic-delete-secret" not in records[0].message
        assert deleted[0] not in records[0].message
        assert records[0].exc_info is None
        assert len(stored_uploads()) == 2
    else:
        assert stored_uploads() == ["old.png"]
    assert default_storage.open(old_path).read() == old_bytes


class LogoItemForm(ImageFormMixin, ListItemFormMixin, forms.Form):
    name = forms.CharField()
    logo = forms.FileField(required=False)
    clear_logo = forms.BooleanField(required=False)
    image_fields = [("logo", "clear_logo")]

    @staticmethod
    def set_context(item, context):
        return context


class LogoListPlugin(ListPlugin):
    name = "logo_list"

    @staticmethod
    def get_form_classes():
        return {"item": LogoItemForm, "flat": forms.Form}


@pytest.mark.django_db
@pytest.mark.parametrize("surface", ["admin", "inline"])
def test_failed_item_save_removes_its_new_upload(
    resume, rf, in_memory_storage, monkeypatch, surface
):
    resume.owner.is_staff = True
    resume.owner.save()
    resume.save()
    editor = getattr(LogoListPlugin(), surface)
    monkeypatch.setattr(
        editor,
        "get_change_item_post_url" if surface == "admin" else "get_post_item_url",
        lambda resume_id: "/synthetic/",
    )
    stored_during_save = []

    def fail_save(resume):
        stored_during_save.extend(stored_uploads())
        raise OSError("database unavailable")

    monkeypatch.setattr(editor, "save_plugin_data", fail_save)
    data = {
        "id": "",
        "name": "Synthetic",
        "logo": SimpleUploadedFile("logo.png", png_bytes(2, 2)),
    }
    request = rf.post("/", revision_data(editor, resume, data, "item:"))
    request.user = resume.owner
    with pytest.raises(OSError, match="database unavailable"):
        editor.post_item_view(request, resume.pk)
    assert len(stored_during_save) == 1
    assert stored_uploads() == []


class PickyLogoItemForm(LogoItemForm):
    def clean(self):
        super().clean()
        raise forms.ValidationError("Refused after the image was stored.")


class PickyLogoListPlugin(LogoListPlugin):
    @staticmethod
    def get_form_classes():
        return {"item": PickyLogoItemForm, "flat": forms.Form}


@pytest.mark.django_db
@pytest.mark.parametrize("surface", ["admin", "inline"])
def test_upload_of_a_form_refused_by_its_own_clean_is_removed(
    resume, rf, in_memory_storage, monkeypatch, surface
):
    resume.owner.is_staff = True
    resume.owner.save()
    resume.save()
    editor = getattr(PickyLogoListPlugin(), surface)
    monkeypatch.setattr(
        editor,
        "get_change_item_post_url" if surface == "admin" else "get_post_item_url",
        lambda resume_id: "/synthetic/",
    )
    monkeypatch.setattr(base, "render", lambda *args, **kwargs: HttpResponse())
    monkeypatch.setattr(editor, "template_path", lambda *args: "", raising=False)
    data = {
        "id": "",
        "name": "Synthetic",
        "logo": SimpleUploadedFile("logo.png", png_bytes(2, 2)),
    }
    request = rf.post("/", revision_data(editor, resume, data, "item:"))
    request.user = resume.owner
    assert editor.post_item_view(request, resume.pk).status_code == 200
    resume.refresh_from_db()
    assert resume.plugin_data == {}
    assert stored_uploads() == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("surface", ["admin", "inline"])
def test_failing_commit_callback_keeps_the_committed_upload(
    resume, rf, in_memory_storage, monkeypatch, surface
):
    resume.owner.is_staff = True
    resume.owner.save()
    resume.save()
    editor = getattr(LogoListPlugin(), surface)
    monkeypatch.setattr(
        editor,
        "get_change_item_post_url" if surface == "admin" else "get_post_item_url",
        lambda resume_id: "/synthetic/",
    )
    for name in ("get_delete_item_url", "get_edit_item_url"):
        monkeypatch.setattr(
            editor, name, lambda *args, **kwargs: "/synthetic/", raising=False
        )
    monkeypatch.setattr(base, "render", lambda *args, **kwargs: HttpResponse())
    monkeypatch.setattr(editor, "template_path", lambda *args: "", raising=False)
    save_plugin_data = editor.save_plugin_data

    def fail_after_commit():
        raise RuntimeError("callback failed")

    def save(resume):
        save_plugin_data(resume)
        transaction.on_commit(fail_after_commit)

    monkeypatch.setattr(editor, "save_plugin_data", save)
    data = {
        "id": "",
        "name": "Synthetic",
        "logo": SimpleUploadedFile("logo.png", png_bytes(2, 2)),
    }
    request = rf.post("/", revision_data(editor, resume, data, "item:"))
    request.user = resume.owner
    with pytest.raises(RuntimeError, match="callback failed"):
        editor.post_item_view(request, resume.pk)
    resume.refresh_from_db()
    (item,) = resume.plugin_data["logo_list"]["items"]
    assert stored_uploads() == [item["logo"].removeprefix("uploads/")]


@pytest.mark.django_db
def test_admin_render_failure_keeps_committed_upload(
    client, resume, in_memory_storage, monkeypatch
):
    from django_resume.plugins import plugin_registry

    resume.owner.is_staff = True
    resume.owner.is_superuser = True
    resume.owner.save()
    resume.save()
    client.force_login(resume.owner)
    plugin = plugin_registry.get_plugin("identity")

    def fail_render(*args, **kwargs):
        raise RuntimeError("render failed")

    monkeypatch.setattr(base, "render", fail_render)
    with pytest.raises(RuntimeError, match="render failed"):
        post_current_editor(
            client,
            plugin.admin.get_change_post_url(resume.pk),
            {
                "name": "New",
                "avatar_img": SimpleUploadedFile("new.png", png_bytes(2, 2)),
            },
        )
    resume.refresh_from_db()
    path = resume.plugin_data["identity"]["avatar_img"]
    assert stored_uploads() == [path.removeprefix("uploads/")]


@pytest.mark.parametrize("during_failure", [False, True])
def test_cleanup_attempts_every_new_object(
    in_memory_storage, monkeypatch, during_failure
):
    from django.core.files.storage import default_storage

    form = TwoImageForm(
        data={},
        files={
            "avatar_img": SimpleUploadedFile("a.png", png_bytes(1, 1)),
            "signature_img": SimpleUploadedFile("s.png", png_bytes(2, 2)),
        },
    )
    assert form.is_valid()
    first, second = form.new_image_uploads
    original_delete = default_storage.delete
    calls = []

    def fail_first(name):
        calls.append(name)
        if name == first:
            raise OSError("delete failed")
        original_delete(name)

    monkeypatch.setattr(default_storage, "delete", fail_first)
    if during_failure:
        with pytest.raises(ValueError, match="save failed"):
            try:
                raise ValueError("save failed")
            except ValueError:
                form.cleanup_new_image_uploads()
                raise
    else:
        with pytest.raises(OSError, match="delete failed"):
            form.cleanup_new_image_uploads()
    assert calls == [first, second]
    assert form.new_image_uploads == [first]
    assert stored_uploads() == [first.removeprefix("uploads/")]


def webp_vp8l_bytes(width: int, height: int) -> bytes:
    return raster_bytes("WEBP", width, height, lossless=True)


@pytest.mark.parametrize("width,height", [(301, 199), (1, 16383), (16383, 1)])
def test_lossless_webp_upload_and_rendered_dimensions(in_memory_storage, width, height):
    from django.template.loader import render_to_string
    from django_resume.images import get_image_dimensions_from_storage

    upload = SimpleUploadedFile("photo.webp", webp_vp8l_bytes(width, height))
    form = OneImageForm(data={}, files={"avatar_img": upload})
    assert form.is_valid(), form.errors
    data = form.cleaned_data
    assert (data["avatar_img_width"], data["avatar_img_height"]) == (width, height)
    assert get_image_dimensions_from_storage(data["avatar_img"]) == (width, height)
    rendered = render_to_string(
        "django_resume/plugins/cover/plain/flat.html", {"cover": data}
    )
    assert f'width="{width}"' in rendered
    assert f'height="{height}"' in rendered


@pytest.mark.parametrize("length", range(20, 25))
def test_truncated_lossless_webp_is_rejected(in_memory_storage, length):
    upload = SimpleUploadedFile("photo.webp", webp_vp8l_bytes(301, 199)[:length])
    form = OneImageForm(data={}, files={"avatar_img": upload})
    assert not form.is_valid()
    assert stored_uploads() == []


def test_lossless_webp_invalid_signature_is_rejected(in_memory_storage):
    content = bytearray(webp_vp8l_bytes(301, 199))
    content[20] = 0
    form = OneImageForm(
        data={}, files={"avatar_img": SimpleUploadedFile("photo.webp", bytes(content))}
    )
    assert not form.is_valid()
    assert stored_uploads() == []


class UnderstatedUpload(SimpleUploadedFile):
    def __init__(self, chunks):
        super().__init__("photo.png", b"x")
        self.source_chunks = chunks
        self.consumed = 0
        self.rewinds = 0

    def seek(self, *args):
        self.rewinds += 1
        return super().seek(*args)

    def chunks(self, chunk_size=None):
        for chunk in self.source_chunks:
            self.consumed += 1
            yield chunk


def test_understated_upload_stops_copying_and_stores_nothing(in_memory_storage):
    upload = UnderstatedUpload(
        [png_bytes(1, 1), b"x" * MAX_IMAGE_UPLOAD_SIZE] + [b"x" * 65536] * 20
    )
    form = OneImageForm(data={}, files={"avatar_img": upload})
    assert not form.is_valid()
    assert "too large" in form.errors["avatar_img"][0]
    assert upload.consumed == 2
    assert upload.rewinds == 1
    assert stored_uploads() == []


@pytest.mark.parametrize("extra", [0, 1])
def test_actual_upload_size_boundary(in_memory_storage, extra):
    header = png_bytes(1, 1)
    # A complete PNG with an ancillary text chunk exactly at the byte limit.
    padding = b"Comment\x00" + b"x" * (MAX_IMAGE_UPLOAD_SIZE - len(header) - 20 + extra)
    chunk = (
        struct.pack(">I", len(padding))
        + b"tEXt"
        + padding
        + struct.pack(">I", zlib.crc32(b"tEXt" + padding))
    )
    content = header[:-12] + chunk + header[-12:]
    upload = UnderstatedUpload([content[:100], content[100:]])
    upload.seek(1)
    form = OneImageForm(data={}, files={"avatar_img": upload})
    assert form.is_valid() == (extra == 0)
    if extra:
        assert "too large" in form.errors["avatar_img"][0]
        assert stored_uploads() == []
    else:
        from django.core.files.storage import default_storage

        with default_storage.open(form.cleaned_data["avatar_img"]) as stored:
            # The text chunk is metadata and is not stored.
            assert stored.read() == header
        assert upload.consumed == 2  # validation and storage share admitted bytes


@pytest.mark.parametrize("size_hint", [0, 1, 10**12])
def test_stored_metadata_read_is_bounded(monkeypatch, size_hint):
    import io
    from unittest.mock import Mock
    from django_resume import images

    class BoundedRead(io.BytesIO):
        def read(self, size=-1):
            assert 0 <= size <= 2 * 1024 * 1024 + 1
            return super().read(size)

    storage = Mock()
    storage.open.return_value = BoundedRead(b"x" * (2 * 1024 * 1024 + 100))
    storage.size.return_value = size_hint
    monkeypatch.setattr(images, "default_storage", storage)
    with pytest.raises(images.UnknownImageFormat, match="limit"):
        images.get_image_dimensions_from_storage("synthetic")
    storage.size.assert_not_called()


@pytest.mark.parametrize(
    "content",
    [png_bytes(7, 3), gif_bytes(7, 3), jpeg_bytes(7, 3), webp_vp8x_bytes(7, 3)],
)
def test_stored_dimensions_ignore_unavailable_size_metadata(monkeypatch, content):
    import io
    from unittest.mock import Mock
    from django_resume import images

    storage = Mock()
    storage.open.return_value = io.BytesIO(content)
    storage.size.side_effect = AssertionError("storage metadata must not be trusted")
    monkeypatch.setattr(images, "default_storage", storage)
    assert images.get_image_dimensions_from_storage("synthetic") == (7, 3)


def test_stored_jpeg_with_header_beyond_budget_is_unavailable(monkeypatch):
    import io
    from unittest.mock import Mock
    from django_resume import images

    # Legal APP marker segments place the frame header beyond the read budget.
    content = (
        b"\xff\xd8" + (b"\xff\xe0\xff\xff" + b"x" * 65533) * 33 + jpeg_bytes(7, 3)[2:]
    )
    storage = Mock()
    storage.open.return_value = io.BytesIO(content)
    monkeypatch.setattr(images, "default_storage", storage)
    with pytest.raises(images.UnknownImageFormat, match="limit"):
        images.get_image_dimensions_from_storage("synthetic")


@pytest.mark.parametrize(
    "content",
    [
        # Segment length points past the admitted bytes; no frame header.
        b"\xff\xd8\xff\xe0\xff\xff" + b"x" * 64,
        # Frame header marker present but truncated before its fields.
        b"\xff\xd8\xff\xc0\x00",
    ],
)
def test_stored_truncated_jpeg_within_budget_is_unavailable(monkeypatch, content):
    import io
    from unittest.mock import Mock
    from django_resume import images

    reads = []

    class CountingRead(io.BytesIO):
        def read(self, size=-1):
            reads.append(size)
            return super().read(size)

    storage = Mock()
    storage.open.return_value = CountingRead(content)
    monkeypatch.setattr(images, "default_storage", storage)
    with pytest.raises(images.UnknownImageFormat):
        images.get_image_dimensions_from_storage("synthetic")
    assert storage.open.call_count == 1
    assert reads == [images.MAX_STORED_IMAGE_METADATA_BYTES + 1]


@pytest.mark.parametrize(
    "width,height", [(16385, 1), (1, 16385), (8192, 8193), (2**32 - 1, 2**32 - 1)]
)
def test_upload_canvas_limits_leave_storage_empty(in_memory_storage, width, height):
    upload = SimpleUploadedFile(
        "canvas.png",
        b"\x89PNG\r\n\x1a\n"
        + b"\x00" * 4
        + b"IHDR"
        + struct.pack(">II", width, height),
    )
    form = OneImageForm(data={"clear_avatar": ""}, files={"avatar_img": upload})
    assert not form.is_valid()
    assert "dimensions" in str(form.errors)
    assert stored_uploads() == []


@pytest.mark.parametrize("width,height", [(16384, 1), (1, 16384), (8192, 8192)])
def test_upload_canvas_exact_limits(in_memory_storage, width, height):
    from django_resume.images import validate_image_upload

    upload = SimpleUploadedFile("canvas.png", png_bytes(width, height))
    assert validate_image_upload(upload)[2:] == (width, height)


@pytest.mark.parametrize(
    "width,height", [(16385, 1), (1, 16385), (8192, 8193), (2**24, 2**24)]
)
def test_webp_canvas_limits_leave_storage_empty(in_memory_storage, width, height):
    upload = SimpleUploadedFile("canvas.webp", webp_vp8x_bytes(width, height))
    form = OneImageForm(data={}, files={"avatar_img": upload})
    assert not form.is_valid()
    assert "dimensions" in str(form.errors)
    assert stored_uploads() == []


@pytest.mark.django_db
@pytest.mark.parametrize("surface", ["admin", "inline"])
def test_oversized_canvas_preserves_plugin_data(
    client, resume, in_memory_storage, surface
):
    from django_resume.plugins import plugin_registry

    resume.owner.is_staff = True
    resume.owner.is_superuser = True
    resume.owner.save()
    original = {"identity": {"name": "Synthetic", "avatar_img": "uploads/previous.png"}}
    resume.plugin_data = original
    resume.save()
    client.force_login(resume.owner)
    plugin = plugin_registry.get_plugin("identity")
    url = (
        plugin.admin.get_change_post_url(resume.pk)
        if surface == "admin"
        else plugin.inline.get_post_url(resume.pk)
    )
    response = post_current_editor(
        client,
        url,
        {
            "name": "Changed",
            "avatar_img": SimpleUploadedFile(
                "canvas.webp", webp_vp8x_bytes(2**24, 2**24)
            ),
        },
    )
    assert response.status_code == 200
    assert "dimensions" in response.content.decode()
    resume.refresh_from_db()
    assert resume.plugin_data == original
    assert stored_uploads() == []
