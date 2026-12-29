"""What every plugin editor needs to change a resume safely.

Admin and inline editors of all plugins share these rules: who may edit, one
locked row per change, a signed revision of the data a form was opened with,
and no uploaded files left behind by a failed save or by a replaced image.
"""

import hashlib
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial, wraps
from typing import Any
from urllib.parse import urlencode

from django import forms
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import router, transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils.html import format_html

from ..images import ImageFormMixin, delete_unused_images
from ..models import Resume

EDIT_REVISION_FIELD = "edit_revision"
# Delete URLs carry their own revision parameter: htmx appends the enclosing
# form's fields (including its ``edit_revision``) to DELETE query strings, and a
# shared name would let the item-scope token shadow the delete-scope token.
DELETE_REVISION_FIELD = "delete_revision"


def forbid_anonymous_htmx(view: Callable[..., HttpResponse]) -> Callable:
    """Answer htmx requests without a login with 403 instead of the login page.

    htmx follows the redirect to the login page and puts that page in the place of
    the form, so everything entered is lost. After an error the form stays, and
    ``edit.js`` shows a message. Boosted links open whole pages and still get the
    login page. Apply it outside of the check that redirects.
    """

    @wraps(view)
    def wrapped(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        is_fragment = "HX-Request" in request.headers and (
            "HX-Boosted" not in request.headers
        )
        if is_fragment and not request.user.is_authenticated:
            raise PermissionDenied("Login required")
        return view(request, *args, **kwargs)

    return wrapped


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

    def get_resume_or_error(self, request: HttpRequest, resume_id: int) -> Resume:
        """Returns the resume or generates a 404 or 403 response."""
        resume = get_object_or_404(Resume, id=resume_id)
        if not self.check_permissions(request, resume):
            raise PermissionDenied("Permission denied")
        return resume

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

    @contextmanager
    def locked_form_save(
        self, request: HttpRequest, resume_id: int
    ) -> Iterator[tuple[Resume, list[forms.Form]]]:
        """Lock the resume and clean up the image files of the listed forms.

        New uploads are deleted if the form is refused or the save fails, and the
        images they replace or that were removed once it is committed.

        Add a form to the list before validating it, because that stores its
        files. Deleting new uploads covers a failing commit, but not an error
        raised after it, for example by a host's ``on_commit`` callback: by then
        the stored resume refers to the files.
        """
        submitted: list[forms.Form] = []
        committed = False

        def mark_committed() -> None:
            nonlocal committed
            committed = True

        try:
            with self.locked_resume(request, resume_id) as resume:
                # Registered before the save, so it runs before callbacks of it.
                transaction.on_commit(mark_committed, using=resume._state.db)
                yield resume, submitted
                for form in submitted:
                    # A form's own clean() can refuse it after storing its files.
                    if isinstance(form, ImageFormMixin) and form.errors:
                        form.cleanup_new_image_uploads()
                replaced = [
                    filename
                    for form in submitted
                    if isinstance(form, ImageFormMixin)
                    for filename in form.replaced_images
                    if not form.errors
                ]
                if replaced:
                    transaction.on_commit(
                        partial(delete_unused_images, replaced),
                        using=resume._state.db,
                    )
        except Exception:
            for form in submitted:
                if isinstance(form, ImageFormMixin) and not committed:
                    form.cleanup_new_image_uploads()
            raise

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


class InlineEditorMixin(LockedResumeMutationMixin):
    """Editing on the website itself: only the owner of the resume."""

    @staticmethod
    def check_permissions(request: HttpRequest, resume: Resume) -> bool:
        return resume.owner == request.user


class AdminEditorMixin(LockedResumeMutationMixin):
    """Editing in the Django admin: only an owner who is also staff."""

    plugin_name: str
    plugin_verbose_name: str

    @staticmethod
    def check_permissions(request: HttpRequest, resume: Resume) -> bool:
        is_owner = resume.owner == request.user
        is_staff = request.user.is_staff
        return is_owner and is_staff

    def get_change_url(self, resume_id: int) -> str:
        """The main admin view for this plugin, where all its data can be edited."""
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

    def get_change_context(self, resume: Resume) -> dict[str, Any]:
        """The context the main admin view shares with every plugin."""
        return {
            "title": f"{self.plugin_verbose_name} for {resume.name}",
            "resume": resume,
            "original": resume,  # for the breadcrumbs and the history link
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
