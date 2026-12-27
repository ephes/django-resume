from typing import Type

from django import forms
from django.utils.translation import gettext_noop

from .base import ListPlugin, ListItemFormMixin, ListInline, ContextDict
from ..formats.document.content import Entry, Section, section_title
from ..interchange.pointer import get_pointer
from ..interchange.protocols import AdapterExport, AdapterImport
from ..formats.json_resume.mapping import unimported_item_fields

LANGUAGE_IMPORTED_KEYS = ("language", "fluency")


DEFAULT_LEVEL = 80


def _stored_position(value: object) -> int | None:
    if type(value) is int and value >= 0:
        return value
    return None


class LanguagesItemForm(ListItemFormMixin, forms.Form):
    name = forms.CharField(widget=forms.TextInput())
    level = forms.IntegerField(
        widget=forms.NumberInput(attrs={"min": 0, "max": 100}),
        min_value=0,
        max_value=100,
    )
    note = forms.CharField(widget=forms.TextInput(), required=False, max_length=50)
    position = forms.IntegerField(
        widget=forms.NumberInput(), required=False, min_value=0
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.set_initial_position()

    @staticmethod
    def get_initial() -> ContextDict:
        return {"name": "Language", "level": DEFAULT_LEVEL, "note": ""}

    def set_context(self, item: dict, context: ContextDict) -> ContextDict:
        context["language"] = {
            "id": item.get("id"),
            "name": item["name"],
            "level": item["level"],
            "note": item.get("note", ""),
            "edit_url": context.get("edit_url"),
            "delete_url": context.get("delete_url"),
        }
        return context

    @staticmethod
    def get_max_position(items: list[dict]) -> int:
        return max(
            (
                position
                for item in items
                if (position := _stored_position(item.get("position"))) is not None
            ),
            default=-1,
        )

    def set_initial_position(self) -> None:
        if _stored_position(self.initial.get("position")) is None:
            self.initial = {
                **self.initial,
                "position": self.get_max_position(self.existing_items) + 1,
            }

    def clean_position(self) -> int:
        # IntegerField also coerces decimal spellings such as "1.0".
        raw_position = self["position"].data
        if raw_position is None or raw_position == "":
            position = 0
        elif type(raw_position) is int or (
            isinstance(raw_position, str)
            and raw_position.strip().removeprefix("+").isdecimal()
        ):
            position = self.cleaned_data["position"]
        else:
            raise forms.ValidationError("Position must be a non-negative integer.")
        for item in self.existing_items:
            if item["id"] == self.cleaned_data["id"]:
                continue
            if _stored_position(item.get("position")) == position:
                return self.resolve_taken_position(
                    self.get_max_position(self.existing_items) + 1
                )
        return position


class LanguagesFlatForm(forms.Form):
    title = forms.CharField(
        widget=forms.TextInput(),
        required=False,
        max_length=50,
        initial=gettext_noop("Languages"),
    )

    @staticmethod
    def set_context(item: dict, context: ContextDict) -> ContextDict:
        context["languages"] = {"title": item.get("title", "")}
        context["languages"]["edit_flat_url"] = context["edit_flat_url"]
        return context


class LanguagesJsonResumeAdapter:
    """
    JSON Resume describes fluency as free text, django-resume as a 0-100 level
    plus an optional note. Only the note maps to ``fluency``.
    """

    owned_paths = ("/languages",)
    multivalued_paths: tuple[str, ...] = ()

    def export(self, facts: dict) -> AdapterExport:
        languages: list[dict] = []
        notes: list[str] = []
        for item in facts.get("languages", []):
            if not item.get("name"):
                continue
            entry = {"language": item["name"]}
            if item.get("note"):
                entry["fluency"] = item["note"]
            languages.append(entry)
        if languages:
            notes.append("languages levels are not exported; only notes map to fluency")
        contributions = [("/languages", languages)] if languages else []
        return AdapterExport(contributions=contributions, notes=notes)

    source_paths = ("/languages",)

    def import_data(self, document: dict) -> AdapterImport:
        languages = get_pointer(document, "/languages", []) or []
        items = []
        notes = []
        entries = [item for item in languages if isinstance(item, dict)]
        named_entries = []
        for entry in entries:
            name = entry.get("language", "")
            if isinstance(name, str) and name.strip():
                named_entries.append(entry)
                notes.extend(
                    unimported_item_fields(
                        f"languages entry {name!r}", entry, LANGUAGE_IMPORTED_KEYS
                    )
                )
            else:
                # The item form requires a name and export skips nameless items.
                notes.append("languages entry without a language name is not imported")
        for position, entry in enumerate(named_entries):
            items.append(
                {
                    "id": f"json-resume-language-{position + 1}",
                    "name": entry["language"],
                    "level": DEFAULT_LEVEL,
                    "note": entry.get("fluency", ""),
                    "position": position,
                }
            )
        if not items:
            return AdapterImport(plugin_data={}, notes=notes)
        notes.append(f"languages levels defaulted to {DEFAULT_LEVEL}")
        return AdapterImport(
            plugin_data={"flat": {"title": "Languages"}, "items": items},
            notes=notes,
        )


class LanguagesPlugin(ListPlugin):
    name: str = "languages"
    verbose_name: str = "Languages"
    capabilities: tuple[str, ...] = ("languages", "cv")
    inline: ListInline
    flat_form_class = LanguagesFlatForm
    sort_by_reverse_position: bool = False

    @staticmethod
    def get_form_classes() -> dict[str, Type[forms.Form]]:
        return {"item": LanguagesItemForm, "flat": LanguagesFlatForm}

    def get_structured_data(self, resume) -> dict:
        items = self.items_ordered_by_position(self.get_data(resume).get("items", []))
        return {
            "languages": [
                {
                    "name": item.get("name", ""),
                    "level": item.get("level"),
                    "note": item.get("note", ""),
                }
                for item in items
            ]
        }

    def get_document_section(self, resume) -> Section:
        data = self.get_data(resume)
        entries = [
            Entry(
                id=item.get("id", ""),
                title=item.get("name", ""),
                subtitle=item.get("note", ""),
            )
            for item in self.items_ordered_by_position(data.get("items", []))
        ]
        return Section(title=section_title(self, data), entries=entries, inline=True)

    def get_export_adapters(self) -> dict:
        return {"json_resume": LanguagesJsonResumeAdapter()}

    def get_import_adapters(self) -> dict:
        return {"json_resume": LanguagesJsonResumeAdapter()}
