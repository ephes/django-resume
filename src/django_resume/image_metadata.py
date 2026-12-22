"""Remove metadata from uploaded images without re-encoding them.

Photos can name the place where they were taken in many ways: EXIF, XMP and IPTC
fields, comments, vendor blocks, or a second picture or video appended to the
file. So only what is needed to show the picture is kept: the pixels, the colour
profile and the orientation.
"""

import re
import struct
import zlib
from collections.abc import Iterator

EXIF_ORIENTATION = 0x0112

# Any marker except the ones without a length, which only occur inside a scan.
# Like decoders do, skip escaped (FF00) and fill (FFFF) bytes.
JPEG_MARKER = re.compile(rb"\xff[\x02-\xcf\xd9-\xfe]")
JPEG_SCAN = 0xDA
JPEG_END = 0xD9
JPEG_COMMENT = 0xFE
JPEG_APP_MARKERS = range(0xE0, 0xF0)
JPEG_KEPT_APPS = {0xE0: b"JFIF\0", 0xE2: b"ICC_PROFILE\0", 0xEE: b"Adobe"}
EXIF_PREFIX = b"Exif\0\0"

PNG_KEPT_CHUNKS = frozenset(
    b"IHDR PLTE IDAT IEND tRNS cHRM gAMA iCCP sBIT sRGB cICP mDCV cLLI "
    b"bKGD hIST pHYs sPLT acTL fcTL fdAT".split()
)

WEBP_PICTURE_CHUNKS = (b"ALPH", b"VP8 ", b"VP8L")
WEBP_KEPT_CHUNKS = (b"ICCP", b"ANIM", *WEBP_PICTURE_CHUNKS)
WEBP_FRAME_HEADER_SIZE = 16
WEBP_EXIF_FLAG = 0x08
WEBP_XMP_FLAG = 0x04

GIF_KEPT_APPLICATIONS = (b"NETSCAPE2.0", b"ANIMEXTS1.0", b"ICCRGBG1012")


def remove_image_metadata(data: bytes, image_format: str) -> bytes:
    """Return the image with its orientation and colour profile, but no other metadata.

    ``image_format`` is a key of ``ALLOWED_IMAGE_FORMATS``. Raises ``ValueError``
    if the container cannot be read.
    """
    clean = {
        "jpeg": _clean_jpeg,
        "png": _clean_png,
        "gif": _clean_gif,
        "webp": _clean_webp,
    }[image_format]
    try:
        return clean(data)
    except (IndexError, struct.error) as error:
        raise ValueError("Truncated image container") from error


def _orientation_exif(tiff: bytes) -> bytes:
    """Return EXIF data with only the orientation of ``tiff``, or nothing.

    An orientation that is only named in XMP is ignored, as browsers do. Adding it
    here would turn a picture that they show unturned.
    """
    order = "<" if tiff[:2] == b"II" else ">"
    try:
        (directory,) = struct.unpack_from(order + "I", tiff, 4)
        (count,) = struct.unpack_from(order + "H", tiff, directory)
        for index in range(count):
            tag, kind, _count, orientation = struct.unpack_from(
                order + "HHIH", tiff, directory + 2 + 12 * index
            )
            if tag == EXIF_ORIENTATION and kind == 3 and 1 < orientation <= 8:
                return b"II*\0" + struct.pack(
                    "<IHHHIHHI", 8, 1, EXIF_ORIENTATION, 3, 1, orientation, 0, 0
                )
    except struct.error:
        pass
    return b""


def _clean_jpeg(data: bytes) -> bytes:
    """Copy the first picture; anything after its end marker is left out."""
    output = bytearray(data[:2])
    position = 2
    exif_seen = False
    while match := JPEG_MARKER.search(data, position):
        start = match.start()
        marker = data[start + 1]
        if marker == JPEG_END:
            return bytes(output + data[start : start + 2])
        (length,) = struct.unpack_from(">H", data, start + 2)
        position = start + 2 + length
        if length < 2 or position > len(data):
            raise ValueError("Truncated JPEG segment")
        body = data[start + 4 : position]
        if marker == JPEG_SCAN:
            following = JPEG_MARKER.search(data, position)
            position = following.start() if following else len(data)
            output += data[start:position]
        elif marker == 0xE1 and body.startswith(EXIF_PREFIX) and not exif_seen:
            exif_seen = True
            if exif := _orientation_exif(body.removeprefix(EXIF_PREFIX)):
                exif = EXIF_PREFIX + exif
                output += b"\xff\xe1" + struct.pack(">H", len(exif) + 2) + exif
        elif marker in JPEG_APP_MARKERS:
            prefix = JPEG_KEPT_APPS.get(marker)
            if prefix and body.startswith(prefix):
                output += data[start:position]
        elif marker != JPEG_COMMENT:
            output += data[start:position]
    return bytes(output)


def _png_chunk(kind: bytes, body: bytes) -> bytes:
    checksum = struct.pack(">I", zlib.crc32(kind + body))
    return struct.pack(">I", len(body)) + kind + body + checksum


def _clean_png(data: bytes) -> bytes:
    output = bytearray(data[:8])
    position = 8
    while True:
        (length,) = struct.unpack_from(">I", data, position)
        end = position + 12 + length
        if end > len(data):
            raise ValueError("Truncated PNG chunk")
        kind = data[position + 4 : position + 8]
        if kind in PNG_KEPT_CHUNKS:
            output += data[position:end]
        elif kind == b"eXIf":
            if exif := _orientation_exif(data[position + 8 : end - 4]):
                output += _png_chunk(kind, exif)
        if kind == b"IEND":
            return bytes(output)
        position = end


def _clean_gif(data: bytes) -> bytes:
    def color_table_size(flags: int) -> int:
        return 3 * 2 ** ((flags & 0x07) + 1) if flags & 0x80 else 0

    position = 13 + color_table_size(data[10])
    output = bytearray(data[:position])
    while data[position] != 0x3B:
        start = position
        keep = True
        if data[start] == 0x21:
            position += 2
            if data[start + 1] == 0xFF:
                keep = data[start + 3 : start + 14] in GIF_KEPT_APPLICATIONS
            elif data[start + 1] == 0xFE:
                keep = False
        elif data[start] == 0x2C:
            position += 11 + color_table_size(data[start + 9])
        else:
            raise ValueError("Unknown GIF block")
        while size := data[position]:
            position += 1 + size
        position += 1
        if keep:
            output += data[start:position]
    return bytes(output + b";")


def _webp_chunk(kind: bytes, body: bytes) -> bytes:
    return kind + struct.pack("<I", len(body)) + body + b"\0" * (len(body) % 2)


def _webp_chunks(data: bytes) -> Iterator[tuple[bytes, bytes]]:
    position = 0
    while position < len(data):
        kind = data[position : position + 4]
        (length,) = struct.unpack_from("<I", data, position + 4)
        body = data[position + 8 : position + 8 + length]
        if len(body) != length:
            raise ValueError("Truncated WebP chunk")
        yield kind, body
        position += 8 + length + length % 2


def _clean_webp_frame(data: bytes) -> bytes:
    pictures = (
        _webp_chunk(kind, body)
        for kind, body in _webp_chunks(data[WEBP_FRAME_HEADER_SIZE:])
        if kind in WEBP_PICTURE_CHUNKS
    )
    return data[:WEBP_FRAME_HEADER_SIZE] + b"".join(pictures)


def _clean_webp(data: bytes) -> bytes:
    (riff_length,) = struct.unpack_from("<I", data, 4)
    riff_end = 8 + riff_length
    if riff_end > len(data):
        raise ValueError("Truncated WebP file")
    header = None
    exif = b""
    chunks = bytearray()
    for kind, body in _webp_chunks(data[12:riff_end]):
        if kind == b"VP8X":
            header = bytearray(body)
        elif kind == b"EXIF":
            exif = exif or _orientation_exif(body.removeprefix(EXIF_PREFIX))
        elif kind == b"ANMF":
            chunks += _webp_chunk(kind, _clean_webp_frame(body))
        elif kind in WEBP_KEPT_CHUNKS:
            chunks += _webp_chunk(kind, body)
    if header:
        # Only the extended format can carry an orientation.
        header[0] &= ~(WEBP_EXIF_FLAG | WEBP_XMP_FLAG)
        if exif:
            header[0] |= WEBP_EXIF_FLAG
            chunks += _webp_chunk(b"EXIF", exif)
        chunks[:0] = _webp_chunk(b"VP8X", bytes(header))
    return b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WEBP" + bytes(chunks)
