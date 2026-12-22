import io
import logging
import re
import sys
from hashlib import sha256
import struct
import threading
import uuid

from collections.abc import Iterable
from typing import IO, Any, cast

from PIL import Image, ImageFile

from django import forms
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import UploadedFile
from django.db import connections
from django.db.models import Q, TextField
from django.db.models.functions import Cast

from .image_metadata import remove_image_metadata
from .models import Resume


logger = logging.getLogger(__name__)


class UnknownImageFormat(Exception):
    pass


MAX_IMAGE_DIMENSION = 16_384
MAX_IMAGE_PIXELS = 67_108_864
MAX_IMAGE_UPLOAD_SIZE = 2 * 1024 * 1024
MAX_STORED_IMAGE_METADATA_BYTES = 2 * 1024 * 1024
MAX_IMAGE_FRAMES = 4096
IMAGE_DECODE_WAIT_SECONDS = 10.0

# A complete decode allocates the full canvas (up to about 4 bytes per pixel,
# so roughly 256 MiB at the pixel budget). Admit one decode per process at a
# time so concurrent uploads cannot multiply that peak.
_IMAGE_DECODE_SLOT = threading.BoundedSemaphore(1)

# Raster formats accepted for uploads, mapped to the file extension used when
# storing them. SVG, HTML and anything else that is not one of these is rejected.
ALLOWED_IMAGE_FORMATS: dict[str, str] = {
    "jpeg": "jpg",
    "png": "png",
    "gif": "gif",
    "webp": "webp",
}

# Off by default: another deployment, such as a staging copy, can use the same
# storage, and its database is out of sight here.
DELETE_REPLACED_IMAGES_SETTING = "DJANGO_RESUME_DELETE_REPLACED_IMAGES"

# The names ``ImageFormMixin`` generates (``uuid.uuid4().hex``). Any other name in plugin data may belong
# to the host project or come from an import, so such a file is never deleted.
GENERATED_IMAGE_NAME = re.compile(
    rf"uploads/[0-9a-f]{{12}}4[0-9a-f]{{3}}[89ab][0-9a-f]{{15}}\.(?:{'|'.join(ALLOWED_IMAGE_FORMATS.values())})"
)

IMAGE_UPLOAD_ACCEPT = "image/jpeg,image/png,image/gif,image/webp"


def detect_image_format(data: bytes) -> str | None:
    """Return the allowed image format of ``data`` by its magic bytes, or None."""
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data.startswith(b"\211PNG\r\n\032\n") and data[12:16] == b"IHDR":
        return "png"
    if data.startswith(b"\377\330\377"):
        return "jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def validate_image_upload(upload: UploadedFile) -> tuple[bytes, str, int, int]:
    """
    Check that an uploaded file really is an allowed raster image.

    Both declared and actual sizes are checked; copying stops at the limit plus
    one byte. The client's filename and content type are ignored: the format is detected
    from the file content. Returns the content to store, which is the uploaded one
    without metadata such as the GPS position, the extension to store it under,
    and the image width and height. Raises ``forms.ValidationError``
    for files that are too large, not an allowed image format, incomplete or
    unreadable. All animation frames share the decoded-pixel work budget.
    """
    if upload.size is None or upload.size > MAX_IMAGE_UPLOAD_SIZE:
        raise forms.ValidationError("Image file too large ( > 2mb )")
    upload.seek(0)
    buffer = bytearray()
    for chunk in upload.chunks():
        remaining = MAX_IMAGE_UPLOAD_SIZE + 1 - len(buffer)
        buffer.extend(chunk[:remaining])
        if len(buffer) > MAX_IMAGE_UPLOAD_SIZE:
            raise forms.ValidationError("Image file too large ( > 2mb )")
    data = bytes(buffer)
    image_format = detect_image_format(data)
    if image_format is None:
        raise forms.ValidationError(
            "Upload a valid image. Supported formats are JPEG, PNG, GIF and WebP."
        )
    try:
        width, height = get_image_metadata_from_bytesio(io.BytesIO(data), len(data))
    except (UnknownImageFormat, struct.error, ValueError, IndexError):
        raise forms.ValidationError(
            "Upload a valid image. The file could not be read as an image."
        )
    if width <= 0 or height <= 0:
        raise forms.ValidationError(
            "Upload a valid image. The file could not be read as an image."
        )
    if (
        width > MAX_IMAGE_DIMENSION
        or height > MAX_IMAGE_DIMENSION
        or width > MAX_IMAGE_PIXELS // height
    ):
        raise forms.ValidationError(
            "Image dimensions exceed 16384 pixels per axis or 67108864 total pixels."
        )
    if not _IMAGE_DECODE_SLOT.acquire(timeout=IMAGE_DECODE_WAIT_SECONDS):
        raise forms.ValidationError(
            "Image validation is busy. Please try the upload again."
        )
    try:
        _verify_complete_raster(data, image_format, width, height)
    finally:
        _IMAGE_DECODE_SLOT.release()
    try:
        data = remove_image_metadata(data, image_format)
    except ValueError as error:
        raise forms.ValidationError(
            "Upload a valid image. The file could not be read as an image."
        ) from error
    return data, ALLOWED_IMAGE_FORMATS[image_format], width, height


PNG_IEND_CHUNK = b"\x00\x00\x00\x00IEND\xaeB`\x82"


def _terminal_marker_end(data: bytes, image_format: str) -> int:
    """Return the offset just after the first PNG IEND chunk or GIF trailer.

    Walks chunk/block lengths once (linear in ``len(data)``) and raises
    ``ValueError`` for a missing, corrupt or structurally truncated marker.
    """
    try:
        if image_format == "png":
            offset = 8
            while True:
                (length,) = struct.unpack(">I", data[offset : offset + 4])
                end = offset + 12 + length
                if end > len(data):
                    raise ValueError("Truncated PNG chunk")
                if data[offset + 4 : offset + 8] == b"IEND":
                    if data[offset:end] != PNG_IEND_CHUNK:
                        raise ValueError("Corrupt PNG end chunk")
                    return end
                offset = end
        offset = 13
        if data[10] & 0x80:
            offset += 3 * 2 ** ((data[10] & 0x07) + 1)
        while True:
            block = data[offset]
            if block == 0x3B:
                return offset + 1
            if block == 0x21:
                offset += 2
            elif block == 0x2C:
                flags = data[offset + 9]
                offset += 10
                if flags & 0x80:
                    offset += 3 * 2 ** ((flags & 0x07) + 1)
                offset += 1  # LZW minimum code size
            else:
                raise ValueError("Unknown GIF block")
            while (size := data[offset]) != 0:
                offset += 1 + size
            offset += 1
    except (IndexError, struct.error) as error:
        raise ValueError("Missing image end marker") from error


def _verify_complete_raster(
    data: bytes, image_format: str, width: int, height: int
) -> None:
    """Decode every frame of admitted bytes; raise ``forms.ValidationError``."""
    try:
        # This host-wide Pillow option would silently admit truncated pixels.
        # Never change it temporarily: other requests may be decoding in parallel.
        if ImageFile.LOAD_TRUNCATED_IMAGES:
            raise ValueError("Strict image decoding is unavailable")
        # Restrict decoder discovery to the already admitted raster format.
        with Image.open(io.BytesIO(data), formats=[image_format.upper()]) as image:
            if image.size != (width, height):
                raise ValueError("Inconsistent image dimensions")
            image.verify()
        # verify() checks container integrity where supported; load() also
        # validates compressed pixels, including every animation frame.
        with Image.open(io.BytesIO(data), formats=[image_format.upper()]) as image:
            pixels = 0
            frame = 0
            while True:
                frame_width, frame_height = image.size
                pixels += frame_width * frame_height
                if (
                    frame_width <= 0
                    or frame_height <= 0
                    or frame_width > MAX_IMAGE_DIMENSION
                    or frame_height > MAX_IMAGE_DIMENSION
                    or pixels > MAX_IMAGE_PIXELS
                    or frame >= MAX_IMAGE_FRAMES
                ):
                    raise forms.ValidationError(
                        "Image dimensions or animation exceed 67108864 total decoded "
                        "pixels or 4096 frames."
                    )
                image.load()
                frame += 1
                try:
                    image.seek(frame)
                except EOFError:
                    break
        # Pillow accepts a missing GIF trailer, does not check the final PNG
        # IEND checksum and stops at the first terminal marker. Walk the
        # container to its first complete marker and require it to end the file.
        if image_format in ("png", "gif") and _terminal_marker_end(
            data, image_format
        ) != len(data):
            raise ValueError("Trailing data after the image end marker")
    except (
        OSError,
        ValueError,
        SyntaxError,
        EOFError,
        struct.error,
        Image.DecompressionBombError,
    ) as error:
        raise forms.ValidationError(
            "Upload a valid image. The file could not be read as an image."
        ) from error


def get_image_metadata_from_bytesio(input: IO[bytes], size: int) -> tuple[int, int]:
    data = input.read(32)  # Increased read size for WebP format detection
    msg = " raised while trying to decode as JPEG."

    # Check for GIF format
    if (size >= 10) and data[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack("<HH", data[6:10])
        width = int(w)
        height = int(h)

    # Check for PNG format
    elif (
        (size >= 24)
        and data.startswith(b"\211PNG\r\n\032\n")
        and (data[12:16] == b"IHDR")
    ):
        w, h = struct.unpack(">LL", data[16:24])
        width = int(w)
        height = int(h)

    # Check for JPEG format
    elif (size >= 2) and data.startswith(b"\377\330"):
        input.seek(0)
        input.read(2)
        b = input.read(1)
        try:
            while b and ord(b) != 0xDA:
                while ord(b) != 0xFF:
                    b = input.read(1)
                while ord(b) == 0xFF:
                    b = input.read(1)
                if 0xC0 <= ord(b) <= 0xC3:
                    input.read(3)
                    h, w = struct.unpack(">HH", input.read(4))
                    break
                else:
                    input.read(int(struct.unpack(">H", input.read(2))[0]) - 2)
                b = input.read(1)
            width = int(w)
            height = int(h)
        except struct.error:
            raise UnknownImageFormat("StructError" + msg)
        except ValueError:
            raise UnknownImageFormat("ValueError" + msg)
        except Exception as e:
            raise UnknownImageFormat(e.__class__.__name__ + msg)

    # Check for BMP format
    elif (size >= 26) and data.startswith(b"BM"):
        headersize = struct.unpack("<I", data[14:18])[0]
        if headersize == 12:
            w, h = struct.unpack("<HH", data[18:22])
            width = int(w)
            height = int(h)
        elif headersize >= 40:
            w, h = struct.unpack("<ii", data[18:26])
            width = int(w)
            height = abs(int(h))
        else:
            raise UnknownImageFormat("Unknown DIB header size:" + str(headersize))

    # Check for WebP format
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        if data[12:16] == b"VP8 ":
            # Simple WebP file format with VP8 chunk
            w, h = struct.unpack("<HH", data[26:30])
            width = int(w) & 0x3FFF  # 14-bit width
            height = int(h) & 0x3FFF  # 14-bit height
        elif data[12:16] == b"VP8L":
            # WebP lossless format with VP8L chunk
            if len(data) < 25 or data[20] != 0x2F:
                raise UnknownImageFormat("Invalid or truncated WebP VP8L header")
            dimensions = int.from_bytes(data[21:25], "little")
            width = (dimensions & 0x3FFF) + 1
            height = ((dimensions >> 14) & 0x3FFF) + 1
        elif data[12:16] == b"VP8X":
            # WebP extended format with VP8X chunk: 24-bit canvas width and
            # height minus one, little endian, at offsets 24 and 27
            if len(data) < 30:
                raise UnknownImageFormat("Truncated WebP VP8X header")
            width = int.from_bytes(data[24:27], "little") + 1
            height = int.from_bytes(data[27:30], "little") + 1
        else:
            raise UnknownImageFormat("Unknown WebP format")

    else:
        raise UnknownImageFormat("unknown")

    return width, height


def get_image_dimensions_from_storage(path):
    with default_storage.open(path, "rb") as file:
        data = file.read(MAX_STORED_IMAGE_METADATA_BYTES + 1)
    if len(data) > MAX_STORED_IMAGE_METADATA_BYTES:
        raise UnknownImageFormat("Stored image exceeds metadata read limit")
    # Decode only admitted bytes: JPEG segment traversal cannot reach storage.
    try:
        return get_image_metadata_from_bytesio(io.BytesIO(data), len(data))
    except (struct.error, ValueError, IndexError) as exc:
        raise UnknownImageFormat("Stored image metadata is unavailable") from exc


def _log_cleanup_failure(filename: str, error: Exception) -> None:
    logger.error(
        "Image cleanup failed: object_id=%s exception_class=%s",
        sha256(filename.encode()).hexdigest()[:16],
        type(error).__name__[:80],
    )


def _is_used_by_a_resume(filename: str) -> bool:
    """Look for ``filename`` anywhere in the stored data of all resumes."""
    for alias in connections:
        connection = connections[alias]
        if Resume._meta.db_table not in connection.introspection.table_names():
            continue
        if not connection.get_autocommit():
            # What is visible in an open transaction may still be rolled back.
            return True
        resumes = Resume.objects.using(alias).annotate(
            plugin_text=Cast("plugin_data", TextField()),
            integration_text=Cast("integration_data", TextField()),
        )
        if resumes.filter(
            Q(plugin_text__contains=filename) | Q(integration_text__contains=filename)
        ).exists():
            return True
    return False


def delete_unused_images(filenames: Iterable[str]) -> None:
    """Delete replaced or removed uploads that no resume refers to any more.

    Does nothing unless ``DJANGO_RESUME_DELETE_REPLACED_IMAGES`` is ``True``. Call
    this after the change is committed. The change is stored by then, so a failure
    is logged and leaves the file behind instead of being raised.
    """
    if getattr(settings, DELETE_REPLACED_IMAGES_SETTING, False) is not True:
        return
    for filename in filenames:
        if not GENERATED_IMAGE_NAME.fullmatch(filename):
            continue
        try:
            if not _is_used_by_a_resume(filename):
                default_storage.delete(filename)
        except Exception as error:
            _log_cleanup_failure(filename, error)


class CustomFileObject:
    """
    A simple class to represent a file object with a name and a url.
    This is needed because I cannot use an ImageField from a model,
    because there is no model here, just json data.
    """

    def __init__(self, filename):
        self.name = filename
        self.url = default_storage.url(filename)

    def __str__(self) -> str:
        return self.name


class ImageFormMixin:
    """
    Mixin for forms that have image fields. An image field always has an
    associated clear field. If the clear field is checked, the image field
    will be cleared. If the image field is set to a new image, the old image
    will be cleared. If the image field is set to the same image, nothing
    will happen. ``replaced_images`` lists the names of the old images; pass
    them to ``delete_unused_images`` once the change is committed.

    So you have to define three fields in the form:
        - image_field: The image file field
        - clear_field: The clear checkbox field

    And set the image_fields attribute to a list of tuples accordingly.
    """

    fields: dict
    image_fields: Iterable[tuple[str, str]] = []  # [("image_field", "clear_field")]

    def __init__(self, *args, **kwargs) -> None:
        self.image_fields = tuple(self.image_fields)
        self.new_image_uploads: list[str] = []
        self.replaced_images: list[str] = []
        self._validated_image_uploads: dict[str, tuple[bytes, str, int, int]] = {}
        super().__init__(*args, **kwargs)
        initial = cast(dict[str, Any], self.initial)  # type: ignore
        for field_name, _clear in self.image_fields:
            self.fields[field_name].widget.attrs.setdefault(
                "accept", IMAGE_UPLOAD_ACCEPT
            )
            if initial is None:
                continue
            initial_filename = initial.get(field_name)
            if initial_filename:
                self.fields[field_name].initial = CustomFileObject(initial_filename)

    @staticmethod
    def get_image_url_for_field(image_path: str | None) -> str:
        return default_storage.url(image_path) if image_path else ""

    def do_clean_image_field(
        self, cleaned_data: dict[str, Any], image_field: str, clear_field: str
    ) -> dict[str, Any]:
        image = cleaned_data.get(image_field)
        clear_image = cleaned_data.get(clear_field)

        image_handled = False
        is_upload = isinstance(image, UploadedFile)
        just_clear_the_image = clear_image and not is_upload
        if just_clear_the_image:
            cleaned_data[image_field] = None
            image_handled = True

        set_new_image = is_upload and not image_handled
        if set_new_image:
            assert isinstance(image, UploadedFile)
            try:
                admitted = self._validated_image_uploads.get(image_field)
                if admitted is None:
                    admitted = validate_image_upload(image)
                data, extension, width, height = admitted
            except forms.ValidationError as error:
                # attach the error to the upload field
                raise forms.ValidationError({image_field: error.messages})
            # never trust the client's filename: store under a generated name
            # with the extension of the detected format
            cleaned_data[image_field] = default_storage.save(
                f"uploads/{uuid.uuid4().hex}.{extension}", ContentFile(data)
            )
            self.new_image_uploads.append(cleaned_data[image_field])
            image_handled = True
            cleaned_data[f"{image_field}_width"] = width
            cleaned_data[f"{image_field}_height"] = height

        keep_current_image = (
            not clear_image and isinstance(clear_image, str) and not image_handled
        )
        if keep_current_image:
            cleaned_data[image_field] = image

        previous_image = (self.initial or {}).get(image_field)  # type: ignore
        if image_handled and isinstance(previous_image, str):
            self.replaced_images.append(previous_image)

        del cleaned_data[clear_field]  # reset the clear image field
        return cleaned_data

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean()  # type: ignore
        # Validate every upload before storing any of them, so a rejected file
        # never leaves another upload of the same form behind in storage.
        has_invalid_upload = False
        for image_field, _clear_field in self.image_fields:
            image = cleaned_data.get(image_field)
            if isinstance(image, UploadedFile):
                try:
                    self._validated_image_uploads[image_field] = validate_image_upload(
                        image
                    )
                except forms.ValidationError as error:
                    self.add_error(image_field, error)  # type: ignore[attr-defined]
                    has_invalid_upload = True
        if has_invalid_upload or self.errors:  # type: ignore[attr-defined]
            # do not store uploads for a form that will be rejected anyway
            return cleaned_data
        try:
            for image_field, clear_field in self.image_fields:
                cleaned_data = self.do_clean_image_field(
                    cleaned_data, image_field, clear_field
                )
            return cleaned_data
        except Exception:
            self.cleanup_new_image_uploads()
            raise

    def cleanup_new_image_uploads(self) -> None:
        """Delete owned uploads without replacing an active mutation failure."""
        compensating = sys.exc_info()[0] is not None
        first_error = None
        for filename in self.new_image_uploads[:]:
            try:
                default_storage.delete(filename)
            except Exception as error:
                _log_cleanup_failure(filename, error)
                if first_error is None:
                    first_error = error
            else:
                self.new_image_uploads.remove(filename)
        if first_error is not None and not compensating:
            raise first_error
