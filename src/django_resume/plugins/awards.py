from typing import Type, Any

from django import forms
from django.utils.translation import gettext_noop

from .base import ListPlugin, PositionedItemFormMixin, ListInline, ContextDict
from ..formats.document.content import Entry, Section, section_title, plain_line
from ..interchange.pointer import get_pointer
from ..interchange.protocols import AdapterExport, AdapterImport
from ..formats.json_resume.mapping import unimported_item_fields
from ..formats.json_resume.dates import is_valid_resume_date

AWARD_IMPORTED_KEYS = ("title", "date", "awarder", "summary")


class AwardsItemForm(PositionedItemFormMixin, forms.Form):
    title = forms.CharField(widget=forms.TextInput())
    project = forms.CharField(widget=forms.TextInput(), required=False)
    awarder = forms.CharField(required=False, strip=False)
    year = forms.CharField(widget=forms.TextInput(), required=False)
    position = forms.IntegerField(widget=forms.NumberInput(), required=False)

    @staticmethod
    def get_initial() -> ContextDict:
        return {"title": "Award title", "project": "Project", "year": "2024"}

    def set_context(self, item: dict, context: ContextDict) -> ContextDict:
        context["award"] = {
            "id": item.get("id"),
            "title": item["title"],
            "awarder": item.get("awarder", ""),
            "project": item.get("project", ""),
            "year": item.get("year", ""),
            "edit_url": context.get("edit_url"),
            "delete_url": context.get("delete_url"),
        }
        return context

    def clean(self) -> dict[str, Any] | None:
        cleaned_data = super().clean()
        # An older custom template can still submit the other award fields.
        if cleaned_data is not None and self.add_prefix("awarder") not in self.data:
            cleaned_data.pop("awarder", None)
        return cleaned_data


class AwardsFlatForm(forms.Form):
    title = forms.CharField(
        widget=forms.TextInput(),
        required=False,
        max_length=50,
        initial=gettext_noop("Awards"),
    )

    @staticmethod
    def set_context(item: dict, context: ContextDict) -> ContextDict:
        context["awards"] = {"title": item.get("title", "")}
        context["awards"]["edit_flat_url"] = context["edit_flat_url"]
        return context


class AwardsJsonResumeAdapter:
    owned_paths = ("/awards",)
    multivalued_paths: tuple[str, ...] = ()

    def export(self, facts: dict) -> AdapterExport:
        awards: list[dict] = []
        notes: list[str] = []
        for item in facts.get("awards", []):
            entry: dict[str, object] = {}
            if item.get("title"):
                entry["title"] = item["title"]
            awarder = item.get("awarder")
            if isinstance(awarder, str) and awarder:
                entry["awarder"] = awarder
            if item.get("project"):
                entry["summary"] = item["project"]
            year = item.get("year", "")
            if year and is_valid_resume_date(year):
                entry["date"] = year
            elif year:
                notes.append(
                    f"awards item {item.get('title', '?')!r} year {year!r} is not a "
                    "valid date; not exported"
                )
            if entry:
                awards.append(entry)
        contributions = [("/awards", awards)] if awards else []
        return AdapterExport(contributions=contributions, notes=notes)

    source_paths = ("/awards",)

    def import_data(self, document: dict) -> AdapterImport:
        awards = get_pointer(document, "/awards", []) or []
        items = []
        notes = []
        for position, entry in enumerate(
            item for item in awards if isinstance(item, dict)
        ):
            title = entry.get("title", "")
            if not title.strip():
                notes.append(
                    f"awards[{position}].title is blank. "
                    f"awards.items[{position}].title is required by the editor"
                )
            notes.extend(
                unimported_item_fields(
                    f"awards entry {title or '?'!r}", entry, AWARD_IMPORTED_KEYS
                )
            )
            items.append(
                {
                    "id": f"json-resume-award-{position + 1}",
                    "title": title,
                    "project": entry.get("summary", ""),
                    "awarder": entry.get("awarder", ""),
                    "year": entry.get("date", ""),
                    "position": position,
                }
            )
        if not items:
            return AdapterImport(plugin_data={}, notes=notes)
        return AdapterImport(
            plugin_data={"flat": {"title": "Awards"}, "items": items}, notes=notes
        )


class AwardsPlugin(ListPlugin):
    name: str = "awards"
    verbose_name: str = "Awards"
    capabilities: tuple[str, ...] = ("awards", "cv")
    inline: ListInline
    flat_form_class = AwardsFlatForm
    sort_by_reverse_position: bool = False

    @staticmethod
    def get_form_classes() -> dict[str, Type[forms.Form]]:
        return {"item": AwardsItemForm, "flat": AwardsFlatForm}

    def get_structured_data(self, resume) -> dict:
        items = self.items_ordered_by_position(self.get_data(resume).get("items", []))
        return {
            "awards": [
                {
                    "title": item.get("title", ""),
                    "project": item.get("project", ""),
                    "awarder": item.get("awarder", ""),
                    "year": item.get("year", ""),
                }
                for item in items
            ]
        }

    def get_document_section(self, resume) -> Section:
        data = self.get_data(resume)
        entries = [
            Entry(
                id=item.get("id", ""),
                title=item.get("title", ""),
                subtitle=", ".join(
                    filter(
                        None,
                        (
                            plain_line(item.get("awarder")),
                            plain_line(item.get("project")),
                        ),
                    )
                ),
                period=item.get("year", ""),
            )
            for item in self.items_ordered_by_position(data.get("items", []))
        ]
        return Section(title=section_title(self, data), entries=entries)

    def get_export_adapters(self) -> dict:
        return {"json_resume": AwardsJsonResumeAdapter()}

    def get_import_adapters(self) -> dict:
        return {"json_resume": AwardsJsonResumeAdapter()}
