"""Freeze a version of a resume and write it as a Word or PDF file."""

from collections.abc import Iterable, Mapping

from django.utils.text import slugify

from .formats.document.content import (
    SelectionError,
    document_content,
    document_sections,
)
from .formats.document.docx import render_docx
from .formats.document.pdf import (
    UnsupportedCharactersError,
    pdf_available,
    render_pdf,
)
from .i18n import resume_language
from .models import Resume, ResumeSnapshot
from .plugins import plugin_registry

__all__ = [
    "SelectionError",
    "UnsupportedCharactersError",
    "create_snapshot",
    "pdf_available",
    "snapshot_choices",
    "snapshot_docx",
    "snapshot_filename",
    "snapshot_pdf",
]


def snapshot_choices(resume: Resume) -> dict[str, dict]:
    """Return what a selection can name: sections and the IDs of their entries.

    The result has the form
    ``{"projects": {"title": "Projects", "entries": {"id": "Project title"}}}``.
    """
    with resume_language(resume.language):
        sections = document_sections(resume, plugin_registry.get_all_plugins())
    return {
        name: {
            "title": section.title,
            "entries": {
                entry.id: " – ".join(filter(None, (entry.title, entry.subtitle)))
                for entry in section.entries
            },
        }
        for name, section in sections.items()
    }


def create_snapshot(
    resume: Resume,
    *,
    selection: Mapping[str, Iterable[str] | None] | None = None,
    label: str | None = None,
) -> ResumeSnapshot:
    """Freeze the printable content of ``resume`` and return the stored snapshot.

    Without a ``selection`` the snapshot holds every section. Otherwise it holds
    only the sections named there: those with the value ``None`` completely, the
    others with the listed entry IDs. Unknown names raise ``SelectionError``.
    Nothing about sections and entries left out is stored. ``label`` is shown to
    the owner only and defaults to the name of the resume.

    Raises ``ValueError`` if the stored resume has a different owner by now, or if
    the owner of ``resume`` is still deferred. Load the owner no later than the
    content: an owner read afterwards cannot be told apart.
    """
    if "owner_id" in resume.get_deferred_fields():
        raise ValueError("Load the resume together with its owner to freeze it.")
    snapshot = ResumeSnapshot(
        resume=resume,
        owner=resume.owner,
        label=resume.name if label is None else label,
        content=document_content(resume, plugin_registry.get_all_plugins(), selection),
    )
    # Deferred fields load late. Check the owner only now that all content is read,
    # so that none of it comes from a later owner.
    stored = Resume.objects.using(resume._state.db).filter(pk=resume.pk)
    if not stored.filter(owner=resume.owner_id).exists():
        raise ValueError("The resume has a different owner by now. Load it again.")
    snapshot.save()
    return snapshot


def snapshot_docx(snapshot: ResumeSnapshot) -> bytes:
    """Return the snapshot as a Word document."""
    return render_docx(snapshot.content)


def snapshot_pdf(snapshot: ResumeSnapshot) -> bytes:
    """Return the snapshot as a PDF document. Needs the ``pdf`` extra."""
    return render_pdf(snapshot.content)


def snapshot_filename(snapshot: ResumeSnapshot, extension: str) -> str:
    """Name a file after the person, never after the resume or the label."""
    name = slugify(snapshot.content["name"], allow_unicode=True)
    return f"{name}-cv.{extension}" if name else f"cv.{extension}"
