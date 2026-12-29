"""Write document content as a PDF file, with the optional ``pdf`` extra.

ReportLab is pure Python and needs no system packages. The fonts are embedded,
so the text looks the same everywhere and can be copied and read by programs.
"""

import io
import unicodedata
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape, quoteattr

from django.core.exceptions import ImproperlyConfigured

from .content import inline_text

FONT = "DjangoResumeSans"
_FONT_DIR = Path(__file__).parent / "fonts"
# The font has no no-break hyphen; soft hyphens would be drawn as hyphens. It also
# lacks invisible characters that pasted text can contain: variation selectors, the
# byte order mark, the word joiner and the other format characters after it.
_REPLACEMENTS: dict[int, str | None] = {
    0x2011: "-",
    **dict.fromkeys([0xAD, 0xFE0E, 0xFE0F, 0xFEFF, *range(0x2060, 0x2070)]),
}


class UnsupportedCharactersError(ValueError):
    """The PDF font has no glyph for some characters of the document."""


def pdf_available() -> bool:
    return find_spec("reportlab") is not None


@lru_cache(maxsize=1)
def _font_characters() -> frozenset[int]:
    """Register the fonts once and return the characters they contain."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    regular = TTFont(FONT, str(_FONT_DIR / "LiberationSans-Regular.ttf"))
    bold = TTFont(f"{FONT}-Bold", str(_FONT_DIR / "LiberationSans-Bold.ttf"))
    italic = TTFont(f"{FONT}-Italic", str(_FONT_DIR / "LiberationSans-Italic.ttf"))
    for font in (regular, bold, italic):
        pdfmetrics.registerFont(font)
    pdfmetrics.registerFontFamily(
        FONT,
        normal=FONT,
        bold=f"{FONT}-Bold",
        italic=f"{FONT}-Italic",
        boldItalic=f"{FONT}-Bold",
    )
    return frozenset(regular.face.charToGlyph)


def _markup(text: str, *, bold=False, italic=False, url="") -> str:
    """Return ReportLab paragraph markup for one run of plain text."""
    # ReportLab does not place combining marks, so use the composed letters.
    text = unicodedata.normalize("NFC", text.translate(_REPLACEMENTS))
    missing = sorted({char for char in text if ord(char) not in _font_characters()})
    if missing:
        raise UnsupportedCharactersError(
            "The PDF font has no glyph for "
            + ", ".join(f"{char} (U+{ord(char):04X})" for char in missing)
        )
    markup = escape(text)
    if bold:
        markup = f"<b>{markup}</b>"
    if italic:
        markup = f"<i>{markup}</i>"
    if url:
        markup = f'<a href={quoteattr(url)} color="#1F4E79"><u>{markup}</u></a>'
    return markup


def _styles() -> dict[str, Any]:
    from reportlab.lib.styles import ParagraphStyle

    normal = ParagraphStyle(
        "Normal", fontName=FONT, fontSize=10, leading=13.5, spaceAfter=3
    )

    def style(name: str, **options: Any) -> ParagraphStyle:
        return ParagraphStyle(name, parent=normal, **options)

    bold = f"{FONT}-Bold"
    return {
        "Normal": normal,
        "Title": style("Title", fontName=bold, fontSize=20, leading=25),
        "Subtitle": style("Subtitle", fontSize=12, leading=16),
        "Heading1": style(
            "Heading1",
            fontName=bold,
            fontSize=13,
            leading=17,
            spaceBefore=14,
            spaceAfter=5,
            keepWithNext=1,
            borderWidth=0,
        ),
        "Heading2": style(
            "Heading2",
            fontName=bold,
            fontSize=11,
            leading=14,
            spaceBefore=8,
            spaceAfter=1,
            keepWithNext=1,
        ),
        "Details": style("Details", textColor="#404040", keepWithNext=1),
        "Tags": style("Tags", fontSize=9, leading=12, textColor="#404040"),
        "Item": style(
            "Item",
            leftIndent=14,
            bulletIndent=0,
            bulletFontName=FONT,
            bulletFontSize=10,
        ),
    }


def _story(content: dict) -> list:
    from reportlab.platypus import HRFlowable, Paragraph

    styles = _styles()
    story: list = []

    def add(style: str, markup: str, **options: Any) -> None:
        story.append(Paragraph(markup, styles[style], **options))

    def add_blocks(blocks: list[dict]) -> None:
        for block in blocks:
            heading = block["kind"] == "heading"
            markup = "".join(
                _markup(
                    run["text"],
                    bold=heading or run.get("bold", False),
                    italic=run.get("italic", False),
                    url=run.get("url", ""),
                )
                for run in block["runs"]
            )
            if block["kind"] == "item":
                add("Item", markup, bulletText="•")
            else:
                add("Normal", markup)

    if content["name"]:
        add("Title", _markup(content["name"]))
    if content["headline"]:
        add("Subtitle", _markup(content["headline"]))
    if content["contact"]:
        contact = (
            _markup(item["text"], url=item["url"]) for item in content["contact"]
        )
        add("Normal", " | ".join(contact))
    for section in content["sections"]:
        if section["title"]:
            add("Heading1", _markup(section["title"]))
            rule = HRFlowable(
                width="100%", thickness=0.5, color="#808080", spaceAfter=4
            )
            rule.keepWithNext = 1
            story.append(rule)
        add_blocks(section["blocks"])
        if section["inline"]:
            add("Normal", _markup(inline_text(section["entries"])))
            continue
        for entry in section["entries"]:
            start = len(story)
            if entry["title"]:
                add("Heading2", _markup(entry["title"], url=entry["url"]))
            details = " | ".join(filter(None, (entry["subtitle"], entry["period"])))
            if details:
                add("Details", _markup(details))
            add_blocks(entry["blocks"])
            if entry["tags"]:
                add("Tags", _markup(", ".join(entry["tags"])))
            if len(story) > start:
                # Only the parts of one entry stay together, not all entries.
                story[-1].keepWithNext = 0
    return story


def render_pdf(content: dict) -> bytes:
    """Return the content as an A4 PDF document."""
    if not pdf_available():
        raise ImproperlyConfigured(
            "PDF files need the optional extra: pip install 'django-resume[pdf]'"
        )
    _font_characters()  # registers the fonts, also for a document without text
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import SimpleDocTemplate, Spacer

    output = io.BytesIO()
    SimpleDocTemplate(
        output,
        pagesize=A4,
        leftMargin=57,
        rightMargin=57,
        topMargin=57,
        bottomMargin=57,
        title=content["name"],
        author=content["name"],
        subject="",
        creator="django-resume",
        lang=content["language"],
        initialFontName=FONT,
        # No current date or random ID: the same content gives the same bytes.
        invariant=1,
    ).build(_story(content) or [Spacer(0, 1)])  # an empty story gives no page
    return output.getvalue()
