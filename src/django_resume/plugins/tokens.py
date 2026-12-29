import hmac
import secrets
import string
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from django.conf import settings
from django import forms
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.http import HttpRequest
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from django.utils.html import format_html
from django.utils import timezone
from django.utils.safestring import SafeString

from .base import ListPlugin, ListItemFormMixin
from ..models import Resume


TOKEN_ALPHABET = string.ascii_letters + string.digits
DEFAULT_TOKEN_TTL = timedelta(days=30)
TOKEN_TTL_SETTING = "DJANGO_RESUME_TOKEN_TTL"
TOKEN_POLICY_MAX_ITEMS = 256
TOKEN_POLICY_MAX_BYTES = 65_536
TOKEN_CREATED_MAX_CHARS = 128


def _admit_token_policy(items: list) -> list[tuple[dict, bytes]]:
    if len(items) > TOKEN_POLICY_MAX_ITEMS:
        raise PermissionDenied("Invalid token policy.")
    admitted = []
    total = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        created = item.get("created")
        if isinstance(created, str) and len(created) > TOKEN_CREATED_MAX_CHARS:
            raise PermissionDenied("Invalid token policy.")
        secret = item.get("token")
        if not isinstance(secret, str):
            continue
        # UTF-8 uses at least one byte per character. Bound allocation/scanning
        # before encoding, including malformed strings containing surrogates.
        if len(secret) > TOKEN_POLICY_MAX_BYTES - total:
            raise PermissionDenied("Invalid token policy.")
        try:
            encoded = secret.encode("utf-8")
        except UnicodeEncodeError:
            total += len(secret)
            continue
        total += len(encoded)
        if total > TOKEN_POLICY_MAX_BYTES:
            raise PermissionDenied("Invalid token policy.")
        admitted.append((item, encoded))
    return admitted


class _UnsetTTL:
    pass


UNSET_TTL = _UnsetTTL()


def normalize_token_created(value: object) -> datetime | None:
    created: datetime | None
    try:
        if isinstance(value, datetime):
            created = value
        elif isinstance(value, str):
            created = parse_datetime(value)
            if created is None:
                created = datetime.fromisoformat(value)
        else:
            return None
        if timezone.is_naive(created):
            return timezone.make_aware(created, timezone.get_current_timezone())
        return created
    except (ValueError, OverflowError):
        return None


def get_token_ttl() -> timedelta | None:
    ttl = getattr(settings, TOKEN_TTL_SETTING, DEFAULT_TOKEN_TTL)
    if ttl is None or isinstance(ttl, timedelta):
        return ttl
    raise ImproperlyConfigured(
        f"{TOKEN_TTL_SETTING} must be a datetime.timedelta or None."
    )


def is_token_expired(
    item: dict,
    *,
    now: datetime | None = None,
    ttl: timedelta | None | _UnsetTTL = UNSET_TTL,
) -> bool:
    resolved_ttl = get_token_ttl() if ttl is UNSET_TTL else ttl
    if resolved_ttl is None:
        return False
    if isinstance(resolved_ttl, _UnsetTTL):
        return False

    created = normalize_token_created(item.get("created"))
    if created is None:
        # Missing timestamps retain the legacy policy; malformed ones fail closed.
        return item.get("created") is not None

    if now is None:
        now = timezone.now()
    return now - created >= resolved_ttl


def generate_random_string(length=20) -> str:
    return "".join(secrets.choice(TOKEN_ALPHABET) for _ in range(length))


class HTMLLinkWidget(forms.Widget):
    def render(self, name, value, attrs=None, renderer=None) -> SafeString:
        if not value:
            return SafeString("")
        return format_html(
            '<a href="{}" target="_blank" rel="noreferrer noopener">{}</a>',
            value,
            value,
        )


class CvLinkField(forms.CharField):
    """Shows the current link in a submitted form too, although it is never submitted."""

    def bound_data(self, data: Any, initial: Any) -> Any:
        return self.initial


class TokenItemForm(ListItemFormMixin, forms.Form):
    token = forms.CharField(max_length=255, required=True, label="Token")
    receiver = forms.CharField(max_length=255)
    created = forms.DateTimeField(widget=forms.HiddenInput(), required=False)
    cv_link = CvLinkField(required=False, label="CV Link", widget=HTMLLinkWidget())

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)

        if not self.initial.get("token"):
            self.fields["token"].initial = generate_random_string()
        else:
            # Use the stored time. A form shown again after replacing the token
            # posts the old one, and a local time can be ambiguous.
            self.fields["created"].disabled = True
        self.token = self.initial.get("token") or self.fields["token"].initial

        created = normalize_token_created(self.initial.get("created"))
        if created is not None:
            self.initial["created"] = created
        else:
            # Set the 'created' field to the current time if it's not already set
            created = timezone.now()
            self.initial["created"] = created
            self.fields["created"].initial = created

        self.generate_cv_link(self.resume)

    def generate_cv_link(self, resume: Resume) -> None:
        base_url = reverse("django_resume:cv", kwargs={"slug": resume.slug})
        link = f"{base_url}?{urlencode({'token': self.token})}"
        self.fields["cv_link"].initial = link
        # Form data wins over the field, and imported items can contain any link.
        self.initial["cv_link"] = link

    @staticmethod
    def get_initial() -> dict[str, Any]:
        """A new token proposes its own values, see ``__init__``."""
        return {}

    def set_context(self, item: dict, context: dict[str, Any]) -> dict[str, Any]:
        # The stored token may differ from the one this form proposed.
        self.token = item["token"]
        self.generate_cv_link(self.resume)
        context["entry"] = {
            "id": item["id"],
            "token": item["token"],
            "receiver": item["receiver"],
            "cv_link": self.fields["cv_link"].initial,
            "edit_url": context["edit_url"],
            "delete_url": context["delete_url"],
        }
        return context

    def clean_token(self) -> str:
        token = self.cleaned_data["token"]
        if not token:
            raise forms.ValidationError("Token required.")
        return token

    def clean_created(self) -> str:
        """Start the lifetime of a new token now, but never extend an old one."""
        created = self.cleaned_data["created"]
        stored_token = self.initial.get("token")
        replaced = stored_token and self.cleaned_data.get("token") != stored_token
        if created is None or replaced:
            created = timezone.now()
        return created.isoformat()

    def clean(self) -> dict:
        cleaned_data = super().clean()
        if cleaned_data is None:
            return {}
        cleaned_data.pop("cv_link", None)  # Remove 'cv_link' from cleaned_data
        if not self.errors:
            # The form is shown again after saving, with the link of the new token.
            # A refused form keeps the link that works.
            self.token = cleaned_data["token"]
            self.generate_cv_link(self.resume)
        return cleaned_data


class TokenForm(forms.Form):
    token_required = forms.BooleanField(
        required=False, initial=True, label="Token Required"
    )

    @staticmethod
    def set_context(item: dict, context: dict[str, Any]) -> dict[str, Any]:
        context["token"] = {
            "token_required": item.get("token_required", True),
            "edit_flat_url": context["edit_flat_url"],
        }
        return context


class TokenViaGetForm(forms.Form):
    token = forms.CharField(max_length=255, required=True, label="Token")


class TokenPlugin(ListPlugin):
    """
    Generate tokens for a resume.

    If you want to restrict access to a resume's resume, you can generate a token.
    The token can be shared with the resume, and they can access their resume using the token.
    """

    name = "token"
    verbose_name = "CV Token"
    flat_template = "django_resume/plain/token_flat.html"
    flat_form_template = "django_resume/plain/token_flat_form.html"

    @staticmethod
    def get_admin_item_form() -> type[forms.Form]:
        return TokenItemForm

    @staticmethod
    def get_admin_form() -> type[forms.Form]:
        return TokenForm

    @staticmethod
    def get_form_classes() -> dict[str, type[forms.Form]]:
        return {"item": TokenItemForm, "flat": TokenForm}

    @staticmethod
    def token_is_required(plugin_data: object) -> bool:
        if not isinstance(plugin_data, dict) or not isinstance(
            plugin_data.get("items", []), list
        ):
            return True
        # Only an explicit JSON false disables access control. Malformed
        # persisted policies (including 0/null) retain the secure default.
        flat = plugin_data.get("flat", {})
        return (
            not isinstance(flat, dict) or flat.get("token_required", True) is not False
        )

    @staticmethod
    def user_can_bypass_token(request: HttpRequest, resume: Resume | None) -> bool:
        """Return whether the requesting user may read the CV without a token.

        Only the resume owner and staff users skip the token check. Other
        logged-in accounts need a valid token like anonymous visitors. Without
        a ``resume`` the owner is unknown, so only staff users skip the check.
        """
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return False
        if user.is_staff:
            return True
        return resume is not None and user.pk is not None and resume.owner_id == user.pk

    @staticmethod
    def check_permissions(
        request: HttpRequest, plugin_data: object, resume: Resume | None = None
    ) -> None:
        token_required = TokenPlugin.token_is_required(plugin_data)
        if not token_required or TokenPlugin.user_can_bypass_token(request, resume):
            return None
        if not isinstance(plugin_data, dict) or not isinstance(
            plugin_data.get("items", []), list
        ):
            raise PermissionDenied("Invalid token policy.")
        form = TokenViaGetForm(request.GET)
        if not form.is_valid():
            raise PermissionDenied("Token required to access this page.")
        token = form.cleaned_data["token"]
        if token is None:
            raise PermissionDenied("Token required to access this page.")
        admitted = _admit_token_policy(plugin_data.get("items", []))
        token_bytes = token.encode("utf-8")
        matched_token = False
        matched_unexpired_token = False
        now = timezone.now()
        ttl = get_token_ttl()
        for item, stored_token_bytes in admitted:
            # Compare bytes so non-ASCII secrets retain constant-time comparison.
            token_matches = hmac.compare_digest(token_bytes, stored_token_bytes)
            token_is_unexpired = not is_token_expired(item, now=now, ttl=ttl)
            matched_token |= token_matches
            matched_unexpired_token |= token_matches & token_is_unexpired
        if matched_unexpired_token:
            return None
        if matched_token:
            raise PermissionDenied("Token expired.")
        raise PermissionDenied("Invalid token.")

    def get_context(
        self,
        request: HttpRequest,
        plugin_data: dict,
        resume_pk: int,
        *,
        context: dict,
        edit: bool = False,
        theme: str = "plain",
        resume: Resume | None = None,
    ) -> dict:
        # Only load the resume when its owner decides the outcome: a logged-in
        # non-staff user on a token-gated resume.
        user = getattr(request, "user", None)
        if (
            resume is None
            and TokenPlugin.token_is_required(plugin_data)
            and user is not None
            and user.is_authenticated
            and not user.is_staff
        ):
            resume = Resume.objects.filter(pk=resume_pk).first()
        self.check_permissions(request, plugin_data, resume)
        return {}
