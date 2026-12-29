"""The content of a resume as a document: plain, printable and self-contained.

Plugins describe what they show as a ``Section``. ``document_content`` turns the
selected sections into JSON that holds only printable text and links, so a
renderer never sees stored plugin data, item IDs or the entries left out.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.utils.encoding import iri_to_uri
from django.utils.translation import get_language, gettext

from ...i18n import resume_language
from ...markdown import markdown_to_html, safe_link_url

CONTENT_VERSION = 1
HEADER_PLUGIN = "identity"
# The order of the plain CV page. Sections of other plugins follow.
SECTION_ORDER = (
    "about",
    "freelance_timeline",
    "employed_timeline",
    "education",
    "skills",
    "languages",
    "projects",
    "awards",
)
# Characters that XML 1.0, and with it a Word document, cannot contain.
_UNPRINTABLE_RE = re.compile(
    "[^\t\n\r\x20-\x7e\x85\xa0-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]"
)
# The query parameter of a CV access link. A link pasted into a text or link field
# must not carry the credential into a file.
# Punctuation around a link in a sentence stays.
_ACCESS_TOKEN_RE = re.compile(
    r"(?i)([?&])(?:token=[^&#\s)]*&)*token=[^&#\s)]*(?<![.,;:!])(&?)"
)
# Includes the line separators of pasted text (NEL, U+2028, U+2029).
# No-break spaces are not listed on purpose: they are kept.
_SPACES_RE = re.compile("[ \t\r\n\x85\u2028\u2029]+")


class SelectionError(ValueError):
    """A selection names a section or entry that the resume does not have."""


@dataclass
class Entry:
    """One station of a section, such as a project, an employer or a skill.

    ``id`` is what a selection refers to; it never reaches the document.
    ``text`` is Markdown, everything else plain text.
    """

    id: str
    title: str
    subtitle: str = ""
    url: str = ""
    period: str = ""
    text: str = ""
    tags: list[str] = field(default_factory=list)


@dataclass
class Section:
    """What a plugin contributes to a document.

    ``inline`` prints the entries as one comma-separated line.
    """

    title: str
    text: str = ""
    entries: list[Entry] = field(default_factory=list)
    inline: bool = False


def _printable(text: str) -> str:
    """Drop characters and credentials that a document must not contain."""
    text = _UNPRINTABLE_RE.sub("", text)
    text = _ACCESS_TOKEN_RE.sub(lambda match: match[1] if match[2] else "", text)
    return _SPACES_RE.sub(" ", text)


def plain_line(value: object) -> str:
    """Return a stored value as one line of printable text."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    return _printable(str(value)).strip(" ")


def section_title(plugin: Any, data: dict) -> str:
    """The stored title of a list plugin, otherwise the default of its form."""
    flat = data.get("flat")
    title = plain_line(flat.get("title")) if isinstance(flat, dict) else ""
    if title:
        return title
    form_field = plugin.get_form_classes()["flat"].base_fields["title"]
    return gettext(plain_line(form_field.initial))


def period(start: object, end: object) -> str:
    """Join two free-form dates; an entry without an end is still going on."""
    first, last = plain_line(start), plain_line(end)
    return f"{first} – {last}".rstrip(" ") if first else last


def document_link(value: object) -> str:
    """Return an absolute web or mail link, or ``""`` for anything else."""
    url = iri_to_uri(safe_link_url(plain_line(value)))
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme in ("http", "https") and parts.hostname:
        return url
    return url if parts.scheme == "mailto" and parts.path else ""


class _BlockParser(HTMLParser):
    """Turn the small HTML subset of ``markdown_to_html`` into blocks of runs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[dict] = []
        self._kind = "text"
        self._runs: list[dict] = []
        self._open: list[str] = []
        self._url = ""

    def _end_block(self, next_kind: str = "text") -> None:
        runs = self._runs
        if runs:
            runs[0]["text"] = runs[0]["text"].lstrip(" ")
            runs[-1]["text"] = runs[-1]["text"].rstrip(" ")
        runs = [run for run in runs if run["text"]]
        if runs:
            self.blocks.append({"kind": self._kind, "runs": runs})
        self._runs = []
        self._kind = next_kind

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "br":
            self._end_block(self._kind)
        elif tag == "li":
            self._end_block("item")
        elif tag == "ul" or re.fullmatch("h[1-6]", tag):
            self._end_block("text" if tag == "ul" else "heading")
        elif tag == "a":
            self._url = document_link(dict(attrs).get("href"))
        else:
            self._open.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("li", "ul") or re.fullmatch("h[1-6]", tag):
            self._end_block()
        elif tag == "a":
            self._url = ""
        elif tag in self._open:
            self._open.remove(tag)

    def handle_data(self, data: str) -> None:
        text = _printable(data)
        if not text:
            return
        run: dict[str, Any] = {"text": text}
        if "strong" in self._open:
            run["bold"] = True
        if "em" in self._open:
            run["italic"] = True
        if self._url:
            run["url"] = self._url
        self._runs.append(run)

    def close(self) -> None:
        super().close()
        self._end_block()


def markdown_blocks(text: object) -> list[dict]:
    """Return Markdown as text, item and heading blocks of formatted runs."""
    if not isinstance(text, str) or not text.strip():
        return []
    parser = _BlockParser()
    parser.feed(markdown_to_html(text))
    parser.close()
    return parser.blocks


def _entry_content(entry: Entry) -> dict:
    return {
        "title": plain_line(entry.title),
        "url": document_link(entry.url),
        "subtitle": plain_line(entry.subtitle),
        "period": plain_line(entry.period),
        "blocks": markdown_blocks(entry.text),
        "tags": [tag for tag in map(plain_line, entry.tags) if tag],
    }


def _header_content(resume: Any, plugins: list) -> dict:
    plugin = next((item for item in plugins if item.name == HEADER_PLUGIN), None)
    data = plugin.get_data(resume) if plugin is not None else {}
    contact = []
    for key in ("pronouns", "location_name", "email", "phone"):
        text = plain_line(data.get(key))
        if text:
            url = document_link(f"mailto:{text}") if key == "email" else ""
            contact.append({"text": text, "url": url})
    for key in ("website", "linkedin", "github", "mastodon"):
        text = re.sub(r"^https?://(www\.)?", "", plain_line(data.get(key)))
        if text:
            url = document_link(data.get(key))
            contact.append({"text": text.rstrip("/"), "url": url})
    return {
        "name": plain_line(data.get("name")),
        "headline": plain_line(data.get("tagline")),
        "contact": contact,
    }


def document_sections(resume: Any, plugins: list) -> dict[str, Section]:
    """Return the sections of a resume by plugin name, in document order."""
    order = {name: index for index, name in enumerate(SECTION_ORDER)}
    sections = {}
    for plugin in sorted(plugins, key=lambda p: order.get(p.name, len(order))):
        # Registered plugins may predate this method.
        get_section = getattr(plugin, "get_document_section", None)
        section = get_section(resume) if callable(get_section) else None
        if section is not None and (section.text or section.entries):
            sections[plugin.name] = section
    return sections


def _select(
    sections: dict[str, Section], selection: Mapping[str, Iterable[str] | None]
) -> dict[str, Section]:
    """Keep only what ``selection`` names. Anything it cannot match is an error."""
    unknown = sorted(set(selection) - set(sections))
    if unknown:
        raise SelectionError(f"The resume has no section {', '.join(unknown)}")
    selected = {}
    for name, section in sections.items():
        if name not in selection:
            continue
        wanted = selection[name]
        if wanted is not None:
            if isinstance(wanted, str):
                raise SelectionError(f"Section {name} needs a list of entry IDs")
            ids = set(wanted)
            known = [entry.id for entry in section.entries]
            # An ID used twice would bring in an entry nobody chose.
            wrong = sorted(str(item) for item in ids if known.count(item) != 1)
            if wrong:
                raise SelectionError(
                    f"Section {name} has no single entry with ID {', '.join(wrong)}"
                )
            entries = [entry for entry in section.entries if entry.id in ids]
            if not entries:
                continue
            section = Section(section.title, section.text, entries, section.inline)
        selected[name] = section
    return selected


def document_content(
    resume: Any,
    plugins: list,
    selection: Mapping[str, Iterable[str] | None] | None = None,
) -> dict:
    """Return the JSON content of a document with the selected sections."""
    language = resume.language or get_language() or settings.LANGUAGE_CODE
    with resume_language(resume.language):
        sections = document_sections(resume, plugins)
        if selection is not None:
            sections = _select(sections, selection)
        return {
            "version": CONTENT_VERSION,
            "language": language,
            **_header_content(resume, plugins),
            "sections": [
                {
                    "title": plain_line(section.title),
                    "inline": section.inline,
                    "blocks": markdown_blocks(section.text),
                    "entries": [_entry_content(entry) for entry in section.entries],
                }
                for section in sections.values()
            ],
        }


def inline_text(entries: list[dict]) -> str:
    """Join the entries of an inline section, such as skills or languages."""
    return ", ".join(
        f"{entry['title']} ({entry['subtitle']})"
        if entry["subtitle"]
        else entry["title"]
        for entry in entries
    )
