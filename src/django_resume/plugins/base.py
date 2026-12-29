import copy
import json
from typing import (
    Protocol,
    runtime_checkable,
    Callable,
    TypeAlias,
    Any,
    cast,
    TYPE_CHECKING,
    TypeVar,
)
from urllib.parse import unquote
from uuid import uuid4

from django import forms
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, HttpRequest
from django.shortcuts import render
from django.template import TemplateDoesNotExist
from django.template.loader import get_template
from django.urls import reverse, path, register_converter, URLPattern
from django.urls.converters import StringConverter
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from ..formats.json_resume.parsing import (
    MAX_INPUT_BYTES,
    JsonResumeImportError,
    load_document_bytes,
)
from ..markdown import (
    MAX_EDITOR_INPUT_CHARS,
    markdown_to_textarea_input,
    safe_link_url,
    textarea_input_to_html,
    textarea_input_to_markdown,
)
from ..images import ImageFormMixin as ImageFormMixin
from ..models import Resume
from ..theme_names import is_valid_theme_name
from .editing import (
    DELETE_REVISION_FIELD as DELETE_REVISION_FIELD,
    EDIT_REVISION_FIELD as EDIT_REVISION_FIELD,
    AdminEditorMixin,
    InlineEditorMixin,
    LockedResumeMutationMixin,
    edit_revision_claims as edit_revision_claims,
    forbid_anonymous_htmx,
    item_delete_is_current,
    set_edit_revision,
    signed_item_delete_url,
    valid_edit_form,
)

# Deleting an item changes data, so it must never be reachable via GET (Django
# skips the CSRF check for safe methods). htmx sends DELETE; POST is accepted for
# plain forms. Both methods go through the CSRF middleware.
require_delete_methods = require_http_methods(["POST", "DELETE"])


class ItemIdConverter(StringConverter):
    """
    Match any stored list item ID. A slash would end the path segment, so it is
    escaped here in addition to the quoting by ``reverse``.
    """

    def to_python(self, value: str) -> str:
        return unquote(value)

    def to_url(self, value: str) -> str:
        return str(value).replace("%", "%25").replace("/", "%2F")


register_converter(ItemIdConverter, "django_resume_item_id")

if TYPE_CHECKING:
    from ..formats.document.content import Section
    from ..interchange.protocols import ExportAdapter, ImportAdapter


URLPatterns: TypeAlias = list[URLPattern]
FormClasses: TypeAlias = dict[str, type[forms.Form]]
ContextDict: TypeAlias = dict[str, Any]


@runtime_checkable
class Plugin(Protocol):
    name: str
    verbose_name: str
    # Capability tags a page can select on (see ``ResumePage.section_names`` /
    # ``ByCapability``). Empty means the plugin is not advertised as selectable
    # content -- e.g. access-control or UI-control plugins.
    capabilities: tuple[str, ...]

    def get_admin_urls(self, admin_view: Callable) -> URLPatterns:
        """Return a list of urls that are used to manage the plugin data in the Django admin interface."""
        ...  # pragma: no cover

    def get_admin_link(self, resume_id: int) -> str:
        """Return a formatted html link to the main admin view for this plugin."""
        ...  # pragma: no cover

    def get_inline_urls(self) -> URLPatterns:
        """Return a list of urls that are used to manage the plugin data inline."""
        ...  # pragma: no cover

    def get_data(self, resume: Resume) -> dict:
        """Return the plugin data for a resume."""
        ...  # pragma: no cover

    def get_context(
        self,
        request: HttpRequest,
        plugin_data: dict,
        resume_pk: int,
        *,
        context: dict,
        edit: bool = False,
        theme: str = "plain",
    ) -> object:
        """Return the object which is stored in context for the plugin."""
        ...  # pragma: no cover

    def get_structured_data(self, resume: Resume) -> dict:
        """Return format-neutral, normalized facts for this resume."""
        ...  # pragma: no cover

    def get_export_adapters(self) -> dict[str, "ExportAdapter"]:
        """Return a map of format id -> export adapter for this plugin."""
        ...  # pragma: no cover

    def get_import_adapters(self) -> dict[str, "ImportAdapter"]:
        """Return a map of format id -> import adapter for this plugin."""
        ...  # pragma: no cover


class PluginData:
    """Where a plugin keeps its data in ``Resume.plugin_data``."""

    def __init__(self, *, plugin_name: str) -> None:
        self.plugin_name = plugin_name

    def get_data(self, resume: Resume) -> dict:
        return resume.plugin_data.get(self.plugin_name, {})

    def set_data(self, resume: Resume, data: dict) -> Resume:
        if not resume.plugin_data:
            resume.plugin_data = {}
        resume.plugin_data[self.plugin_name] = data
        return resume


class SimpleData(PluginData):
    def create(self, resume: Resume, data: dict) -> Resume:
        return self.set_data(resume, data)

    def update(self, resume: Resume, data: dict) -> Resume:
        return self.set_data(resume, data)


class EditorTextField(forms.CharField):
    """Multi-line text submitted as editor input (see
    ``markdown_to_textarea_input``).

    The submitted value is decoded to the stored literal text before required,
    length and custom validation. ``max_length`` limits what is stored rather
    than its entity-escaped encoding, and the cleaned value is the stored text.
    """

    widget = forms.Textarea
    _stored: tuple[str, str] | None = None

    def widget_attrs(self, widget: forms.Widget) -> dict[str, Any]:
        # The encoded value can be longer than the text it stands for; a
        # browser-side maxlength would count the encoding.
        attrs = super().widget_attrs(widget)
        attrs.pop("maxlength", None)
        attrs.pop("minlength", None)
        return attrs

    def clean(self, value: Any) -> str:
        if isinstance(value, str) and len(value) > MAX_EDITOR_INPUT_CHARS:
            raise forms.ValidationError(
                "Editor input exceeds 2097152 character limit", code="max_editor_input"
            )
        if self._stored is not None and value == self._stored[0]:
            text = self._stored[1]
        else:
            try:
                text = textarea_input_to_markdown(self.to_python(value) or "")
            except ValueError as error:
                raise forms.ValidationError(
                    str(error), code="max_editor_input"
                ) from error
        self.validate(text if text.strip() else "")
        self.run_validators(text)
        return text


def prepare_editor_text(form: forms.Form, name: str) -> str:
    """Set up the encoded initial value and return safe contenteditable HTML."""
    field = cast(EditorTextField, form.fields[name])
    stored = form.initial.get(name, "")
    encoded = markdown_to_textarea_input(stored)
    field._stored = (encoded, stored)
    # The caller may still need the original data to verify its edit revision.
    form.initial = {**form.initial, name: encoded}
    submitted = form[name].value() or ""
    if submitted == encoded and len(encoded) <= MAX_EDITOR_INPUT_CHARS:
        return encoded
    return textarea_input_to_html(submitted)


class StrictObjectJSONField(forms.JSONField):
    def to_python(self, value: Any) -> Any:
        try:
            if not isinstance(value, str):
                value = json.dumps(value, allow_nan=False)
            # Check characters first to avoid encoding an arbitrarily large input.
            if len(value) > MAX_INPUT_BYTES:
                raise forms.ValidationError("JSON object exceeds 2097152 bytes.")
            return load_document_bytes(value.encode("utf-8"))
        except (JsonResumeImportError, ValueError, TypeError) as exc:
            message = (
                "Enter a valid JSON."
                if str(exc).startswith("Invalid JSON:")
                else str(exc)[:256]
            )
            raise forms.ValidationError(message) from exc


class SimpleJsonForm(forms.Form):
    # Let {} reach object validation; missing/blank values are rejected there.
    plugin_data = StrictObjectJSONField(widget=forms.Textarea, required=False)


class SimpleEditorMixin(LockedResumeMutationMixin):
    """Editing the one form of a simple plugin, in the admin and inline."""

    plugin_name: str
    form_class: type[forms.Form]
    data: SimpleData

    def get_form_initial(self, plugin_data: dict) -> dict:
        return plugin_data

    def build_form(
        self,
        resume: Resume,
        plugin_data: dict,
        post_url: str,
        *,
        submitted: HttpRequest | None = None,
    ) -> forms.Form:
        """Return the form for ``plugin_data``, bound to what a request submitted."""
        # An unbound form gets no positional arguments: plugin forms may tell a
        # submission by them.
        bound = (submitted.POST, submitted.FILES) if submitted else ()
        form_class: Any = self.form_class
        form = form_class(*bound, initial=self.get_form_initial(plugin_data))
        set_edit_revision(form, resume, self.plugin_name, "simple", plugin_data)
        setattr(form, "post_url", post_url)  # make mypy happy
        return form


class SimpleAdmin(AdminEditorMixin, SimpleEditorMixin):
    admin_template = "django_resume/admin/simple_plugin_admin_view.html"
    change_form = "django_resume/admin/simple_plugin_admin_form.html"

    def __init__(
        self,
        *,
        plugin_name: str,
        plugin_verbose_name,
        form_class: type[forms.Form],
        data: SimpleData,
    ):
        self.plugin_name = plugin_name
        self.plugin_verbose_name = plugin_verbose_name
        self.form_class = form_class
        self.data = data

    def get_form_initial(self, plugin_data: dict) -> dict:
        # SimpleJsonForm edits all plugin data in its one JSONField.
        if self.form_class == SimpleJsonForm:
            return {"plugin_data": plugin_data}
        return plugin_data

    def get_change_post_url(self, resume_id: int) -> str:
        return reverse(
            f"admin:{self.plugin_name}-admin-post", kwargs={"resume_id": resume_id}
        )

    def get_change_view(self, request: HttpRequest, resume_id: int) -> HttpResponse:
        """
        Return the main admin view for this plugin. This view should display a form
        to edit the plugin data.
        """
        resume = self.get_resume_or_error(request, resume_id)
        form = self.build_form(
            resume, self.data.get_data(resume), self.get_change_post_url(resume.pk)
        )
        context = {
            **self.get_change_context(resume),
            "form": form,
            "form_template": self.change_form,
        }
        return render(request, self.admin_template, context)

    def post_view(self, request: HttpRequest, resume_id: int) -> HttpResponse:
        """
        Handle post requests to update the plugin data and returns either the main template or
        the form with errors.
        """
        with self.locked_form_save(request, resume_id) as (resume, saving):
            # Validate against the locked, stored data: fields like an image
            # upload fall back to their initial value when nothing is posted,
            # so without it a save would drop the stored image.
            form = self.build_form(
                resume,
                dict(self.data.get_data(resume)),
                self.get_change_post_url(resume.pk),
                submitted=request,
            )
            saving.append(form)
            if valid_edit_form(form):
                plugin_data = form.cleaned_data
                if self.form_class == SimpleJsonForm:
                    plugin_data = plugin_data["plugin_data"]
                resume = self.data.update(resume, plugin_data)
                self.save_plugin_data(resume)
                set_edit_revision(
                    form,
                    resume,
                    self.plugin_name,
                    "simple",
                    self.data.get_data(resume),
                    refresh=True,
                )
        return render(request, self.change_form, {"form": form})

    def get_urls(self, admin_view: Callable) -> URLPatterns:
        """
        This method should return a list of urls that are used to manage the
        plugin data in the admin interface.
        """
        plugin_name = self.plugin_name
        urls = [
            path(
                f"<int:resume_id>/plugin/{plugin_name}/change/",
                forbid_anonymous_htmx(
                    login_required(admin_view(require_GET(self.get_change_view)))
                ),
                name=f"{plugin_name}-admin-change",
            ),
            path(
                f"<int:resume_id>/plugin/{plugin_name}/post/",
                forbid_anonymous_htmx(
                    login_required(admin_view(require_POST(self.post_view)))
                ),
                name=f"{plugin_name}-admin-post",
            ),
        ]
        return urls


ThemedTemplatesT = TypeVar("ThemedTemplatesT", bound="ThemedTemplates")


class ThemedTemplates:
    """
    Manages template paths for a plugin with theme-based customization.

    By default, it uses the "plain" theme, but the theme and plugin name can be set
    during initialization or later. Template paths are dynamically constructed
    based on the plugin name, theme, and provided template names.

    Additionally, the template paths are stored as attributes using `setattr`,
    making them directly accessible in Django templates, e.g., `templates.main`.

    Attributes:
        plugin_name: The name of the plugin, default is "simple_plugin".
        template_names: A dictionary mapping template types to file names.
        theme: The current theme, default is "plain".
    """

    def __init__(
        self,
        *,
        plugin_name: str = "simple_plugin",
        template_names: dict[str, str] | None = None,
        theme: str = "plain",
    ):
        if template_names is None:
            template_names = self.get_default_template_names()
        self.template_names = template_names
        self.theme = theme
        self.plugin_name = plugin_name
        self.set_plugin_name_and_theme(plugin_name, theme)

    @staticmethod
    def get_default_template_names() -> dict[str, str]:
        return {}

    def get_template_path(self, template_name: str) -> str:
        assert self.template_names is not None  # type guard
        template_name = self.template_names[template_name]
        theme = self.theme if is_valid_theme_name(self.theme) else "plain"
        return f"django_resume/plugins/{self.plugin_name}/{theme}/{template_name}"

    def set_plugin_name_and_theme(self, plugin_name: str, theme: str):
        self.plugin_name = plugin_name
        self.theme = theme
        assert self.template_names is not None  # type guard
        for attr_name in self.template_names.keys():
            setattr(self, attr_name, self.get_template_path(attr_name))

    def for_theme(self: ThemedTemplatesT, theme: str) -> ThemedTemplatesT:
        """
        Return a copy of these templates that resolves paths for ``theme``.

        Plugins are registered once and shared by all requests, so rendering must
        never change the theme of the plugin's own ``templates`` object.
        """
        templates = copy.copy(self)
        templates.set_plugin_name_and_theme(self.plugin_name, theme)
        return templates

    def __getattr__(self, item: str) -> str:
        """This is mainly to make mypy happy"""
        # look up template_names via __dict__ to avoid recursing on instances
        # that are not fully initialized yet (e.g. while being copied)
        if item in self.__dict__.get("template_names", {}):
            return self.get_template_path(item)
        raise AttributeError(
            f"'{self.__class__.__name__}' object has no attribute '{item}'"
        )


class SimpleTemplateName:
    def __init__(self, template_name: str):
        if template_name not in ["main", "form"]:
            raise ValueError("template_type must be 'main' or 'form'")
        self.template_name = template_name

    @property
    def is_form(self) -> bool:
        return self.template_name == "form"

    def __repr__(self):
        return self.template_name


class SimpleThemedTemplates(ThemedTemplates):
    """Handle template paths for SimplePlugin instances."""

    @staticmethod
    def get_default_template_names() -> dict[str, str]:
        return {"main": "content.html", "form": "form.html"}

    def render_via_path(
        self, request: HttpRequest, template_name: SimpleTemplateName, context: dict
    ) -> HttpResponse:
        template = self.form if template_name.is_form else self.main
        return render(request, template, context)

    def render(
        self, request: HttpRequest, template_name: SimpleTemplateName, context: dict
    ) -> HttpResponse:
        return self.render_via_path(request, template_name, context)


def get_current_theme(resume: Resume) -> str:
    return resume.plugin_data.get("theme", {}).get("name", "plain")


def _template_exists(name: str) -> bool:
    try:
        get_template(name)
    except (TemplateDoesNotExist, OSError, ValueError):
        return False
    return True


def resolve_fragment_templates(
    templates: ThemedTemplatesT, resume: Resume, template_name: str
) -> ThemedTemplatesT:
    """
    Templates for rendering the ``template_name`` fragment of ``resume``.

    Uses the resume's current theme when that theme ships the fragment, and
    otherwise falls back to ``plain`` -- the fragment-level counterpart of
    :func:`django_resume.pages.base.resolve_page_theme`. The returned object is a
    fresh copy, so concurrent requests for resumes with different themes never
    see each other's theme.
    """
    theme = resume.current_theme
    if theme != "plain":
        themed = templates.for_theme(theme)
        if _template_exists(themed.get_template_path(template_name)):
            return themed
    return templates.for_theme("plain")


class SimpleInline(InlineEditorMixin, SimpleEditorMixin):
    def __init__(
        self,
        *,
        plugin_name: str,
        plugin_verbose_name: str,
        form_class: type[forms.Form],
        data: SimpleData,
        templates: SimpleThemedTemplates,
        get_context: Callable,
    ):
        self.plugin_name = plugin_name
        self.plugin_verbose_name = plugin_verbose_name
        self.form_class = form_class
        self.data = data
        self.templates = templates
        self.get_context = get_context

    def get_edit_url(self, resume_id: int) -> str:
        return reverse(
            f"django_resume:{self.plugin_name}-edit", kwargs={"resume_id": resume_id}
        )

    def get_post_url(self, resume_id: int) -> str:
        return reverse(
            f"django_resume:{self.plugin_name}-post", kwargs={"resume_id": resume_id}
        )

    def get_edit_view(self, request: HttpRequest, resume_id: int) -> HttpResponse:
        """Return the inline edit form for the plugin."""
        resume = self.get_resume_or_error(request, resume_id)
        templates = resolve_fragment_templates(self.templates, resume, "form")
        form = self.build_form(
            resume, self.data.get_data(resume), self.get_post_url(resume.pk)
        )
        return templates.render(request, SimpleTemplateName("form"), {"form": form})

    def post_view(self, request: HttpRequest, resume_id: int) -> HttpResponse:
        """
        Handle post requests to update the plugin data and returns either the main template or
        the form with errors.
        """
        with self.locked_form_save(request, resume_id) as (resume, saving):
            form = self.build_form(
                resume,
                self.data.get_data(resume),
                self.get_post_url(resume.pk),
                submitted=request,
            )
            saving.append(form)
            context: dict[str, Any] = {"form": form}
            if not valid_edit_form(form):
                # render the form again with errors
                templates = resolve_fragment_templates(self.templates, resume, "form")
                return templates.render(request, SimpleTemplateName("form"), context)
            # update the plugin data and render the main template
            resume = self.data.update(resume, form.cleaned_data)
            self.save_plugin_data(resume)
            templates = resolve_fragment_templates(self.templates, resume, "main")
            context[self.plugin_name] = self.get_context(
                # passing the theme is really important!
                request,
                self.data.get_data(resume),
                resume.pk,
                context=context,
                theme=templates.theme,
            )
            context["show_edit_button"] = True
            context[self.plugin_name]["edit_url"] = self.get_edit_url(resume.pk)
            return templates.render(request, SimpleTemplateName("main"), context)

    def get_urls(self) -> URLPatterns:
        """
        Return a list of urls that are used to manage the plugin data inline.
        """
        plugin_name = self.plugin_name
        urls: URLPatterns = [
            # flat
            path(
                f"<int:resume_id>/plugin/{plugin_name}/edit/",
                forbid_anonymous_htmx(login_required(require_GET(self.get_edit_view))),
                name=f"{plugin_name}-edit",
            ),
            path(
                f"<int:resume_id>/plugin/{plugin_name}/edit/post/",
                forbid_anonymous_htmx(login_required(require_POST(self.post_view))),
                name=f"{plugin_name}-post",
            ),
        ]
        return urls


class PluginMethodsMixin:
    """The protocol methods simple and list plugins answer in the same way."""

    data: Any
    admin: Any
    inline: Any

    def get_admin_urls(self, admin_view: Callable) -> URLPatterns:
        return self.admin.get_urls(admin_view)

    def get_admin_link(self, resume_id: int | None) -> str:
        if resume_id is None:
            return ""
        return self.admin.get_admin_link(resume_id)

    def get_inline_urls(self) -> URLPatterns:
        return self.inline.get_urls()

    def get_data(self, resume: Resume) -> dict:
        return self.data.get_data(resume)

    def get_structured_data(self, resume: Resume) -> dict:
        """Format-neutral, normalized facts for export. Default: no facts."""
        return {}

    def get_export_adapters(self) -> dict[str, "ExportAdapter"]:
        """Map of format id -> export adapter. Default: none."""
        return {}

    def get_import_adapters(self) -> dict[str, "ImportAdapter"]:
        """Map of format id -> import adapter. Default: none."""
        return {}

    def get_document_section(self, resume: Resume) -> "Section | None":
        """The part of this plugin in Word and PDF documents. Default: none."""
        return None


class SimplePlugin(PluginMethodsMixin):
    """
    A simple plugin that only stores a json serializable dict of data. It's simple,
    because there is only one form for the plugin data and no items with IDs or other
    complex logic.
    """

    name = "simple_plugin"
    verbose_name = "Simple Plugin"
    capabilities: tuple[str, ...] = ()
    template_class: type[ThemedTemplates] = SimpleThemedTemplates
    data: SimpleData
    admin: SimpleAdmin
    inline: SimpleInline
    init_hooks: list[Callable] = []

    def __init__(self):
        super().__init__()
        # Initialize _init_hooks as a per-class attribute to avoid sharing hooks
        # between different plugin classes. Each dynamically created plugin class
        # gets its own hook list.
        if not hasattr(self.__class__, "_init_hooks"):
            self.__class__._init_hooks = []
        self.data = data = SimpleData(plugin_name=self.name)
        self.templates = self.template_class(
            plugin_name=self.name,
            template_names={"main": "content.html", "form": "form.html"},
        )
        self.admin = SimpleAdmin(
            plugin_name=self.name,
            plugin_verbose_name=self.verbose_name,
            form_class=self.get_admin_form_class(),
            data=data,
        )
        self.inline = SimpleInline(
            plugin_name=self.name,
            plugin_verbose_name=self.verbose_name,
            form_class=self.get_inline_form_class(),
            data=data,
            templates=self.templates,
            get_context=self.get_context,
        )
        # Execute initialization hooks specific to this plugin class.
        # Using getattr with default [] to handle cases where _init_hooks wasn't set.
        for hook in getattr(self.__class__, "_init_hooks", []):
            hook(self)

    def get_prompt(self) -> str:
        """Implement this method to return the prompt for the plugin."""
        import textwrap

        if hasattr(self, "prompt"):
            cleaned_prompt = textwrap.dedent(self.prompt).strip()
            formatted_prompt = textwrap.fill(cleaned_prompt, width=80)
            return formatted_prompt
        return "Edit me!"

    def get_llm_context(self):
        return {
            "prompt": self.get_prompt(),
        }

    # plugin protocol methods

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
        """This method returns the context of the plugin for inline editing."""
        uses_initial_data = plugin_data == {}
        if uses_initial_data:
            # no data yet, use initial data from inline form
            form = self.get_inline_form_class()()
            initial_values = {
                field_name: form.get_initial_for_field(field, field_name)
                for field_name, field in form.fields.items()
            }
            plugin_data = initial_values

        context.update(plugin_data)
        # Themes can hide a section from visitors until something is saved.
        context["uses_initial_data"] = uses_initial_data
        context["edit_url"] = self.inline.get_edit_url(resume_pk)
        context["show_edit_button"] = edit
        context["templates"] = self.templates.for_theme(theme)
        return context

    def get_admin_form_class(self) -> type[forms.Form]:
        """Set admin_form_class attribute or overwrite this method."""
        if hasattr(self, "admin_form_class"):
            return self.admin_form_class
        return SimpleJsonForm  # default

    def get_inline_form_class(self) -> type[forms.Form]:
        """Set inline_form_class attribute or overwrite this method."""
        if hasattr(self, "inline_form_class"):
            return self.inline_form_class
        return SimpleJsonForm  # default


class ListItemFormMixin(forms.Form):
    # Imported IDs may start or end with spaces and must still match their item.
    id = forms.CharField(widget=forms.HiddenInput(), required=False, strip=False)

    def __init__(self, *args, **kwargs):
        self.resume = kwargs.pop("resume")
        self.existing_items = kwargs.pop("existing_items", [])
        super().__init__(*args, **kwargs)

    @property
    def is_new(self) -> bool:
        """Used to determine if the form is for a new item or an existing one."""
        if self.is_bound:
            return False
        return not self.initial.get("id", False)

    @property
    def item_id(self) -> str:
        """
        Use an uuid for the item id if there is no id in the initial data. This is to
        allow the htmx delete button to work even when there are multiple new item
        forms on the page.
        """
        if self.is_bound:
            return str(self.cleaned_data.get("id", uuid4()))
        initial = cast(dict[str, Any], self.initial)
        if initial.get("id") is None:
            initial["id"] = str(uuid4())
        return initial["id"]

    def resolve_taken_position(self, next_position: int) -> int:
        """
        Return ``next_position`` for a new item, because several add forms can be
        open with the same proposed position. Moving an existing item to the
        position of another one stays an error, but imported items can share a
        position and keep it while other fields change.
        """
        item_id = self.cleaned_data.get("id")
        position = self.cleaned_data.get("position") or 0
        for item in self.existing_items:
            if item["id"] == item_id:
                if item.get("position") == position:
                    return position
                raise forms.ValidationError(
                    f"Position must be unique - take {next_position} instead."
                )
        return next_position


class PositionedItemFormMixin(ListItemFormMixin):
    """
    An item form whose ``position`` field orders the list. New items are proposed
    the position after the last one, and no two items share a position.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.set_initial_position()

    @staticmethod
    def get_max_position(items: list[dict]) -> int:
        """Return the maximum position value from the existing items."""
        positions = [item.get("position", 0) for item in items]
        return max(positions) if positions else -1

    def set_initial_position(self) -> None:
        """Set the position to the next available position."""
        initial = cast(dict[str, Any], self.initial)
        if "position" not in initial:
            initial["position"] = self.get_max_position(self.existing_items) + 1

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


class ListThemedTemplates(ThemedTemplates):
    """Handle Template paths for ListPlugin instances."""

    @staticmethod
    def get_default_template_names() -> dict[str, str]:
        return {
            "main": "content.html",
            "flat": "flat.html",
            "flat_form": "flat_form.html",
            "item": "item.html",
            "item_form": "item_form.html",
        }


class ListData(PluginData):
    """
    This class contains the logic of the list plugin concerned with the data handling.

    Simple crud operations are supported.
    """

    # read
    def get_item_by_id(self, resume: Resume, item_id: str) -> dict | None:
        items = self.get_data(resume).get("items", [])
        for item in items:
            if item["id"] == item_id:
                return item
        return None

    # write
    def create(self, resume: Resume, data: dict) -> Resume:
        """Create an item in the items list of this plugin."""
        plugin_data = self.get_data(resume)
        plugin_data.setdefault("items", []).append(data)
        resume = self.set_data(resume, plugin_data)
        return resume

    def update(self, resume: Resume, data: dict) -> Resume:
        """Update an item in the items list of this plugin."""
        plugin_data = self.get_data(resume)
        items = plugin_data.get("items", [])
        for item in items:
            if item["id"] == data["id"]:
                item.update(data)
                break
        plugin_data["items"] = items
        return self.set_data(resume, plugin_data)

    def update_flat(self, resume: Resume, data: dict) -> Resume:
        """Update the flat data of this plugin."""
        plugin_data = self.get_data(resume)
        plugin_data["flat"] = data
        return self.set_data(resume, plugin_data)

    def delete(self, resume: Resume, data: dict) -> Resume:
        """Delete an item from the items list of this plugin."""
        plugin_data = self.get_data(resume)
        items = plugin_data.get("items", [])
        for i, item in enumerate(items):
            if item["id"] == data["id"]:
                items.pop(i)
                break
        plugin_data["items"] = items
        return self.set_data(resume, plugin_data)


class ListEditorMixin(LockedResumeMutationMixin):
    """Editing the flat form and the items of a list plugin, in the admin and inline."""

    plugin_name: str
    form_classes: dict
    data: ListData

    def build_flat_form(
        self,
        resume: Resume,
        plugin_data: dict,
        post_url: str,
        *,
        submitted: HttpRequest | None = None,
    ) -> Any:
        """Return the form for the flat data, bound to what a request submitted."""
        flat = plugin_data.get("flat", {})
        bound = (submitted.POST, submitted.FILES) if submitted else ()
        form = self.form_classes["flat"](*bound, initial=flat)
        set_edit_revision(form, resume, self.plugin_name, "flat", flat)
        form.post_url = post_url
        return form

    def build_item_form(
        self,
        resume: Resume,
        plugin_data: dict,
        post_url: str,
        *,
        initial: dict,
        stored_item: dict | None,
    ) -> Any:
        """
        Return an unbound form for ``stored_item`` or, without one, for a new item.

        ``initial`` is copied, because item forms fill in missing values.
        """
        form = self.form_classes["item"](
            initial=copy.deepcopy(initial),
            resume=resume,
            existing_items=plugin_data.get("items", []),
        )
        set_edit_revision(
            form, resume, self.plugin_name, "item:" + form.item_id, stored_item
        )
        form.post_url = post_url
        return form

    def bind_item_form(
        self, request: HttpRequest, resume: Resume, post_url: str
    ) -> Any:
        """Bind the item form to the posted data and the stored item it may update."""
        item_id = request.POST.get("id", "")
        stored_item = self.data.get_item_by_id(resume, item_id)
        form = self.form_classes["item"](
            request.POST,
            request.FILES,
            initial=copy.deepcopy(stored_item),
            resume=resume,
            existing_items=self.data.get_data(resume).get("items", []),
        )
        set_edit_revision(
            form, resume, self.plugin_name, "item:" + item_id, stored_item
        )
        form.post_url = post_url
        return form

    def save_item(self, resume: Resume, form: Any) -> dict:
        """Store a valid item form as an update or a new item; return the stored item."""
        data = form.cleaned_data
        item_id = data.get("id") or ""
        if self.data.get_item_by_id(resume, item_id) is not None:
            resume = self.data.update(resume, data)
        else:
            item_id = data["id"] = item_id or str(uuid4())
            resume = self.data.create(resume, data)
            # A form shown again after creating the item now edits that item.
            form.data = form.data.copy()
            form.data["id"] = item_id
            if "position" in data:
                form.data["position"] = data["position"]
        self.save_plugin_data(resume)
        return cast(dict, self.data.get_item_by_id(resume, item_id))

    def delete_item_view(
        self, request: HttpRequest, resume_id: int, item_id: str
    ) -> HttpResponse:
        """Delete an item from the items list of this plugin."""
        with self.locked_resume(request, resume_id) as resume:
            item = self.data.get_item_by_id(resume, item_id)
            if not item_delete_is_current(request, resume, self.plugin_name, item):
                return HttpResponse(
                    "This item changed since you opened it. Reload the page before deleting it.",
                    status=409,
                )
            resume = self.data.delete(resume, {"id": item_id})
            self.save_plugin_data(resume)
        return HttpResponse(status=200)


class ListAdmin(AdminEditorMixin, ListEditorMixin):
    """
    This class contains the logic of the list plugin concerned with the Django admin interface.

    Simple crud operations are supported. Each item in the list is a json serializable
    dict and should have an "id" field.

    Why have an own class for this? Because the admin interface is different from the
    inline editing on the website itself. For example: the admin interface has a change
    view where all forms are displayed at once. Which makes sense, because the admin is
    for editing.
    """

    admin_change_form_template = (
        "django_resume/admin/list_plugin_admin_change_form_htmx.html"
    )
    admin_item_change_form_template = (
        "django_resume/admin/list_plugin_admin_item_form.html"
    )
    admin_flat_form_template = "django_resume/admin/list_plugin_admin_flat_form.html"

    def __init__(
        self,
        *,
        plugin_name: str,
        plugin_verbose_name,
        form_classes: dict,
        data: ListData,
    ) -> None:
        self.plugin_name = plugin_name
        self.plugin_verbose_name = plugin_verbose_name
        self.form_classes = form_classes
        self.data = data

    def get_change_flat_post_url(self, resume_id: int) -> str:
        """Used for create and update flat data."""
        return reverse(
            f"admin:{self.plugin_name}-admin-flat-post", kwargs={"resume_id": resume_id}
        )

    def get_change_item_post_url(self, resume_id: int) -> str:
        """Used for create and update item."""
        return reverse(
            f"admin:{self.plugin_name}-admin-item-post", kwargs={"resume_id": resume_id}
        )

    def get_delete_item_url(
        self, resume_id: int, item_id: str, *, item: dict | None = None
    ) -> str:
        """Supply the rendered item state to authorize deleting that revision."""
        url = reverse(
            f"admin:{self.plugin_name}-admin-item-delete",
            kwargs={"resume_id": resume_id, "item_id": item_id},
        )
        return (
            signed_item_delete_url(url, resume_id, self.plugin_name, item)
            if item is not None
            else url
        )

    def get_item_add_form_url(self, resume_id: int) -> str:
        """
        Returns the url of a view that returns a form to add a new item. The resume_id
        is needed to be able to add the right post url to the form.
        """
        return reverse(
            f"admin:{self.plugin_name}-admin-item-add", kwargs={"resume_id": resume_id}
        )

    # crud views

    def get_add_item_form_view(
        self, request: HttpRequest, resume_id: int
    ) -> HttpResponse:
        """Return a single empty form to add a new item."""
        resume = self.get_resume_or_error(request, resume_id)
        form = self.build_item_form(
            resume,
            self.data.get_data(resume),
            self.get_change_item_post_url(resume.pk),
            initial={},
            stored_item=None,
        )
        return render(request, self.admin_item_change_form_template, {"form": form})

    def get_change_view(self, request: HttpRequest, resume_id: int) -> HttpResponse:
        """Return the main admin view for this plugin."""
        resume = self.get_resume_or_error(request, resume_id)
        plugin_data = self.data.get_data(resume)
        item_forms = []
        for item in plugin_data.get("items", []):
            form = self.build_item_form(
                resume,
                plugin_data,
                self.get_change_item_post_url(resume.pk),
                initial=item,
                stored_item=item,
            )
            form.delete_url = self.get_delete_item_url(resume.pk, item["id"], item=item)
            item_forms.append(form)
        context = {
            **self.get_change_context(resume),
            "flat_form": self.build_flat_form(
                resume, plugin_data, self.get_change_flat_post_url(resume.pk)
            ),
            "add_item_form_url": self.get_item_add_form_url(resume.pk),
            "item_forms": item_forms,
        }
        return render(request, self.admin_change_form_template, context)

    def post_item_view(self, request: HttpRequest, resume_id: int) -> HttpResponse:
        """Handle post requests to create or update a single item."""
        with self.locked_form_save(request, resume_id) as (resume, saving):
            form = self.bind_item_form(
                request, resume, self.get_change_item_post_url(resume.pk)
            )
            saving.append(form)
            if valid_edit_form(form):
                item = self.save_item(resume, form)
                set_edit_revision(
                    form,
                    resume,
                    self.plugin_name,
                    "item:" + item["id"],
                    item,
                    refresh=True,
                )
                form.delete_url = self.get_delete_item_url(
                    resume.pk, item["id"], item=item
                )
            return render(request, self.admin_item_change_form_template, {"form": form})

    def post_flat_view(self, request: HttpRequest, resume_id: int) -> HttpResponse:
        """Handle post requests to update flat data."""
        with self.locked_form_save(request, resume_id) as (resume, saving):
            form = self.build_flat_form(
                resume,
                self.data.get_data(resume),
                self.get_change_flat_post_url(resume.pk),
                submitted=request,
            )
            saving.append(form)
            if valid_edit_form(form):
                resume = self.data.update_flat(resume, form.cleaned_data)
                self.save_plugin_data(resume)
                set_edit_revision(
                    form,
                    resume,
                    self.plugin_name,
                    "flat",
                    self.data.get_data(resume).get("flat", {}),
                    refresh=True,
                )
            return render(request, self.admin_flat_form_template, {"form": form})

    # urlpatterns

    def get_urls(self, admin_view: Callable) -> URLPatterns:
        """
        This method should return a list of urls that are used to manage the
        plugin data in the admin interface.
        """
        plugin_name = self.plugin_name
        urls = [
            path(
                f"<int:resume_id>/plugin/{plugin_name}/change/",
                forbid_anonymous_htmx(admin_view(require_GET(self.get_change_view))),
                name=f"{plugin_name}-admin-change",
            ),
            path(
                f"<int:resume_id>/plugin/{plugin_name}/item/post/",
                forbid_anonymous_htmx(admin_view(require_POST(self.post_item_view))),
                name=f"{plugin_name}-admin-item-post",
            ),
            path(
                f"<int:resume_id>/plugin/{plugin_name}/add/",
                forbid_anonymous_htmx(
                    admin_view(require_GET(self.get_add_item_form_view))
                ),
                name=f"{plugin_name}-admin-item-add",
            ),
            path(
                f"<int:resume_id>/plugin/{plugin_name}/delete/<django_resume_item_id:item_id>/",
                forbid_anonymous_htmx(
                    admin_view(require_delete_methods(self.delete_item_view))
                ),
                name=f"{plugin_name}-admin-item-delete",
            ),
            path(
                f"<int:resume_id>/plugin/{plugin_name}/flat/post/",
                forbid_anonymous_htmx(admin_view(require_POST(self.post_flat_view))),
                name=f"{plugin_name}-admin-flat-post",
            ),
        ]
        return urls


class ListInline(InlineEditorMixin, ListEditorMixin):
    """
    This class contains the logic of the list plugin concerned with the inline editing
    of the plugin data on the website itself.
    """

    def __init__(
        self,
        *,
        plugin_name: str,
        plugin_verbose_name: str,
        form_classes: dict,
        data: ListData,
        templates: ListThemedTemplates,
    ) -> None:
        self.plugin_name = plugin_name
        self.plugin_verbose_name = plugin_verbose_name
        self.form_classes = form_classes
        self.data = data
        self.templates = templates

    # urls

    def get_edit_flat_post_url(self, resume_id: int) -> str:
        return reverse(
            f"django_resume:{self.plugin_name}-edit-flat-post",
            kwargs={"resume_id": resume_id},
        )

    def get_edit_flat_url(self, resume_id: int) -> str:
        return reverse(
            f"django_resume:{self.plugin_name}-edit-flat",
            kwargs={"resume_id": resume_id},
        )

    def get_edit_item_url(self, resume_id: int, item_id=None) -> str:
        if item_id is None:
            return reverse(
                f"django_resume:{self.plugin_name}-add-item",
                kwargs={"resume_id": resume_id},
            )
        else:
            return reverse(
                f"django_resume:{self.plugin_name}-edit-item",
                kwargs={"resume_id": resume_id, "item_id": item_id},
            )

    def get_post_item_url(self, resume_id: int) -> str:
        return reverse(
            f"django_resume:{self.plugin_name}-item-post",
            kwargs={"resume_id": resume_id},
        )

    def get_delete_item_url(
        self, resume_id: int, item_id: str, *, item: dict | None = None
    ) -> str:
        """Supply the rendered item state to authorize deleting that revision."""
        url = reverse(
            f"django_resume:{self.plugin_name}-delete-item",
            kwargs={"resume_id": resume_id, "item_id": item_id},
        )
        return (
            signed_item_delete_url(url, resume_id, self.plugin_name, item)
            if item is not None
            else url
        )

    def template_path(self, resume: Resume, template_name: str) -> str:
        """The path of the ``template_name`` fragment in the theme of ``resume``."""
        templates = resolve_fragment_templates(self.templates, resume, template_name)
        return templates.get_template_path(template_name)

    # crud views

    def get_edit_flat_view(self, request: HttpRequest, resume_id: int) -> HttpResponse:
        """Return a form to edit the flat data (not items) of this plugin."""
        resume = self.get_resume_or_error(request, resume_id)
        post_url = self.get_edit_flat_post_url(resume.pk)
        context = {
            "form": self.build_flat_form(resume, self.data.get_data(resume), post_url),
            "edit_flat_post_url": post_url,
        }
        return render(request, self.template_path(resume, "flat_form"), context=context)

    def post_edit_flat_view(self, request: HttpRequest, resume_id: int) -> HttpResponse:
        """Handle post requests to update flat data."""
        with self.locked_form_save(request, resume_id) as (resume, saving):
            post_url = self.get_edit_flat_post_url(resume.pk)
            form = self.build_flat_form(
                resume, self.data.get_data(resume), post_url, submitted=request
            )
            saving.append(form)
            context: dict[str, Any] = {}
            if not valid_edit_form(form):
                context["form"] = form
                context["edit_flat_post_url"] = post_url
                return render(request, self.template_path(resume, "flat_form"), context)
            resume = self.data.update_flat(resume, form.cleaned_data)
            self.save_plugin_data(resume)
            context["edit_flat_url"] = self.get_edit_flat_url(resume.pk)
            context = form.set_context(self.data.get_data(resume)["flat"], context)
            context["show_edit_button"] = True
            return render(request, self.template_path(resume, "flat"), context)

    def get_item_view(
        self, request: HttpRequest, resume_id: int, item_id=None
    ) -> HttpResponse:
        """Return a form to edit an item."""
        resume = self.get_resume_or_error(request, resume_id)
        # get the item data if we are editing an existing item
        stored_item = None
        if item_id is not None:
            stored_item = self.data.get_item_by_id(resume, item_id)
        form = self.build_item_form(
            resume,
            self.data.get_data(resume),
            self.get_post_item_url(resume.pk),
            initial=(
                self.form_classes["item"].get_initial()
                if stored_item is None
                else stored_item
            ),
            stored_item=stored_item,
        )
        context = {"form": form, "plugin_name": self.plugin_name}
        return render(request, self.template_path(resume, "item_form"), context=context)

    def post_item_view(self, request: HttpRequest, resume_id: int) -> HttpResponse:
        """Handle post requests to create or update a single item."""
        with self.locked_form_save(request, resume_id) as (resume, saving):
            form = self.bind_item_form(
                request, resume, self.get_post_item_url(resume.pk)
            )
            saving.append(form)
            context = {"form": form, "plugin_name": self.plugin_name}
            if not valid_edit_form(form):
                return render(request, self.template_path(resume, "item_form"), context)
            item = self.save_item(resume, form)
            # populate entry because it's used in the standard item template,
            # and we are no longer rendering a form when the form was valid
            context["edit_url"] = self.get_edit_item_url(resume.pk, item["id"])
            context["delete_url"] = self.get_delete_item_url(
                resume.pk, item["id"], item=item
            )
            form.set_context(item, context)
            context["show_edit_button"] = True
            context["plugin_name"] = self.plugin_name  # for javascript
            return render(request, self.template_path(resume, "item"), context)

    # urlpatterns
    def get_urls(self) -> URLPatterns:
        plugin_name = self.plugin_name
        urls = [
            # flat
            path(
                f"<int:resume_id>/plugin/{plugin_name}/edit/flat/",
                require_GET(self.get_edit_flat_view),
                name=f"{plugin_name}-edit-flat",
            ),
            path(
                f"<int:resume_id>/plugin/{plugin_name}/edit/flat/post/",
                require_POST(self.post_edit_flat_view),
                name=f"{plugin_name}-edit-flat-post",
            ),
            # item
            path(
                f"<int:resume_id>/plugin/{plugin_name}/edit/item/<django_resume_item_id:item_id>",
                require_GET(self.get_item_view),
                name=f"{plugin_name}-edit-item",
            ),
            path(
                f"<int:resume_id>/plugin/{plugin_name}/edit/item/",
                require_GET(self.get_item_view),
                name=f"{plugin_name}-add-item",
            ),
            path(
                f"<int:resume_id>/plugin/{plugin_name}/edit/item/post/",
                require_POST(self.post_item_view),
                name=f"{plugin_name}-item-post",
            ),
            path(
                f"<int:resume_id>/plugin/{plugin_name}/delete/<django_resume_item_id:item_id>/",
                require_delete_methods(self.delete_item_view),
                name=f"{plugin_name}-delete-item",
            ),
        ]
        return urls


class ListPlugin(PluginMethodsMixin):
    """
    A plugin that displays a list of items. Simple crud operations are supported.
    Each item in the list is a json serializable dict and should have an "id" field.

    Additional flat data can be stored in the plugin_data['flat'] field.
    """

    name = "list_plugin"
    verbose_name = "List Plugin"
    capabilities: tuple[str, ...] = ()
    template_class: type[ThemedTemplates] = ListThemedTemplates
    data_class: type[ListData] = ListData
    data: ListData
    admin: ListAdmin
    inline: ListInline
    sort_by_reverse_position: bool = True
    # Item fields rendered as link targets. Item data can come from JSON Resume
    # imports, which bypass the item form's URL validation, so these fields are
    # reduced to safe schemes before they reach a template.
    link_fields: tuple[str, ...] = ()

    def __init__(self):
        super().__init__()
        self.data = data = self.data_class(plugin_name=self.name)
        self.templates = self.template_class(
            plugin_name=self.name,
            template_names={
                "main": "content.html",
                "flat": "flat.html",
                "flat_form": "flat_form.html",
                "item": "item.html",
                "item_form": "item_form.html",
            },
            theme="plain",
        )
        form_classes = self.get_form_classes()
        self.admin = ListAdmin(
            plugin_name=self.name,
            plugin_verbose_name=self.verbose_name,
            form_classes=form_classes,
            data=data,
        )
        self.inline = ListInline(
            plugin_name=self.name,
            plugin_verbose_name=self.verbose_name,
            form_classes=form_classes,
            data=data,
            templates=self.templates,
        )

    # list logic

    def get_flat_form_class(self) -> type[forms.Form]:
        """Set inline_form_class attribute or overwrite this method."""
        if hasattr(self, "flat_form_class"):
            return self.flat_form_class
        return SimpleJsonForm  # default

    @staticmethod
    def items_ordered_by_position(items, reverse=False):
        return sorted(items, key=lambda item: item.get("position", 0), reverse=reverse)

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
        # Rendering receives live stored JSON. Keep defaults and display-only
        # transformations in detached projections, including nested extensions.
        flat = copy.deepcopy(plugin_data.get("flat", {}))
        if flat == {}:
            # no flat data yet, use initial data from inline form
            form = self.get_flat_form_class()()
            initial_values = {
                field_name: form.get_initial_for_field(field, field_name)
                for field_name, field in form.fields.items()
            }
            flat = initial_values
        # add flat data to context
        context.update(flat)

        ordered_entries = self.items_ordered_by_position(
            copy.deepcopy(plugin_data.get("items", [])),
            reverse=self.sort_by_reverse_position,
        )
        for entry in ordered_entries:
            if edit:
                entry["delete_url"] = self.inline.get_delete_item_url(
                    resume_pk, item_id=entry["id"], item=entry
                )
            for field_name in self.link_fields:
                if field_name in entry:
                    entry[field_name] = safe_link_url(str(entry[field_name] or ""))
        if edit:
            # if there should be edit buttons, add the edit URLs to each entry
            context["show_edit_button"] = True
            for entry in ordered_entries:
                entry["edit_url"] = self.inline.get_edit_item_url(
                    resume_pk, item_id=entry["id"]
                )
        context.update(
            {
                "plugin_name": self.name,
                "templates": self.templates.for_theme(theme),
                "ordered_entries": ordered_entries,
                "add_item_url": self.inline.get_edit_item_url(resume_pk),
                "edit_flat_url": self.inline.get_edit_flat_url(resume_pk),
                "edit_flat_post_url": self.inline.get_edit_flat_post_url(resume_pk),
            }
        )
        return context

    @staticmethod
    def get_form_classes() -> dict[str, type[forms.Form]]:
        """Please implement this method."""
        return {}
