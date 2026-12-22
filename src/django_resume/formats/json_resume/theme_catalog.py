"""Which JSON Resume themes this site offers and may install, from its settings."""

import re
from dataclasses import dataclass

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from .theme_errors import JsonResumeThemeError, UnknownThemeCatalogKey

THEME_PACKAGE_RE = re.compile(
    r"^(?:jsonresume-theme-[a-z0-9][a-z0-9._-]*|"
    r"@jsonresume/jsonresume-theme-[a-z0-9][a-z0-9._-]*)$"
)

THEME_CATALOG_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")

THEME_EXACT_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+){2}(?:[-+][0-9A-Za-z.-]+)?$")

# The ``resumed`` renderer installed next to every theme. Pinned so an install
# never silently picks up a newly published release; override per deployment
# with DJANGO_RESUME_JSON_RESUME_RESUMED_VERSION (exact version only).
RESUMED_VERSION = "7.0.0"

DEFAULT_THEME_CATALOG = (
    {
        "key": "even",
        "package": "jsonresume-theme-even",
        "version": "0.26.1",
        "display_name": "Even",
        "description": "A clean, balanced JSON Resume theme with strong defaults.",
        "preview_image": "https://jsonresume.org/img/themes/even.png",
        "registry_preview_url": "https://registry.jsonresume.org/themes/even",
        "enabled": True,
    },
    {
        "key": "flat",
        "package": "jsonresume-theme-flat",
        "version": "0.3.7",
        "display_name": "Flat",
        "description": "A compact flat layout for straightforward resumes.",
        "preview_image": "https://jsonresume.org/img/themes/flat.png",
        "registry_preview_url": "https://registry.jsonresume.org/themes/flat",
        "enabled": True,
    },
    {
        "key": "stackoverflow",
        "package": "jsonresume-theme-stackoverflow",
        "version": "3.3.0",
        "display_name": "Stack Overflow",
        "description": "A technical resume style inspired by developer profiles.",
        "preview_image": "https://jsonresume.org/img/themes/stackoverflow.png",
        "registry_preview_url": "https://registry.jsonresume.org/themes/stackoverflow",
        "enabled": True,
    },
    {
        "key": "colophon",
        "package": "jsonresume-theme-colophon",
        "version": "0.2.0",
        "display_name": "Colophon",
        "description": "A precise editorial theme with restrained typography.",
        "preview_image": "https://jsonresume.org/img/themes/colophon.png",
        "registry_preview_url": "https://registry.jsonresume.org/themes/colophon",
        "enabled": True,
    },
    {
        "key": "claude",
        "package": "jsonresume-theme-claude",
        "version": "1.0.0",
        "display_name": "Claude",
        "description": "A modern theme with generous spacing and clear sections.",
        "preview_image": "https://jsonresume.org/img/themes/claude.png",
        "registry_preview_url": "https://registry.jsonresume.org/themes/claude",
        "enabled": True,
    },
    {
        "key": "creative-confidence",
        "package": "jsonresume-theme-creative-confidence",
        "version": "1.0.0",
        "display_name": "Creative Confidence",
        "description": "A polished visual theme for creative professional resumes.",
        "preview_image": "https://jsonresume.org/img/themes/creative-confidence.png",
        "registry_preview_url": "https://registry.jsonresume.org/themes/creative-confidence",
        "enabled": True,
    },
)


@dataclass(frozen=True)
class ThemeCatalogEntry:
    key: str
    package: str
    version: str
    display_name: str
    description: str
    preview_image: str
    registry_preview_url: str
    enabled: bool


def is_theme_package_name(value: str) -> bool:
    return bool(THEME_PACKAGE_RE.fullmatch(value))


def validate_theme_name(package_name: str) -> None:
    if not is_theme_package_name(package_name):
        raise JsonResumeThemeError(f"Unsupported JSON Resume theme {package_name!r}")


def execution_flag(name: str) -> bool:
    """Execution privileges require typed Django settings, never truthiness."""
    value = getattr(settings, name, False)
    if type(value) is not bool:
        raise ImproperlyConfigured(f"{name} must be a boolean (True or False)")
    return value


def dynamic_theme_install_allowed() -> bool:
    return execution_flag("DJANGO_RESUME_JSON_RESUME_ALLOW_DYNAMIC_THEME_INSTALL")


def catalog_theme_install_allowed() -> bool:
    return execution_flag("DJANGO_RESUME_JSON_RESUME_ALLOW_CATALOG_THEME_INSTALL")


def resumed_version() -> str:
    configured = getattr(
        settings, "DJANGO_RESUME_JSON_RESUME_RESUMED_VERSION", RESUMED_VERSION
    )
    if not isinstance(configured, str) or not THEME_EXACT_VERSION_RE.fullmatch(
        configured
    ):
        raise JsonResumeThemeError(
            "DJANGO_RESUME_JSON_RESUME_RESUMED_VERSION must be an exact version"
        )
    return configured


def theme_catalog() -> tuple[ThemeCatalogEntry, ...]:
    configured = getattr(settings, "DJANGO_RESUME_JSON_RESUME_THEME_CATALOG", None)
    raw_catalog = DEFAULT_THEME_CATALOG if configured is None else configured
    return tuple(_catalog_entries(raw_catalog))


def catalog_theme(key: str, *, enabled_only: bool = True) -> ThemeCatalogEntry:
    for entry in theme_catalog():
        if entry.key == key and (entry.enabled or not enabled_only):
            return entry
    raise UnknownThemeCatalogKey(f"Unknown JSON Resume theme catalog key {key!r}")


def _catalog_entries(raw_catalog) -> list[ThemeCatalogEntry]:
    if isinstance(raw_catalog, dict):
        iterable = []
        for key, item in raw_catalog.items():
            embedded_key = key
            if isinstance(item, dict):
                embedded_key = item.get("key", key)
                item = {**item, "key": key}
            elif isinstance(item, ThemeCatalogEntry):
                embedded_key = item.key
            if embedded_key != key:
                raise JsonResumeThemeError(
                    f"JSON Resume theme catalog mapping key {key!r} "
                    f"does not match embedded key {embedded_key!r}"
                )
            iterable.append(item)
    else:
        iterable = list(raw_catalog)
    entries = [_catalog_entry(item) for item in iterable]
    seen = set()
    enabled_pins: dict[str, ThemeCatalogEntry] = {}
    for entry in entries:
        if entry.key in seen:
            raise JsonResumeThemeError(
                f"Duplicate JSON Resume theme catalog key {entry.key!r}"
            )
        seen.add(entry.key)
        if entry.enabled:
            previous = enabled_pins.setdefault(entry.package, entry)
            if previous.version != entry.version:
                raise JsonResumeThemeError(
                    f"Conflicting JSON Resume theme catalog pins for {entry.package!r}: "
                    f"{previous.key!r} pins {previous.version}, "
                    f"{entry.key!r} pins {entry.version}"
                )
    return entries


def _catalog_entry(item) -> ThemeCatalogEntry:
    if isinstance(item, ThemeCatalogEntry):
        entry = item
    elif isinstance(item, dict):
        entry = ThemeCatalogEntry(
            key=str(item.get("key", "")),
            package=str(item.get("package", "")),
            version=str(item.get("version", "")),
            display_name=str(item.get("display_name", "")),
            description=str(item.get("description", "")),
            preview_image=str(item.get("preview_image", "")),
            registry_preview_url=str(item.get("registry_preview_url", "")),
            enabled=item.get("enabled", True),
        )
    else:
        raise JsonResumeThemeError("JSON Resume theme catalog entries must be objects")
    _validate_catalog_entry(entry)
    return entry


def _validate_catalog_entry(entry: ThemeCatalogEntry) -> None:
    if not THEME_CATALOG_KEY_RE.fullmatch(entry.key):
        raise JsonResumeThemeError(
            f"Invalid JSON Resume theme catalog key {entry.key!r}"
        )
    if not is_theme_package_name(entry.package):
        raise JsonResumeThemeError(
            f"Invalid JSON Resume theme package {entry.package!r}"
        )
    if not THEME_EXACT_VERSION_RE.fullmatch(entry.version):
        raise JsonResumeThemeError(
            f"JSON Resume theme catalog entry {entry.key!r} must pin an exact version"
        )
    if not entry.display_name:
        raise JsonResumeThemeError(
            f"JSON Resume theme catalog entry {entry.key!r} needs a display name"
        )
    if not isinstance(entry.enabled, bool):
        raise JsonResumeThemeError(
            f"JSON Resume theme catalog entry {entry.key!r} enabled must be a boolean"
        )
