from typing import Type, Any, cast

from django import forms
from django.http import HttpRequest

from .badges import BadgesField, display_badges, editor_badges_json

from .base import (
    ListPlugin,
    ListItemFormMixin,
    ListInline,
    ListThemedTemplates,
    ThemedTemplates,
    ContextDict,
)

from ..theme_names import is_valid_theme_name
from .descriptions import DescriptionField, prepare_description, render_description
from ..markdown import safe_link_url
from ..interchange.pointer import get_pointer
from ..interchange.protocols import AdapterExport, AdapterImport
from ..formats.json_resume.dates import is_valid_resume_date
from ..formats.json_resume.mapping import (
    description_with_highlights,
    unimported_item_fields,
)

WORK_IMPORTED_KEYS = (
    "name",
    "url",
    "position",
    "summary",
    "highlights",
    "startDate",
    "endDate",
)


class TimelineJsonResumeAdapter:
    owned_paths = ("/work",)
    multivalued_paths = ("/work",)

    def export(self, facts: dict) -> AdapterExport:
        work: list[dict] = []
        notes = list(facts.get("badge_notes", []))
        for item in facts.get("work", []):
            entry: dict[str, object] = {}
            if item.get("company_name"):
                entry["name"] = item["company_name"]
            if item.get("company_url"):
                entry["url"] = item["company_url"]
            if item.get("role"):
                entry["position"] = item["role"]
            if item.get("description"):
                entry["summary"] = item["description"]
            highlights = [
                badge
                for badge in display_badges(
                    item.get("badges", []), notes=notes, field="work.badges"
                )
                if badge
            ]
            if highlights:
                entry["highlights"] = highlights
            for json_key, fact_key, label in (
                ("startDate", "start", "start date"),
                ("endDate", "end", "end date"),
            ):
                value = item.get(fact_key, "")
                if not value:
                    continue
                if is_valid_resume_date(value):
                    entry[json_key] = value
                else:
                    company = item.get("company_name", "?")
                    notes.append(
                        f"work item {company!r} {label} {value!r} is not a valid "
                        "date; not exported"
                    )
            if entry:
                work.append(entry)
        contributions = [("/work", work)] if work else []
        return AdapterExport(contributions=contributions, notes=notes)

    source_paths = ("/work",)

    def import_data(self, document: dict) -> AdapterImport:
        work = get_pointer(document, "/work", []) or []
        items = []
        notes: list[str] = []
        entries = [item for item in work if isinstance(item, dict)]
        for index, entry in enumerate(entries):
            notes.extend(
                unimported_item_fields(
                    f"work entry {entry.get('name') or '?'!r}",
                    entry,
                    WORK_IMPORTED_KEYS,
                )
            )
            items.append(
                {
                    "id": f"json-resume-work-{index + 1}",
                    "company_name": entry.get("name", ""),
                    "company_url": entry.get("url", ""),
                    "role": entry.get("position", ""),
                    "description": description_with_highlights(
                        entry.get("summary", ""),
                        entry.get("highlights", []),
                    ),
                    "start": entry.get("startDate", ""),
                    "end": entry.get("endDate", ""),
                    "badges": [],
                    # The page lists the highest position first.
                    "position": len(entries) - 1 - index,
                }
            )
        if not items:
            return AdapterImport(plugin_data={}, notes=notes)
        return AdapterImport(
            plugin_data={"flat": {"title": "Work Experience"}, "items": items},
            notes=[
                "JSON Resume /work imported into employed_timeline; portable "
                "JSON Resume cannot distinguish freelance and employed timelines",
                *notes,
            ],
        )


class TimelineThemedTemplates(ListThemedTemplates):
    """
    Handle the template paths for the timeline plugin. This is a special case, because
    there are plugins with different names that use the same templates. So we need to
    override the plugin name in the template path.
    """

    def get_template_path(self, template_name: str) -> str:
        template_name = self.template_names[template_name]
        theme = self.theme if is_valid_theme_name(self.theme) else "plain"
        return f"django_resume/plugins/timelines/{theme}/{template_name}"


class TimelineItemForm(ListItemFormMixin, forms.Form):
    role = forms.CharField(widget=forms.TextInput())
    company_url = forms.URLField(
        widget=forms.URLInput(), required=False, assume_scheme="https"
    )
    company_name = forms.CharField(widget=forms.TextInput(), max_length=50)
    description = DescriptionField()
    start = forms.CharField(widget=forms.TextInput(), required=False)
    end = forms.CharField(widget=forms.TextInput(), required=False)
    initial_badges = [
        "Some Badge",
    ]
    badges = BadgesField(
        widget=forms.TextInput(), required=False, initial=initial_badges
    )
    position = forms.IntegerField(widget=forms.NumberInput(), required=False)
    initial: dict[str, Any]

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.set_initial_position()
        self.description_display_html = prepare_description(self)

    def badges_as_json(self) -> str:
        return editor_badges_json(self)

    @staticmethod
    def get_initial() -> dict[str, Any]:
        """Just some default values."""
        return {
            "company_name": "company_name",
            "company_url": "https://example.com",
            "role": "role",
            "start": "start",
            "end": "end",
            "description": "description",
            "badges": TimelineItemForm.initial_badges,
        }

    def set_context(self, item: dict, context: dict[str, Any]) -> dict[str, Any]:
        context["entry"] = {
            "id": item["id"],
            "company_url": safe_link_url(str(item["company_url"] or "")),
            "company_name": item["company_name"],
            "role": item["role"],
            "start": item["start"],
            "end": item["end"],
            "description": render_description(item["description"]),
            "badges": item["badges"],
            "edit_url": context["edit_url"],
            "delete_url": context["delete_url"],
        }
        return context

    @staticmethod
    def get_max_position(items) -> int:
        """Return the maximum position value from the existing items."""
        positions = [item.get("position", 0) for item in items]
        return max(positions) if positions else -1

    def set_initial_position(self) -> None:
        """Set the position to the next available position."""
        if "position" not in self.initial:
            self.initial["position"] = self.get_max_position(self.existing_items) + 1

    def clean_position(self) -> int:
        position = self.cleaned_data.get("position", 0) or 0
        if position < 0:
            raise forms.ValidationError("Position must be a positive integer.")
        for item in self.existing_items:
            if item["id"] == self.cleaned_data["id"]:
                # updating the existing item, so we can skip checking its position
                continue
            if item.get("position") == position:
                return self.resolve_taken_position(
                    self.get_max_position(self.existing_items) + 1
                )
        return position


class TimelineFlatForm(forms.Form):
    title = forms.CharField(
        widget=forms.TextInput(), required=False, max_length=50, initial="Timeline"
    )

    @staticmethod
    def set_context(item: dict, context: dict[str, Any]) -> dict[str, Any]:
        context["timeline"] = {"title": item.get("title", "")}
        context["timeline"]["edit_flat_url"] = context["edit_flat_url"]
        return context


class TimelineMixin:
    name: str
    verbose_name: str
    inline: ListInline
    template_class: type[ThemedTemplates] = TimelineThemedTemplates
    link_fields: tuple[str, ...] = ("company_url",)

    @staticmethod
    def get_form_classes() -> dict[str, Type[forms.Form]]:
        return {"item": TimelineItemForm, "flat": TimelineFlatForm}

    def get_context(
        self,
        _request: HttpRequest,
        plugin_data: dict,
        resume_pk: int,
        *,
        context: ContextDict,
        edit: bool = False,
        theme: str = "plain",
    ) -> ContextDict:
        list_plugin = cast(ListPlugin, self)
        context = ListPlugin.get_context(
            list_plugin,
            _request,
            plugin_data,
            resume_pk,
            context=context,
            edit=edit,
            theme=theme,
        )
        # Convert only the detached display records, preserving source Markdown.
        for item in context["ordered_entries"]:
            item["description"] = render_description(item["description"])
        return context

    def get_structured_data(self, resume) -> dict:
        list_plugin = cast(ListPlugin, self)
        data = list_plugin.get_data(resume)
        work: list[dict] = []
        notes: list[str] = []
        for index, item in enumerate(data.get("items", [])):
            badges = display_badges(
                item.get("badges", []),
                notes=notes,
                field=f"{list_plugin.name}.items[{index}].badges",
            )
            work.append(
                {
                    "company_name": item.get("company_name", ""),
                    "company_url": item.get("company_url", ""),
                    "role": item.get("role", ""),
                    "description": item.get("description", ""),
                    "start": item.get("start", ""),
                    "end": item.get("end", ""),
                    "badges": badges,
                    "position": item.get("position", 0),
                }
            )
        work = list_plugin.items_ordered_by_position(
            work, reverse=list_plugin.sort_by_reverse_position
        )
        facts: dict = {"work": work}
        if notes:
            facts["badge_notes"] = notes
        return facts

    def get_export_adapters(self) -> dict:
        return {"json_resume": TimelineJsonResumeAdapter()}


class FreelanceTimelinePlugin(TimelineMixin, ListPlugin):
    name = "freelance_timeline"
    verbose_name = "Freelance Timeline"
    capabilities: tuple[str, ...] = ("experience", "cv")

    def get_import_adapters(self) -> dict:
        return {}


class EmployedTimelinePlugin(TimelineMixin, ListPlugin):
    name = "employed_timeline"
    verbose_name = "Employed Timeline"
    capabilities: tuple[str, ...] = ("experience", "cv")

    def get_import_adapters(self) -> dict:
        return {"json_resume": TimelineJsonResumeAdapter()}
