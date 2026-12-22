import copy
import hashlib
import json
from contextlib import contextmanager
from collections.abc import Iterator
from uuid import uuid4
from urllib.parse import urlencode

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

from django import forms
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, HttpRequest
from django.shortcuts import get_object_or_404, render
from django.template import TemplateDoesNotExist
from django.template.loader import get_template
from django.urls import reverse, path, URLPattern
from django.utils.html import format_html
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import router, transaction

from ..images import ImageFormMixin
from ..markdown import (
    MAX_EDITOR_INPUT_CHARS,
    markdown_to_textarea_input,
    safe_link_url,
    textarea_input_to_html,
    textarea_input_to_markdown,
)
from ..theme_names import is_valid_theme_name
from ..models import Resume

# Deleting an item changes data, so it must never be reachable via GET (Django
# skips the CSRF check for safe methods). htmx sends DELETE; POST is accepted for
# plain forms. Both methods go through the CSRF middleware.
require_delete_methods = require_http_methods(["POST", "DELETE"])

if TYPE_CHECKING:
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


class SimpleData:
    def __init__(self, *, plugin_name: str):
        self.plugin_name = plugin_name

    def get_data(self, resume: Resume) -> dict:
        return resume.plugin_data.get(self.plugin_name, {})

    def set_data(self, resume: Resume, data: dict) -> Resume:
        if not resume.plugin_data:
            resume.plugin_data = {}
        resume.plugin_data[self.plugin_name] = data
        return resume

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
        # Import lazily: the importer also consults the plugin registry.
        from ..formats.json_resume.importer import (
            JsonResumeImportError,
            MAX_INPUT_BYTES,
            load_document_bytes,
        )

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


EDIT_REVISION_FIELD = "edit_revision"
# Delete URLs carry their own revision parameter: htmx appends the enclosing
# form's fields (including its ``edit_revision``) to DELETE query strings, and a
# shared name would let the item-scope token shadow the delete-scope token.
DELETE_REVISION_FIELD = "delete_revision"


def edit_revision_claims(
    resume_id: int, plugin_name: str, scope: str, state: Any
) -> list:
    fingerprint = hashlib.sha256(
        json.dumps(state, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return [resume_id, plugin_name, scope, fingerprint]


def signed_item_delete_url(
    url: str, resume_id: int, plugin_name: str, item: dict
) -> str:
    claims = edit_revision_claims(
        resume_id, plugin_name, "delete-item:" + item["id"], item
    )
    token = signing.dumps(claims, salt="django_resume.edit")
    return url + "?" + urlencode({DELETE_REVISION_FIELD: token})


def item_delete_is_current(
    request: HttpRequest, resume: Resume, plugin_name: str, item: dict | None
) -> bool:
    if item is None:
        return False
    value = request.GET.get(DELETE_REVISION_FIELD) or request.POST.get(
        DELETE_REVISION_FIELD, ""
    )
    form = forms.Form({EDIT_REVISION_FIELD: value})
    set_edit_revision(form, resume, plugin_name, "delete-item:" + item["id"], item)
    return form.is_valid()


def set_edit_revision(
    form: forms.Form,
    resume: Resume,
    plugin_name: str,
    scope: str,
    state: Any,
    *,
    refresh: bool = False,
) -> None:
    """Bind a form to just the section/item it can replace, before cleaning uploads."""
    expected = edit_revision_claims(resume.pk, plugin_name, scope, state)

    def validate_revision(value: str) -> None:
        try:
            actual = signing.loads(value, salt="django_resume.edit")
        except signing.BadSignature:
            actual = None
        if actual != expected:
            raise forms.ValidationError(
                "This section changed since you opened it. Reload the editor and reapply your changes."
            )

    token = signing.dumps(expected, salt="django_resume.edit")
    form.fields[EDIT_REVISION_FIELD] = forms.CharField(
        widget=forms.HiddenInput,
        initial=token,
        validators=[validate_revision],
        error_messages={"required": "Reload the editor before saving this section."},
    )
    if refresh and form.is_bound:
        refreshed_data = {key: form.data[key] for key in form.data}
        refreshed_data[EDIT_REVISION_FIELD] = token
        form.data = refreshed_data


def valid_edit_form(form: forms.Form) -> bool:
    valid = form.is_valid()
    # Revision metadata belongs to the editor, never to stored plugin data.
    form.cleaned_data.pop(EDIT_REVISION_FIELD, None)
    return valid


class LockedResumeMutationMixin:
    def check_permissions(self, request: HttpRequest, resume: Resume) -> bool:
        raise NotImplementedError

    def get_locked_resume_or_error(
        self, request: HttpRequest, resume_id: int, *, using: str | None = None
    ) -> Resume:
        """Return a locked resume row or raise 404/403 for invalid access."""
        using = using or router.db_for_write(Resume, resume_id=resume_id)
        resume = get_object_or_404(
            Resume.objects.using(using).select_for_update(), id=resume_id
        )
        if not self.check_permissions(request, resume):
            raise PermissionDenied("Permission denied")
        return resume

    @contextmanager
    def locked_resume(self, request: HttpRequest, resume_id: int) -> Iterator[Resume]:
        using = router.db_for_write(Resume, resume_id=resume_id)
        with transaction.atomic(using=using):
            yield self.get_locked_resume_or_error(request, resume_id, using=using)

    @staticmethod
    def save_plugin_data(resume: Resume) -> None:
        resume.save(using=resume._state.db, update_fields=["plugin_data"])

    def mutate_resume_plugin_data(
        self, request: HttpRequest, resume_id: int, mutate: Callable[[Resume], object]
    ) -> Resume:
        with self.locked_resume(request, resume_id) as resume:
            mutate(resume)
            self.save_plugin_data(resume)
            return resume


class SimpleAdmin(LockedResumeMutationMixin):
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

    @staticmethod
    def check_permissions(request: HttpRequest, resume: Resume) -> bool:
        is_owner = resume.owner == request.user
        is_staff = request.user.is_staff
        return is_owner and is_staff

    def get_resume_or_error(self, request: HttpRequest, resume_id: int) -> Resume:
        """Returns the resume or generates a 404 or 403 response."""
        resume = get_object_or_404(Resume, id=resume_id)
        if not self.check_permissions(request, resume):
            raise PermissionDenied("Permission denied")
        return resume

    def get_change_url(self, resume_id: int) -> str:
        return reverse(
            f"admin:{self.plugin_name}-admin-change", kwargs={"resume_id": resume_id}
        )

    def get_admin_link(self, resume_id: int) -> str:
        url = self.get_change_url(resume_id)
        return format_html(
            '<a href="{}">{}</a>', url, f"Edit {self.plugin_verbose_name}"
        )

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
        plugin_data = self.data.get_data(resume)
        initial = (
            {"plugin_data": plugin_data}
            if self.form_class == SimpleJsonForm
            else plugin_data
        )
        form = self.form_class(initial=initial)
        set_edit_revision(form, resume, self.plugin_name, "simple", plugin_data)
        setattr(
            form, "post_url", self.get_change_post_url(resume.pk)
        )  # make mypy happy
        context = {
            "title": f"{self.plugin_verbose_name} for {resume.name}",
            "resume": resume,
            "opts": Resume._meta,
            "form": form,
            "form_template": self.change_form,
            # context for admin/change_form.html template
            "add": False,
            "change": True,
            "is_popup": False,
            "save_as": False,
            "has_add_permission": False,
            "has_view_permission": True,
            "has_change_permission": True,
            "has_delete_permission": False,
            "has_editable_inline_admin_formsets": False,
        }
        return render(request, self.admin_template, context)

    def post_view(self, request: HttpRequest, resume_id: int) -> HttpResponse:
        """
        Handle post requests to update the plugin data and returns either the main template or
        the form with errors.
        """
        form = None
        try:
            with self.locked_resume(request, resume_id) as resume:
                # Validate against the locked, stored data: fields like an image
                # upload fall back to their initial value when nothing is posted,
                # so without it a save would drop the stored image.
                stored_data = dict(self.data.get_data(resume))
                if self.form_class == SimpleJsonForm:
                    # special case for the SimpleJsonForm which has a JSONField for the plugin data
                    initial = {"plugin_data": stored_data}
                else:
                    initial = stored_data
                form = self.form_class(request.POST, request.FILES, initial=initial)
                set_edit_revision(form, resume, self.plugin_name, "simple", stored_data)
                setattr(
                    form, "post_url", self.get_change_post_url(resume.pk)
                )  # make mypy happy
                context = {"form": form}
                if valid_edit_form(form):
                    if self.form_class == SimpleJsonForm:
                        plugin_data = form.cleaned_data["plugin_data"]
                    else:
                        plugin_data = form.cleaned_data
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
        except Exception:
            if isinstance(form, ImageFormMixin):
                form.cleanup_new_image_uploads()
            raise
        setattr(form, "post_url", self.get_change_post_url(resume.pk))
        return render(request, self.change_form, context)

    def get_urls(self, admin_view: Callable) -> URLPatterns:
        """
        This method should return a list of urls that are used to manage the
        plugin data in the admin interface.
        """
        plugin_name = self.plugin_name
        urls = [
            path(
                f"<int:resume_id>/plugin/{plugin_name}/change/",
                login_required(admin_view(require_GET(self.get_change_view))),
                name=f"{plugin_name}-admin-change",
            ),
            path(
                f"<int:resume_id>/plugin/{plugin_name}/post/",
                login_required(admin_view(require_POST(self.post_view))),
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


class SimpleInline(LockedResumeMutationMixin):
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

    @staticmethod
    def check_permissions(request: HttpRequest, resume: Resume) -> bool:
        return resume.owner == request.user

    def get_resume_or_error(self, request: HttpRequest, resume_id: int) -> Resume:
        """Returns the resume or generates a 404 or 403 response."""
        resume = get_object_or_404(Resume, id=resume_id)
        if not self.check_permissions(request, resume):
            raise PermissionDenied("Permission denied")
        return resume

    def get_edit_view(self, request: HttpRequest, resume_id: int) -> HttpResponse:
        """Return the inline edit form for the plugin."""
        resume = self.get_resume_or_error(request, resume_id)
        templates = resolve_fragment_templates(self.templates, resume, "form")
        plugin_data = self.data.get_data(resume)
        form = self.form_class(initial=plugin_data)
        set_edit_revision(form, resume, self.plugin_name, "simple", plugin_data)
        setattr(form, "post_url", self.get_post_url(resume.pk))  # make mypy happy
        context = {"form": form}
        return templates.render(request, SimpleTemplateName("form"), context)

    def post_view(self, request: HttpRequest, resume_id: int) -> HttpResponse:
        """
        Handle post requests to update the plugin data and returns either the main template or
        the form with errors.
        """
        form = None
        try:
            with self.locked_resume(request, resume_id) as resume:
                plugin_data = self.data.get_data(resume)
                form_class = self.form_class
                form = form_class(request.POST, request.FILES, initial=plugin_data)
                set_edit_revision(form, resume, self.plugin_name, "simple", plugin_data)
                setattr(
                    form, "post_url", self.get_post_url(resume.pk)
                )  # make mypy happy
                context: dict[str, Any] = {"form": form}
                if valid_edit_form(form):
                    # update the plugin data and render the main template
                    resume = self.data.update(resume, form.cleaned_data)
                    self.save_plugin_data(resume)
                    # update the context with the new plugin data from plugin
                    updated_plugin_data = self.data.get_data(resume)
                    templates = resolve_fragment_templates(
                        self.templates, resume, "main"
                    )
                    context[self.plugin_name] = self.get_context(
                        # passing the theme is really important!
                        request,
                        updated_plugin_data,
                        resume.pk,
                        context=context,
                        theme=templates.theme,
                    )
                    context["show_edit_button"] = True
                    context[self.plugin_name]["edit_url"] = self.get_edit_url(resume.pk)
                    return templates.render(
                        request, SimpleTemplateName("main"), context
                    )
                # render the form again with errors
                templates = resolve_fragment_templates(self.templates, resume, "form")
                return templates.render(request, SimpleTemplateName("form"), context)
        except Exception:
            if isinstance(form, ImageFormMixin):
                form.cleanup_new_image_uploads()
            raise

    def get_urls(self) -> URLPatterns:
        """
        Return a list of urls that are used to manage the plugin data inline.
        """
        plugin_name = self.plugin_name
        urls: URLPatterns = [
            # flat
            path(
                f"<int:resume_id>/plugin/{plugin_name}/edit/",
                login_required(require_GET(self.get_edit_view)),
                name=f"{plugin_name}-edit",
            ),
            path(
                f"<int:resume_id>/plugin/{plugin_name}/edit/post/",
                login_required(require_POST(self.post_view)),
                name=f"{plugin_name}-post",
            ),
        ]
        return urls


class SimplePlugin:
    """
    A simple plugin that only stores a json serializable dict of data. It's simple,
    because there is only one form for the plugin data and no items with IDs or other
    complex logic.
    """

    name = "simple_plugin"
    verbose_name = "Simple Plugin"
    capabilities: tuple[str, ...] = ()
    template_class: type[ThemedTemplates] = SimpleThemedTemplates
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
        if plugin_data == {}:
            # no data yet, use initial data from inline form
            form = self.get_inline_form_class()()
            initial_values = {
                field_name: form.get_initial_for_field(field, field_name)
                for field_name, field in form.fields.items()
            }
            plugin_data = initial_values

        context.update(plugin_data)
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


class ListItemFormMixin(forms.Form):
    id = forms.CharField(widget=forms.HiddenInput(), required=False)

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
        position of another one stays an error.
        """
        item_id = self.cleaned_data.get("id")
        if any(item["id"] == item_id for item in self.existing_items):
            raise forms.ValidationError(
                f"Position must be unique - take {next_position} instead."
            )
        return next_position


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


class ListData:
    """
    This class contains the logic of the list plugin concerned with the data handling.

    Simple crud operations are supported.
    """

    def __init__(self, *, plugin_name: str) -> None:
        self.plugin_name = plugin_name

    # read
    def get_data(self, resume: Resume) -> dict:
        return resume.plugin_data.get(self.plugin_name, {})

    def get_item_by_id(self, resume: Resume, item_id: str) -> dict | None:
        items = self.get_data(resume).get("items", [])
        for item in items:
            if item["id"] == item_id:
                return item
        return None

    # write
    def set_data(self, resume: Resume, data: dict) -> Resume:
        if not resume.plugin_data:
            resume.plugin_data = {}
        resume.plugin_data[self.plugin_name] = data
        return resume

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


class ListAdmin(LockedResumeMutationMixin):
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

    def get_change_url(self, resume_id: int) -> str:
        """
        Main admin view for this plugin. This view should display a list of item
        forms with update buttons for existing items and a button to get a form to
        add a new item. And a form to change the data for the plugin that is stored
        in a flat format.
        """
        return reverse(
            f"admin:{self.plugin_name}-admin-change", kwargs={"resume_id": resume_id}
        )

    def get_admin_link(self, resume_id: int) -> str:
        """
        Return a link to the main admin view for this plugin. This is used to have the
        plugins show up as readonly fields in the resume change view and to have a link
        to be able to edit the plugin data.
        """
        url = self.get_change_url(resume_id)
        return format_html(
            '<a href="{}">{}</a>', url, f"Edit {self.plugin_verbose_name}"
        )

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

    @staticmethod
    def check_permissions(request: HttpRequest, resume: Resume) -> bool:
        is_owner = resume.owner == request.user
        is_staff = request.user.is_staff
        return is_owner and is_staff

    def get_resume_or_error(self, request: HttpRequest, resume_id: int) -> Resume:
        """Returns the resume or generates a 404 or 403 response."""
        resume = get_object_or_404(Resume, id=resume_id)
        if not self.check_permissions(request, resume):
            raise PermissionDenied("Permission denied")
        return resume

    def get_add_item_form_view(
        self, request: HttpRequest, resume_id: int
    ) -> HttpResponse:
        """Return a single empty form to add a new item."""
        resume = self.get_resume_or_error(request, resume_id)
        form_class = self.form_classes["item"]
        existing_items = self.data.get_data(resume).get("items", [])
        form = form_class(initial={}, resume=resume, existing_items=existing_items)
        set_edit_revision(form, resume, self.plugin_name, "item:" + form.item_id, None)
        form.post_url = self.get_change_item_post_url(resume.pk)
        context = {"form": form}
        return render(request, self.admin_item_change_form_template, context)

    def get_change_view(self, request: HttpRequest, resume_id: int) -> HttpResponse:
        """Return the main admin view for this plugin."""
        resume = self.get_resume_or_error(request, resume_id)
        context = {
            "title": f"{self.plugin_verbose_name} for {resume.name}",
            "resume": resume,
            "opts": Resume._meta,
            # context for admin/change_form.html template
            "add": False,
            "change": True,
            "is_popup": False,
            "save_as": False,
            "has_add_permission": False,
            "has_view_permission": True,
            "has_change_permission": True,
            "has_delete_permission": False,
            "has_editable_inline_admin_formsets": False,
        }
        plugin_data = self.data.get_data(resume)
        form_classes = self.form_classes
        # flat form
        flat_form_class = form_classes["flat"]
        flat_form = flat_form_class(initial=plugin_data.get("flat", {}))
        set_edit_revision(
            flat_form, resume, self.plugin_name, "flat", plugin_data.get("flat", {})
        )
        flat_form.post_url = self.get_change_flat_post_url(resume.pk)
        context["flat_form"] = flat_form
        # item forms
        item_form_class = form_classes["item"]
        initial_items_data = plugin_data.get("items", [])
        post_url = self.get_change_item_post_url(resume.id)
        item_forms = []
        for initial_item_data in initial_items_data:
            form = item_form_class(
                initial=copy.deepcopy(initial_item_data),
                resume=resume,
                existing_items=initial_items_data,
            )
            set_edit_revision(
                form,
                resume,
                self.plugin_name,
                "item:" + initial_item_data["id"],
                initial_item_data,
            )
            form.post_url = post_url
            form.delete_url = self.get_delete_item_url(
                resume.id, initial_item_data["id"], item=initial_item_data
            )
            item_forms.append(form)
        context["add_item_form_url"] = self.get_item_add_form_url(resume.id)
        context["item_forms"] = item_forms
        return render(request, self.admin_change_form_template, context)

    def post_item_view(self, request: HttpRequest, resume_id: int) -> HttpResponse:
        """Handle post requests to create or update a single item."""
        with self.locked_resume(request, resume_id) as resume:
            form_class = self.form_classes["item"]
            existing_items = self.data.get_data(resume).get("items", [])
            item_id = request.POST.get("id", "")
            stored_item = self.data.get_item_by_id(resume, item_id)
            form = form_class(
                request.POST,
                request.FILES,
                initial=copy.deepcopy(stored_item),
                resume=resume,
                existing_items=existing_items,
            )
            set_edit_revision(
                form, resume, self.plugin_name, "item:" + item_id, stored_item
            )
            form.post_url = self.get_change_item_post_url(resume.pk)
            context = {"form": form}
            if valid_edit_form(form):
                # try to find out whether we are updating an existing item or creating a new one
                existing = True
                item_id = form.cleaned_data.get("id", None)
                if item_id is not None:
                    item = self.data.get_item_by_id(resume, item_id)
                    if item is None:
                        existing = False
                else:
                    # no item_id -> new item
                    existing = False
                if existing:
                    # update existing item
                    item_id = form.cleaned_data["id"]
                    resume = self.data.update(resume, form.cleaned_data)
                else:
                    # create new item
                    data = form.cleaned_data
                    item_id = data.get("id") or str(uuid4())
                    data["id"] = item_id
                    resume = self.data.create(resume, data)
                    # weird hack to make the form look like it is for an existing item
                    # if there's a better way to do this, please let me know FIXME
                    form.data = form.data.copy()
                    form.data["id"] = item_id
                    if "position" in data:
                        form.data["position"] = data["position"]
                self.save_plugin_data(resume)
                set_edit_revision(
                    form,
                    resume,
                    self.plugin_name,
                    "item:" + item_id,
                    self.data.get_item_by_id(resume, item_id),
                    refresh=True,
                )
                form.delete_url = self.get_delete_item_url(
                    resume.id, item_id, item=self.data.get_item_by_id(resume, item_id)
                )
            return render(request, self.admin_item_change_form_template, context)

    def post_flat_view(self, request: HttpRequest, resume_id: int) -> HttpResponse:
        """Handle post requests to update flat data."""
        form = None
        try:
            with self.locked_resume(request, resume_id) as resume:
                form_class = self.form_classes["flat"]
                plugin_data = self.data.get_data(resume)
                form = form_class(
                    request.POST, request.FILES, initial=plugin_data.get("flat", {})
                )
                set_edit_revision(
                    form, resume, self.plugin_name, "flat", plugin_data.get("flat", {})
                )
                form.post_url = self.get_change_flat_post_url(resume.pk)
                context = {"form": form}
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
                return render(request, self.admin_flat_form_template, context)
        except Exception:
            if isinstance(form, ImageFormMixin):
                form.cleanup_new_image_uploads()
            raise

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
                admin_view(require_GET(self.get_change_view)),
                name=f"{plugin_name}-admin-change",
            ),
            path(
                f"<int:resume_id>/plugin/{plugin_name}/item/post/",
                admin_view(require_POST(self.post_item_view)),
                name=f"{plugin_name}-admin-item-post",
            ),
            path(
                f"<int:resume_id>/plugin/{plugin_name}/add/",
                admin_view(require_GET(self.get_add_item_form_view)),
                name=f"{plugin_name}-admin-item-add",
            ),
            path(
                f"<int:resume_id>/plugin/{plugin_name}/delete/<str:item_id>/",
                admin_view(require_delete_methods(self.delete_item_view)),
                name=f"{plugin_name}-admin-item-delete",
            ),
            path(
                f"<int:resume_id>/plugin/{plugin_name}/flat/post/",
                admin_view(require_POST(self.post_flat_view)),
                name=f"{plugin_name}-admin-flat-post",
            ),
        ]
        return urls


class ListInline(LockedResumeMutationMixin):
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

    @staticmethod
    def check_permissions(request: HttpRequest, resume: Resume) -> bool:
        return resume.owner == request.user

    def get_resume_or_error(self, request: HttpRequest, resume_id: int) -> Resume:
        """Returns the resume or generates a 404 or 403 response."""
        resume = get_object_or_404(Resume, id=resume_id)
        if not self.check_permissions(request, resume):
            raise PermissionDenied("Permission denied")
        return resume

    def get_edit_flat_view(self, request: HttpRequest, resume_id: int) -> HttpResponse:
        """Return a form to edit the flat data (not items) of this plugin."""
        resume = self.get_resume_or_error(request, resume_id)
        plugin_data = self.data.get_data(resume)
        flat_form_class = self.form_classes["flat"]
        flat_form = flat_form_class(initial=plugin_data.get("flat", {}))
        set_edit_revision(
            flat_form, resume, self.plugin_name, "flat", plugin_data.get("flat", {})
        )
        flat_form.post_url = self.get_edit_flat_post_url(resume.pk)
        context = {
            "form": flat_form,
            "edit_flat_post_url": self.get_edit_flat_post_url(resume.pk),
        }
        return render(request, self.template_path(resume, "flat_form"), context=context)

    def post_edit_flat_view(self, request: HttpRequest, resume_id: int) -> HttpResponse:
        """Handle post requests to update flat data."""
        flat_form = None
        try:
            with self.locked_resume(request, resume_id) as resume:
                flat_form_class = self.form_classes["flat"]
                plugin_data = self.data.get_data(resume)
                flat_form = flat_form_class(
                    request.POST, request.FILES, initial=plugin_data.get("flat", {})
                )
                set_edit_revision(
                    flat_form,
                    resume,
                    self.plugin_name,
                    "flat",
                    plugin_data.get("flat", {}),
                )
                context: dict[str, Any] = {}
                if valid_edit_form(flat_form):
                    resume = self.data.update_flat(resume, flat_form.cleaned_data)
                    self.save_plugin_data(resume)
                    plugin_data = self.data.get_data(resume)
                    context["edit_flat_url"] = self.get_edit_flat_url(resume.pk)
                    context = flat_form.set_context(plugin_data["flat"], context)
                    context["show_edit_button"] = True
                    return render(request, self.template_path(resume, "flat"), context)
                else:
                    context["form"] = flat_form
                    context["edit_flat_post_url"] = self.get_edit_flat_post_url(
                        resume.pk
                    )
                    return render(
                        request, self.template_path(resume, "flat_form"), context
                    )
        except Exception:
            if isinstance(flat_form, ImageFormMixin):
                flat_form.cleanup_new_image_uploads()
            raise

    def get_item_view(
        self, request: HttpRequest, resume_id: int, item_id=None
    ) -> HttpResponse:
        """Return a form to edit an item."""
        resume = self.get_resume_or_error(request, resume_id)
        plugin_data = self.data.get_data(resume)
        existing_items = plugin_data.get("items", [])
        form_class = self.form_classes["item"]
        # get the item data if we are editing an existing item
        initial = form_class.get_initial()
        if item_id is not None:
            for item in existing_items:
                if item["id"] == item_id:
                    initial = item
        form = form_class(
            initial=copy.deepcopy(initial), resume=resume, existing_items=existing_items
        )
        set_edit_revision(
            form,
            resume,
            self.plugin_name,
            "item:" + form.item_id,
            self.data.get_item_by_id(resume, form.item_id),
        )
        form.post_url = self.get_post_item_url(resume.pk)
        context = {"form": form, "plugin_name": self.plugin_name}
        return render(request, self.template_path(resume, "item_form"), context=context)

    def post_item_view(self, request: HttpRequest, resume_id: int) -> HttpResponse:
        """Handle post requests to create or update a single item."""
        with self.locked_resume(request, resume_id) as resume:
            form_class = self.form_classes["item"]
            existing_items = self.data.get_data(resume).get("items", [])
            item_id = request.POST.get("id", "")
            stored_item = self.data.get_item_by_id(resume, item_id)
            form = form_class(
                request.POST,
                request.FILES,
                initial=copy.deepcopy(stored_item),
                resume=resume,
                existing_items=existing_items,
            )
            set_edit_revision(
                form, resume, self.plugin_name, "item:" + item_id, stored_item
            )
            form.post_url = self.get_post_item_url(resume.pk)
            context = {"form": form, "plugin_name": self.plugin_name}
            if valid_edit_form(form):
                # try to find out whether we are updating an existing item or creating a new one
                existing = True
                item_id = form.cleaned_data.get("id", None)
                if item_id is not None:
                    item = self.data.get_item_by_id(resume, item_id)
                    if item is None:
                        existing = False
                else:
                    # no item_id -> new item
                    existing = False
                if existing:
                    # update existing item
                    item_id = form.cleaned_data["id"]
                    resume = self.data.update(resume, form.cleaned_data)
                else:
                    # create new item
                    data = form.cleaned_data
                    item_id = data.get("id") or str(uuid4())
                    data["id"] = item_id
                    resume = self.data.create(resume, data)
                    # weird hack to make the form look like it is for an existing item
                    # if there's a better way to do this, please let me know FIXME
                    form.data = form.data.copy()
                    form.data["id"] = item_id
                self.save_plugin_data(resume)
                item = self.data.get_item_by_id(resume, item_id)
                # populate entry because it's used in the standard item template,
                # and we are no longer rendering a form when the form was valid
                context["edit_url"] = self.get_edit_item_url(resume.id, item_id)
                context["delete_url"] = self.get_delete_item_url(
                    resume.id, item_id, item=item
                )
                form.set_context(item, context)
                context["show_edit_button"] = True
                context["plugin_name"] = self.plugin_name  # for javascript
                return render(request, self.template_path(resume, "item"), context)
            else:
                # form is invalid
                return render(request, self.template_path(resume, "item_form"), context)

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
                f"<int:resume_id>/plugin/{plugin_name}/edit/item/<str:item_id>",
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
                f"<int:resume_id>/plugin/{plugin_name}/delete/<str:item_id>/",
                require_delete_methods(self.delete_item_view),
                name=f"{plugin_name}-delete-item",
            ),
        ]
        return urls


class ListPlugin:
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

    # plugin protocol methods

    def get_admin_urls(self, admin_view: Callable) -> URLPatterns:
        return self.admin.get_urls(admin_view)

    def get_admin_link(self, resume_id: int | None) -> str:
        if resume_id is None:
            return ""
        return self.admin.get_admin_link(resume_id)

    def get_inline_urls(self) -> URLPatterns:
        return self.inline.get_urls()

    @staticmethod
    def get_form_classes() -> dict[str, type[forms.Form]]:
        """Please implement this method."""
        return {}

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
