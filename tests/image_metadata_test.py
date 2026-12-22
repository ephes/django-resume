"""Uploaded photos are stored without the place where they were taken."""

import io
import struct
import zlib

import pytest
from django import forms
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import ExifTags, Image, ImageChops, ImageCms, ImageOps

from django_resume.image_metadata import remove_image_metadata
from django_resume.images import ImageFormMixin

from .conftest import png_bytes, raster_bytes

ORIENTATION = ExifTags.Base.Orientation
ICC_PROFILE = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
PLACE = b"synthetic-place"
XMP = b"<x:xmpmeta><exif:GPSLatitude>" + PLACE + b"</exif:GPSLatitude></x:xmpmeta>"


class PhotoForm(ImageFormMixin, forms.Form):
    photo = forms.FileField(required=False)
    clear_photo = forms.BooleanField(required=False)
    image_fields = [("photo", "clear_photo")]


def picture() -> Image.Image:
    """A picture whose corners differ, so a lost rotation shows."""
    image = Image.new("RGB", (64, 32), "red")
    image.paste("blue", (32, 0, 64, 16))
    image.paste("green", (0, 16, 32, 32))
    return image


def photo_bytes(image_format: str, orientation: int = 6, **options) -> bytes:
    exif = Image.Exif()
    exif[ORIENTATION] = orientation
    exif[ExifTags.Base.ImageDescription] = PLACE.decode()
    exif.get_ifd(ExifTags.IFD.GPSInfo)[ExifTags.GPS.GPSLatitude] = (12.0, 34.0, 56.0)
    output = io.BytesIO()
    picture().save(
        output, image_format, exif=exif, icc_profile=ICC_PROFILE, xmp=XMP, **options
    )
    return output.getvalue()


def store(content: bytes) -> bytes:
    form = PhotoForm(data={}, files={"photo": SimpleUploadedFile("p", content)})
    assert form.is_valid(), form.errors
    with default_storage.open(form.cleaned_data["photo"], "rb") as stored:
        return stored.read()


def shown(content: bytes) -> Image.Image:
    with Image.open(io.BytesIO(content)) as image:
        return ImageOps.exif_transpose(image).convert("RGB")


@pytest.mark.parametrize("orientation", [1, 6, 8])
@pytest.mark.parametrize(
    "image_format, options",
    [
        ("JPEG", {}),
        ("JPEG", {"progressive": True}),
        ("PNG", {}),
        ("WEBP", {}),
        ("WEBP", {"lossless": True}),
    ],
)
def test_stored_photo_has_no_place_but_looks_the_same(
    in_memory_storage, image_format, options, orientation
):
    original = photo_bytes(image_format, orientation, **options)
    with Image.open(io.BytesIO(original)) as image:
        assert image.getexif().get_ifd(ExifTags.IFD.GPSInfo)

    stored = store(original)

    assert PLACE not in stored
    with Image.open(io.BytesIO(stored)) as image:
        expected = {} if orientation == 1 else {ORIENTATION: orientation}
        assert dict(image.getexif()) == expected
        assert not image.getexif().get_ifd(ExifTags.IFD.GPSInfo)
        assert image.info["icc_profile"] == ICC_PROFILE
    # No re-encoding: every pixel is the one that was uploaded.
    assert ImageChops.difference(shown(stored), shown(original)).getbbox() is None


def test_big_endian_orientation_is_kept(in_memory_storage):
    tiff = b"MM\0*" + struct.pack(">IHHHIHHI", 8, 1, 0x0112, 3, 1, 6, 0, 0)
    output = io.BytesIO()
    picture().save(output, "JPEG", exif=b"Exif\0\0" + tiff)

    with Image.open(io.BytesIO(store(output.getvalue()))) as image:
        assert image.getexif()[ORIENTATION] == 6


@pytest.mark.parametrize("tiff", [b"", b"II*\0", b"II*\0\xff\xff\xff\xff", b"junk" * 9])
def test_unreadable_exif_is_dropped(in_memory_storage, tiff):
    plain = raster_bytes("JPEG")
    body = b"Exif\0\0" + tiff
    segment = b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body

    assert remove_image_metadata(plain[:2] + segment + plain[2:], "jpeg") == plain


@pytest.mark.parametrize("appended", ["second picture", "video"])
def test_data_after_the_jpeg_picture_is_dropped(in_memory_storage, appended):
    if appended == "second picture":
        output = io.BytesIO()
        with Image.open(io.BytesIO(photo_bytes("JPEG"))) as second:
            picture().save(output, "MPO", save_all=True, append_images=[second])
        original = output.getvalue()
    else:
        original = raster_bytes("JPEG") + b"\0\0\0\x18ftypmp42" + PLACE

    stored = store(original)

    assert stored.endswith(b"\xff\xd9")
    assert PLACE not in stored
    with Image.open(io.BytesIO(stored)) as image:
        assert image.format == "JPEG"
        image.load()
    assert ImageChops.difference(shown(stored), shown(original)).getbbox() is None


def test_jpeg_comments_and_other_segments_are_dropped(in_memory_storage):
    plain = raster_bytes("JPEG")
    extra = b"".join(
        b"\xff" + bytes([marker]) + struct.pack(">H", len(PLACE) + 2) + PLACE
        for marker in (0xE1, 0xE2, 0xEB, 0xED, 0xFE)
    )

    assert store(plain[:2] + extra + plain[2:]) == plain


def test_cmyk_jpeg_keeps_its_colours(in_memory_storage):
    output = io.BytesIO()
    picture().convert("CMYK").save(output, "JPEG")

    assert store(output.getvalue()) == output.getvalue()


def test_png_text_is_dropped(in_memory_storage):
    plain = png_bytes(2, 2)
    chunks = b""
    for kind, body in [
        (b"tEXt", b"Comment\0" + PLACE),
        (b"zTXt", b"Comment\0\0" + zlib.compress(PLACE)),
        (b"iTXt", b"XML:com.adobe.xmp\0\0\0\0\0" + XMP),
    ]:
        crc = struct.pack(">I", zlib.crc32(kind + body))
        chunks += struct.pack(">I", len(body)) + kind + body + crc
    header_end = 8 + 25

    assert store(plain[:header_end] + chunks + plain[header_end:]) == plain


def test_gif_comments_and_xmp_are_dropped(in_memory_storage):
    animated = raster_bytes("GIF", animated=True)
    trailer = b"\x01" + bytes(range(255, -1, -1)) + b"\0"
    xmp = b"!\xff\x0bXMP DataXMP" + XMP + trailer
    comment = b"!\xfe" + bytes([len(PLACE)]) + PLACE + b"\0"

    assert store(animated[:-1] + comment + xmp + b";") == animated


def test_webp_frame_metadata_is_dropped(in_memory_storage):
    animated = raster_bytes("WEBP", animated=True)
    start = animated.index(b"ANMF")
    (length,) = struct.unpack_from("<I", animated, start + 4)
    end = start + 8 + length
    extra = b"PLCE" + struct.pack("<I", len(PLACE)) + PLACE + b"\0" * (len(PLACE) % 2)
    frame = b"ANMF" + struct.pack("<I", length + len(extra))
    frame += animated[start + 8 : end] + extra
    body = animated[8:start] + frame + animated[end:]

    assert store(b"RIFF" + struct.pack("<I", len(body)) + body) == animated


def test_orientation_only_in_xmp_is_not_added():
    # Browsers ignore it, so adding it as EXIF would turn the shown picture.
    output = io.BytesIO()
    xmp = b'<x:xmpmeta tiff:Orientation="6"></x:xmpmeta>'
    picture().save(output, "JPEG", xmp=xmp)

    stored = remove_image_metadata(output.getvalue(), "jpeg")

    with Image.open(io.BytesIO(stored)) as image:
        assert ORIENTATION not in image.getexif()


@pytest.mark.parametrize("image_format", ["PNG", "GIF", "WEBP"])
def test_animation_is_unchanged(image_format):
    content = raster_bytes(image_format, animated=True)
    assert remove_image_metadata(content, image_format.lower()) == content


@pytest.mark.parametrize("image_format", ["jpeg", "png", "gif", "webp"])
def test_damaged_container_is_refused(image_format):
    content = {
        "jpeg": b"\xff\xd8\xff\xe1\xff\xffExif",
        "png": png_bytes(1, 1)[:20],
        "gif": raster_bytes("GIF")[:-3],
        "webp": raster_bytes("WEBP")[:-6],
    }[image_format]
    with pytest.raises(ValueError):
        remove_image_metadata(content, image_format)
