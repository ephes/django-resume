"""Frozen versions of a resume and their Word and PDF files."""

import io
import re
import zipfile
from copy import deepcopy
from importlib.util import find_spec
from xml.etree import ElementTree

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, transaction
from django.urls import reverse
from pypdf import PdfReader
from reportlab.pdfbase import pdfmetrics

from django_resume import snapshots
from django_resume.formats.document import pdf
from django_resume.formats.document.content import (
    Entry,
    Section,
    document_link,
    markdown_blocks,
    period,
    plain_line,
)
from django_resume.models import Resume, ResumeSnapshot
from django_resume.plugins import ListPlugin, plugin_registry
from django_resume.snapshots import (
    SelectionError,
    UnsupportedCharactersError,
    create_snapshot,
    snapshot_choices,
    snapshot_docx,
    snapshot_filename,
    snapshot_pdf,
)

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def job(item_id, company, position, **extra):
    return {
        "id": item_id,
        "company_name": company,
        "company_url": f"https://{item_id}.example/",
        "role": "Developer",
        "start": "2015",
        "end": "2018",
        "description": f"Work at **{company}**\n- item of {company}",
        "badges": ["Some Badge", f"{company} tool"],
        "position": position,
        **extra,
    }


PLUGIN_DATA = {
    "identity": {
        "name": "Zoë Łukasz",
        "tagline": "Example developer",
        "email": "zoe@example.org",
        "phone": "+49 30 000",
        "location_name": "Sampletown",
        "website": "https://www.zoe.example/",
        "github": "javascript:alert(1)",
        "avatar_img": "uploads/internal-avatar.png",
    },
    "about": {"title": "Profile", "text": "I like *clear* text & <b>tags</b>."},
    "freelance_timeline": {
        "flat": {"title": "Clients"},
        "items": [job("job-old", "Oldco", 0), job("job-new", "Newco", 1)],
    },
    "education": {
        "flat": {"title": "Schools"},
        "items": [
            {
                "id": "school",
                "school_name": "Sample School",
                "school_url": "",
                "degree": "Diploma",
                "area": "Physics",
                "start": "",
                "end": "2008",
                "position": 0,
            }
        ],
    },
    "skills": {"badges": ["Python", "Cobol", "Python"]},
    "languages": {
        "items": [{"id": "de", "name": "German", "level": 97, "note": "native"}]
    },
    "projects": {
        "flat": {"title": "Works"},
        "items": [
            {
                "id": "project-secret",
                "title": "Hidden Teapot",
                "url": "https://teapot.example/",
                "description": "Teapot description",
                "badges": ["Teapot badge"],
                "position": 0,
            }
        ],
    },
    "awards": {
        "items": [{"id": "award", "title": "Golden Spoon", "year": "2020"}],
    },
    "cover": {"items": [{"id": "c", "title": "Cover", "text": "Dear reader"}]},
    "token": {"items": [{"id": "t", "token": "TOPSECRET", "receiver": "Agency X"}]},
    "theme": {"name": "plain", "language": "de"},
}


@pytest.fixture
def resume(django_user_model):
    owner = django_user_model.objects.create_user(username="owner")
    return Resume.objects.create(
        name="Internal name",
        slug="internal-slug",
        owner=owner,
        plugin_data=deepcopy(PLUGIN_DATA),
    )


def docx_parts(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.testzip() is None
        return {name: archive.read(name).decode() for name in archive.namelist()}


def docx_paragraphs(data):
    root = ElementTree.fromstring(docx_parts(data)["word/document.xml"])
    return [
        (
            paragraph.find(f"{W}pPr/{W}pStyle").get(f"{W}val"),
            "".join(node.text or "" for node in paragraph.iter(f"{W}t")),
        )
        for paragraph in root.iter(f"{W}p")
    ]


def pdf_everything(data):
    """Text, links and metadata of a PDF file."""
    reader = PdfReader(io.BytesIO(data))
    links = [
        str(annotation.get_object()["/A"]["/URI"])
        for page in reader.pages
        for annotation in page.get("/Annots", [])
    ]
    text = "\n".join(page.extract_text() for page in reader.pages)
    return "\n".join([text, *links, str(reader.metadata)])


@pytest.mark.django_db
def test_documents_have_the_same_text_in_reading_order(resume):
    snapshot = create_snapshot(resume)
    paragraphs = docx_paragraphs(snapshot_docx(snapshot))
    assert paragraphs == [
        ("Title", "Zoë Łukasz"),
        ("Subtitle", "Example developer"),
        (
            "Normal",
            "Sampletown | zoe@example.org | +49 30 000 | zoe.example"
            " | javascript:alert(1)",
        ),
        ("Heading1", "Profile"),
        ("Normal", "I like clear text & <b>tags</b>."),
        ("Heading1", "Clients"),
        ("Heading2", "Newco"),
        ("Details", "Developer | 2015 – 2018"),
        ("Normal", "Work at Newco"),
        ("ListBullet", "item of Newco"),
        ("Tags", "Newco tool"),
        ("Heading2", "Oldco"),
        ("Details", "Developer | 2015 – 2018"),
        ("Normal", "Work at Oldco"),
        ("ListBullet", "item of Oldco"),
        ("Tags", "Oldco tool"),
        ("Heading1", "Schools"),
        ("Heading2", "Sample School"),
        ("Details", "Diploma, Physics | 2008"),
        ("Heading1", "Kenntnisse"),
        ("Normal", "Python, Cobol"),
        ("Heading1", "Sprachen"),
        ("Normal", "German (native)"),
        ("Heading1", "Works"),
        ("Heading2", "Hidden Teapot"),
        ("Normal", "Teapot description"),
        ("Tags", "Teapot badge"),
        ("Heading1", "Auszeichnungen"),
        ("Heading2", "Golden Spoon"),
        ("Details", "2020"),
    ]
    reader = PdfReader(io.BytesIO(snapshot_pdf(snapshot)))
    text = " ".join(page.extract_text() for page in reader.pages)
    text = re.sub(r"\s+", " ", text.replace("•", " "))
    position = 0
    for _, line in paragraphs:
        found = text.find(line, position)
        assert found >= position, line
        position = found + len(line)
    assert round(float(reader.pages[0].mediabox.width)) == 595
    assert round(float(reader.pages[0].mediabox.height)) == 842
    assert reader.metadata.title == "Zoë Łukasz"


@pytest.mark.django_db
def test_left_out_entries_and_private_data_appear_nowhere(resume):
    snapshot = create_snapshot(
        resume,
        selection={
            "about": None,
            "freelance_timeline": ["job-new"],
            "skills": ["Python"],
            "projects": [],
        },
        label="For agency",
    )
    files = {
        "stored": str(snapshot.content),
        "docx": "\n".join(
            name + text for name, text in docx_parts(snapshot_docx(snapshot)).items()
        ),
        "pdf": pdf_everything(snapshot_pdf(snapshot)),
        "filename": snapshot_filename(snapshot, "pdf"),
    }
    for kind, text in files.items():
        for left_out in (
            *("oldco", "job-old", "cobol", "teapot", "works", "project-secret"),
            *("school", "german", "spoon", "awards"),
            *("topsecret", "agency", "dear reader", "internal", "avatar"),
            *('job-new"', "some badge", "97", 'javascript:alert(1)"'),
        ):
            assert left_out not in text.lower(), (kind, left_out)
    assert "Newco" in files["docx"] and "Newco" in files["pdf"]
    assert "https://job-new.example/" in files["docx"]
    assert "https://job-new.example/" in files["pdf"]
    assert files["filename"] == "zoë-łukasz-cv.pdf"


@pytest.mark.django_db
def test_access_tokens_in_pasted_links_are_removed(resume):
    link = "https://cv.example/me/cv/?token=TOPSECRET&token=TOPSECRET"
    resume.plugin_data["identity"]["website"] = link
    resume.plugin_data["about"]["text"] = f"[CV]({link}&lang=de) or {link}#top"
    resume.plugin_data["projects"]["items"][0]["url"] = link
    snapshot = create_snapshot(resume)
    word = "".join(docx_parts(snapshot_docx(snapshot)).values())
    for text in (str(snapshot.content), word, pdf_everything(snapshot_pdf(snapshot))):
        assert "TOPSECRET" not in text
        assert "token=" not in text
        assert "https://cv.example/me/cv/?lang=de" in text


@pytest.mark.django_db
def test_snapshot_is_independent_of_the_resume_and_stable(resume):
    snapshot = create_snapshot(resume)
    word, pdf_file = snapshot_docx(snapshot), snapshot_pdf(snapshot)
    resume.plugin_data["identity"]["name"] = "Changed"
    resume.plugin_data["freelance_timeline"]["items"].clear()
    resume.save()
    resume.delete()

    stored = ResumeSnapshot.objects.get()
    assert stored.resume is None
    assert stored.label == "Internal name"
    assert snapshot_docx(stored) == word
    assert snapshot_pdf(stored) == pdf_file


@pytest.fixture
def transfer(resume, django_user_model):
    """Give the stored resume to someone else, who then fills in their own data."""

    def transfer():
        stored = Resume.objects.get(pk=resume.pk)
        stored.owner = django_user_model.objects.create_user(username="next-owner")
        stored.plugin_data = {"identity": {"name": "Next Owner"}}
        stored.save()

    return transfer


@pytest.mark.django_db
@pytest.mark.parametrize("choices_first", [False, True])
def test_content_loaded_after_a_transfer_is_not_frozen(resume, transfer, choices_first):
    loaded = Resume.objects.defer("plugin_data").get(pk=resume.pk)
    transfer()
    if choices_first:
        snapshot_choices(loaded)  # loads the deferred content
    with pytest.raises(ValueError, match="owner"):
        create_snapshot(loaded)
    assert not ResumeSnapshot.objects.exists()


@pytest.mark.django_db
def test_owner_loaded_after_the_content_is_refused(resume, transfer):
    loaded = Resume.objects.only("name", "plugin_data").get(pk=resume.pk)
    transfer()
    with pytest.raises(ValueError, match="owner"):
        create_snapshot(loaded)
    assert not ResumeSnapshot.objects.exists()


@pytest.mark.django_db
def test_deferred_content_and_unsaved_changes_are_frozen(resume):
    deferred = Resume.objects.defer("plugin_data").get(pk=resume.pk)
    assert create_snapshot(deferred).content["name"] == "Zoë Łukasz"

    resume.plugin_data["identity"]["name"] = "Z. Ł."
    snapshot = create_snapshot(resume)
    assert snapshot.content["name"] == "Z. Ł."
    assert snapshot.owner == resume.owner


@pytest.mark.django_db
def test_stored_snapshot_cannot_be_changed(resume):
    snapshot = create_snapshot(resume)
    snapshot.content["name"] = "Changed"
    with pytest.raises(TypeError):
        snapshot.save()
    with pytest.raises(TypeError):
        ResumeSnapshot.objects.update(label="Changed")
    with pytest.raises(TypeError), transaction.atomic():
        ResumeSnapshot.objects.bulk_update([snapshot], ["content"])
    replacement = ResumeSnapshot(pk=snapshot.pk, owner=resume.owner, content={})
    with pytest.raises(IntegrityError), transaction.atomic():
        replacement.save()
    snapshot.refresh_from_db()
    assert snapshot.content["name"] == "Zoë Łukasz"


@pytest.mark.django_db
def test_choices_offer_what_a_selection_accepts(resume):
    choices = snapshot_choices(resume)
    assert list(choices) == [
        "about",
        "freelance_timeline",
        "education",
        "skills",
        "languages",
        "projects",
        "awards",
    ]
    assert choices["freelance_timeline"] == {
        "title": "Clients",
        "entries": {"job-new": "Newco – Developer", "job-old": "Oldco – Developer"},
    }
    everything = {name: list(choice["entries"]) for name, choice in choices.items()}
    everything["about"] = None
    chosen = create_snapshot(resume, selection=everything)
    assert chosen.content == create_snapshot(resume).content


@pytest.mark.django_db
@pytest.mark.parametrize(
    "selection",
    [
        {"unknown": None},
        {"token": None},
        {"cover": None},
        {"projects": ["missing"]},
        {"about": ["id"]},
    ],
)
def test_unknown_selection_is_refused(resume, selection):
    with pytest.raises(SelectionError):
        create_snapshot(resume, selection=selection)
    assert not ResumeSnapshot.objects.exists()


@pytest.mark.django_db
def test_a_single_string_is_not_a_list_of_ids(resume):
    resume.plugin_data["skills"]["badges"] = ["R", "C", "RC"]
    with pytest.raises(SelectionError, match="list"):
        create_snapshot(resume, selection={"skills": "RC"})


@pytest.mark.django_db
def test_ambiguous_entry_id_is_refused(resume):
    for item in resume.plugin_data["freelance_timeline"]["items"]:
        item["id"] = "same"
    with pytest.raises(SelectionError, match="same"):
        create_snapshot(resume, selection={"freelance_timeline": ["same"]})


@pytest.mark.django_db
def test_empty_resume_gives_readable_files(resume):
    pdf._font_characters.cache_clear()
    pdfmetrics._fonts.pop(pdf.FONT, None)  # as in a fresh process
    resume.plugin_data = {}
    snapshot = create_snapshot(resume)
    assert snapshot.content["sections"] == []
    assert docx_paragraphs(snapshot_docx(snapshot)) == []
    assert len(PdfReader(io.BytesIO(snapshot_pdf(snapshot))).pages) == 1
    assert snapshot_filename(snapshot, "docx") == "cv.docx"


def test_removing_a_token_keeps_the_sentence():
    text = "See (https://cv.example/cv/?token=TOPSECRET), or /cv/?a=1&token=b.c."
    assert plain_line(text) == "See (https://cv.example/cv/), or /cv/?a=1."


@pytest.mark.django_db
def test_custom_plugin_contributes_a_section(resume):
    class ToolsPlugin(ListPlugin):
        name = "synthetic_tools"

        def get_document_section(self, resume):
            return Section("Tools", entries=[Entry("a", "Hammer"), Entry("b", "Saw")])

    class SilentPlugin(ListPlugin):
        name = "synthetic_silent"

    plugin_registry.register_plugin_list([ToolsPlugin, SilentPlugin])
    try:
        assert "synthetic_silent" not in snapshot_choices(resume)
        snapshot = create_snapshot(resume, selection={"synthetic_tools": ["b"]})
    finally:
        plugin_registry.unregister(ToolsPlugin)
        plugin_registry.unregister(SilentPlugin)
    assert docx_paragraphs(snapshot_docx(snapshot))[-2:] == [
        ("Heading1", "Tools"),
        ("Heading2", "Saw"),
    ]


def test_markdown_becomes_plain_blocks():
    text = "# Head\na  **b** *c*\n\n- [x](https://e.example/a(b)?c=1&d=2)\nend\x0b"
    assert markdown_blocks(text) == [
        {"kind": "heading", "runs": [{"text": "Head"}]},
        {
            "kind": "text",
            "runs": [
                {"text": "a "},
                {"text": "b", "bold": True},
                {"text": " "},
                {"text": "c", "italic": True},
            ],
        },
        {
            "kind": "item",
            "runs": [{"text": "x", "url": "https://e.example/a(b)?c=1&d=2"}],
        },
        {"kind": "text", "runs": [{"text": "end"}]},
    ]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://ü.example/a b", "https://%C3%BC.example/a%20b"),
        ("mailto:a@example.org", "mailto:a@example.org"),
        ("javascript:alert(1)", ""),
        ("/internal/cv/?token=x", ""),
        ("https://", ""),
        ("https://[broken", ""),
        (None, ""),
    ],
)
def test_document_link(value, expected):
    assert document_link(value) == expected


def test_period():
    assert period("2020", "") == "2020 –"
    assert period("", "2020") == "2020"
    assert period(2019, 2020) == "2019 – 2020"
    assert period(None, None) == ""


@pytest.mark.django_db
def test_pdf_refuses_characters_without_a_glyph(resume, client):
    resume.plugin_data["about"]["text"] = "no\u2011break soft\u00adhyphen"
    text = pdf_everything(snapshot_pdf(create_snapshot(resume)))
    assert "no-break softhyphen" in text

    resume.plugin_data["about"]["text"] = "東"
    snapshot = create_snapshot(resume)
    assert "東" in str(docx_paragraphs(snapshot_docx(snapshot)))
    with pytest.raises(UnsupportedCharactersError, match=r"U\+6771"):
        snapshot_pdf(snapshot)
    client.force_login(resume.owner)
    response = client.get(reverse("django_resume:snapshot-pdf", args=[snapshot.pk]))
    assert response.status_code == 422
    assert "U+6771" in response.content.decode()


@pytest.mark.django_db
def test_pasted_invisible_characters_do_not_break_the_pdf(resume):
    resume.plugin_data["about"]["text"] = (
        "\ufeffword\u2060\u2068joiner\u2069 ©\ufe0f one\u2028two\u2029three\x85four Zu\u0308rich"
    )
    snapshot = create_snapshot(resume)
    text = pdf_everything(snapshot_pdf(snapshot))
    assert "wordjoiner © one two three four Zürich" in text
    assert "one two three four" in str(docx_paragraphs(snapshot_docx(snapshot)))


@pytest.mark.django_db
def test_entries_without_a_description_do_not_stick_together(resume):
    resume.plugin_data = {
        "about": {"title": "About", "text": "\n".join(["line"] * 24)},
        "awards": {
            "items": [
                {"id": str(index), "title": f"Entry {index}", "position": index}
                | ({} if index == 1 else {"year": "2020"})
                for index in range(10)
            ]
        },
    }
    snapshot = create_snapshot(resume)
    pages = PdfReader(io.BytesIO(snapshot_pdf(snapshot))).pages
    assert len(pages) == 2
    # The awards start in the free space of the first page.
    assert "Entry 0" in pages[0].extract_text()
    assert "Entry 9" in pages[1].extract_text()

    root = ElementTree.fromstring(
        docx_parts(snapshot_docx(snapshot))["word/document.xml"]
    )
    released = [
        "".join(node.text or "" for node in paragraph.iter(f"{W}t"))
        for paragraph in root.iter(f"{W}p")
        if paragraph.find(f"{W}pPr/{W}keepNext[@{W}val='0']") is not None
    ]
    # Each entry ends with its details, or with its title if it has none.
    assert released == ["2020", "Entry 1", *["2020"] * 8]


@pytest.mark.django_db
def test_an_entry_with_a_description_stays_together(resume):
    root = ElementTree.fromstring(
        docx_parts(snapshot_docx(create_snapshot(resume)))["word/document.xml"]
    )
    paragraphs = list(root.iter(f"{W}p"))
    titles = ["".join(node.text or "" for node in p.iter(f"{W}t")) for p in paragraphs]
    for paragraph in paragraphs[titles.index("Newco") :][:2]:
        assert paragraph.find(f"{W}pPr/{W}keepNext") is None


@pytest.mark.django_db
def test_without_the_extra_only_pdf_is_missing(resume, client, monkeypatch):
    monkeypatch.setattr(
        pdf, "find_spec", lambda name: None if name == "reportlab" else find_spec(name)
    )
    snapshot = create_snapshot(resume)
    assert snapshot_docx(snapshot)
    with pytest.raises(ImproperlyConfigured, match=r"django-resume\[pdf\]"):
        snapshot_pdf(snapshot)
    assert not snapshots.pdf_available()

    client.force_login(resume.owner)
    pdf_url = reverse("django_resume:snapshot-pdf", args=[snapshot.pk])
    assert client.get(pdf_url).status_code == 404
    page = client.get(reverse("django_resume:list")).content.decode()
    assert reverse("django_resume:snapshot-docx", args=[snapshot.pk]) in page
    assert pdf_url not in page


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["docx", "pdf"])
def test_only_the_owner_downloads(resume, client, django_user_model, kind):
    snapshot = create_snapshot(resume)
    url = reverse(f"django_resume:snapshot-{kind}", args=[snapshot.pk])
    anonymous = client.get(url)
    assert anonymous.status_code == 302
    assert "login" in anonymous.url

    staff = django_user_model.objects.create_user(username="staff", is_staff=True)
    client.force_login(staff)
    assert client.get(url).status_code == 404
    listing = client.get(reverse("django_resume:list")).content.decode()
    assert url not in listing

    client.force_login(resume.owner)
    response = client.get(url)
    assert response.status_code == 200
    write = snapshot_docx if kind == "docx" else snapshot_pdf
    assert response.content == write(snapshot)
    assert {"private", "no-store"} <= set(response["Cache-Control"].split(", "))
    assert response["Content-Disposition"] == (
        f"attachment; filename*=utf-8''zo%C3%AB-%C5%82ukasz-cv.{kind}"
    )
    assert url in client.get(reverse("django_resume:list")).content.decode()
    assert client.post(url).status_code == 405


@pytest.mark.django_db
def test_only_the_owner_deletes(resume, client, django_user_model):
    snapshot = create_snapshot(resume)
    url = reverse("django_resume:snapshot-delete", args=[snapshot.pk])
    assert client.delete(url).status_code == 302
    client.force_login(django_user_model.objects.create_user(username="other"))
    assert client.delete(url).status_code == 404
    assert ResumeSnapshot.objects.filter(pk=snapshot.pk).exists()

    client.force_login(resume.owner)
    assert client.get(url).status_code == 405
    assert client.delete(url).status_code == 200
    assert not ResumeSnapshot.objects.exists()
    assert Resume.objects.filter(pk=resume.pk).exists()
