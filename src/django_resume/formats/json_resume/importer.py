import hashlib
import json
from copy import deepcopy
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, cast

from django.contrib.auth import get_user_model
from django.forms import CharField, Form
from django.core.exceptions import ValidationError
from django.core.validators import validate_slug
from django.db import IntegrityError, router, transaction

from ...interchange.coordinator import (
    PathConflictError,
    build_document,
    collect_adapters,
    find_adapter,
)
from ...interchange.conflicts import detect_path_conflicts
from ...interchange.pointer import get_pointer, has_pointer, validate_pointer
from ...interchange.report import ImportReport
from ...forms import validate_resume_slug
from ...models import Resume
from ...theme_names import is_valid_theme_name
from ...plugins import plugin_registry
from ...plugins.tokens import TokenPlugin
from ...plugins.about import AboutForm
from ...plugins.identity import IdentityForm
from ...plugins.education import EducationItemForm
from ...plugins.languages import LanguagesItemForm
from ...plugins.skills import validate_skill_badges
from ...plugins.badges import validate_badges, validate_stored_badges
from .export import (
    DJANGO_RESUME_META_VERSION,
    RESERVED_EXPORT_PATHS,
    SOURCE_DOCUMENT_META_KEYS,
    third_party_meta,
    without_access_tokens,
)
from .mapping import is_filled, unimported_item_fields
from .parsing import (
    MAX_INPUT_BYTES as MAX_INPUT_BYTES,
    MAX_INTEGER_DIGITS as MAX_INTEGER_DIGITS,
    JsonResumeImportError,
    check_nesting_depth,
    coerce_document,
    load_document,
    load_document_bytes as load_document_bytes,
)
from .url_fetch import (
    MAX_URL_REDIRECTS as MAX_URL_REDIRECTS,
    URL_FETCH_TIMEOUT_SECONDS as URL_FETCH_TIMEOUT_SECONDS,
    URL_FETCH_TOTAL_SECONDS as URL_FETCH_TOTAL_SECONDS,
    load_document_url as load_document_url,
)
from .validation import (
    MAX_NESTING_DEPTH as MAX_NESTING_DEPTH,
    drop_empty_dates,
    validate_document,
)

FORMAT_ID = "json_resume"
# Only built-ins use these item identity/order-type checks. Extensions may
# have their own item schema and retain their opaque round-trip payloads.
BUILTIN_LIST_PLUGINS = frozenset(
    {
        "awards",
        "cover",
        "education",
        "employed_timeline",
        "freelance_timeline",
        "languages",
        "projects",
        "token",
    }
)


@dataclass
class JsonResumeImport:
    resume: Resume | None
    report: ImportReport


def _validate_restored_plugin_data(plugin_data: object) -> list[str]:
    if not isinstance(plugin_data, dict):
        return ["meta.django_resume.plugin_data must be an object"]
    errors = []
    for plugin_name, payload in plugin_data.items():
        if not isinstance(plugin_name, str):
            errors.append("meta.django_resume.plugin_data keys must be strings")
        if not isinstance(payload, dict):
            errors.append(
                f"meta.django_resume.plugin_data.{plugin_name} must be an object"
            )
            continue
        if plugin_name == "theme":
            for field in ("name", "language"):
                if field not in payload:
                    continue
                value = payload[field]
                if field == "language" and value == "":
                    continue  # Use the active site language.
                if not is_valid_theme_name(value):
                    errors.append(
                        f"meta.django_resume.plugin_data.theme.{field} must be a single "
                        "segment containing only ASCII letters, digits, underscores or hyphens"
                    )
        if (
            plugin_name == "about"
            and "text" in payload
            and not isinstance(payload["text"], str)
        ):
            errors.append("meta.django_resume.plugin_data.about.text must be a string")
        if "flat" in payload and not isinstance(payload["flat"], dict):
            errors.append(
                f"meta.django_resume.plugin_data.{plugin_name}.flat must be an object"
            )
        flat = payload.get("flat")
        if (
            plugin_name == TokenPlugin.name
            and isinstance(flat, dict)
            and "token_required" in flat
            and type(flat["token_required"]) is not bool
        ):
            errors.append(
                "meta.django_resume.plugin_data.token.flat.token_required must be a boolean"
            )
        if "items" in payload:
            if not isinstance(payload["items"], list):
                errors.append(
                    f"meta.django_resume.plugin_data.{plugin_name}.items must be a list"
                )
            elif not all(isinstance(item, dict) for item in payload["items"]):
                errors.append(
                    "meta.django_resume.plugin_data."
                    f"{plugin_name}.items must contain objects"
                )
        if plugin_name in BUILTIN_LIST_PLUGINS and isinstance(
            payload.get("items"), list
        ):
            seen = set()
            for index, item in enumerate(payload["items"]):
                if not isinstance(item, dict):
                    continue  # reported above
                field = f"meta.django_resume.plugin_data.{plugin_name}.items[{index}]"
                item_id = item.get("id")
                if not isinstance(item_id, str) or not item_id.strip():
                    errors.append(f"{field}.id must be a nonempty string")
                elif "/" in item_id:
                    errors.append(f"{field}.id must not contain a slash")
                elif item_id in seen:
                    errors.append(f"{field}.id duplicates {item_id!r}")
                else:
                    seen.add(item_id)
                if "position" in item and type(item["position"]) is not int:
                    errors.append(f"{field}.position must be an integer when present")
        errors.extend(
            _item_badge_errors(
                plugin_name,
                payload,
                prefix="meta.django_resume.plugin_data.",
                validate=validate_stored_badges,
            )
        )
    return errors


def _item_badge_errors(
    plugin_name: str,
    payload: dict,
    *,
    prefix: str = "",
    validate: Callable[[object], None] = validate_badges,
) -> list[str]:
    errors: list[str] = []
    if plugin_name in {"projects", "employed_timeline", "freelance_timeline"}:
        items = payload.get("items", [])
        if isinstance(items, list):
            for index, item in enumerate(items):
                if not isinstance(item, dict) or "badges" not in item:
                    continue
                try:
                    validate(item["badges"])
                except ValidationError as exc:
                    errors.extend(
                        f"{prefix}{plugin_name}.items[{index}].badges: {message}"
                        for message in exc.messages
                    )
    return errors


def _editor_length_errors(
    path: str, values: dict, form_class: type[Form], names: tuple[str, ...]
) -> list[str]:
    errors = []
    for name in names:
        limit = cast(CharField, form_class.base_fields[name]).max_length
        if limit is not None and len(values.get(name, "")) > limit:
            errors.append(
                f"{path}.{name} exceeds editor maximum length of {limit} characters"
            )
    return errors


def _adapter_editor_errors(plugin_name: str, payload: dict) -> list[str]:
    """Check prepared built-in values against their editor's length limits.

    Validate after mapping, without trimming or otherwise changing source
    values. Opaque extension payloads stay untouched.
    """
    errors = []
    flat_fields = {
        "about": (AboutForm, ("text",)),
        "identity": (IdentityForm, ("tagline", "location_name")),
    }
    item_fields = {
        "education": (EducationItemForm, ("school_name", "degree", "area")),
        "languages": (LanguagesItemForm, ("note",)),
    }
    if plugin_name in flat_fields:
        errors.extend(
            _editor_length_errors(plugin_name, payload, *flat_fields[plugin_name])
        )
    if plugin_name in item_fields:
        form_class, names = item_fields[plugin_name]
        for index, item in enumerate(payload.get("items", [])):
            errors.extend(
                _editor_length_errors(
                    f"{plugin_name}.items[{index}]", item, form_class, names
                )
            )
    errors.extend(_item_badge_errors(plugin_name, payload))
    if plugin_name == "skills" and "badges" in payload:
        try:
            validate_skill_badges(payload["badges"])
        except ValidationError as exc:
            errors.extend(f"skills.badges: {message}" for message in exc.messages)
    return errors


def _collect_adapter_plugin_data(document: dict, registry) -> tuple[dict, ImportReport]:
    plugin_data = {}
    report = ImportReport()
    adapters = []
    for plugin in registry.get_all_plugins():
        adapter = find_adapter(plugin, "get_import_adapters", FORMAT_ID)
        if adapter is None:
            report.omitted_plugins[plugin.name] = f"no {FORMAT_ID} import adapter"
            continue
        adapters.append((plugin.name, adapter))

    claims: dict[str, list[str]] = {}
    for plugin_name, adapter in adapters:
        source_paths = getattr(adapter, "source_paths", None)
        if source_paths is None:
            raise JsonResumeImportError(
                f"Import adapter for plugin {plugin_name!r} has no source_paths"
            )
        for path in source_paths:
            try:
                validate_pointer(path)
            except ValueError as exc:
                raise JsonResumeImportError(
                    f"Import adapter for plugin {plugin_name!r} declares an "
                    "unsupported source path"
                ) from exc
            claims.setdefault(path, []).append(plugin_name)
    conflict = detect_path_conflicts(claims)
    if conflict is not None:
        if conflict.kind == "duplicate":
            names = ", ".join(conflict.claimers or [])
            raise JsonResumeImportError(
                f"Multiple import adapters claim source path {conflict.path!r}: {names}"
            )
        if conflict.parent is not None and conflict.child is not None:
            raise JsonResumeImportError(
                f"Overlapping import source paths {conflict.parent!r} "
                f"and {conflict.child!r}"
            )

    for plugin_name, adapter in adapters:
        if not any(has_pointer(document, path) for path in adapter.source_paths):
            report.omitted_plugins[plugin_name] = "source paths absent"
            continue
        result = adapter.import_data(document)
        report.notes.extend(result.notes)
        if result.plugin_data:
            report.validation_errors.extend(
                _adapter_editor_errors(plugin_name, result.plugin_data)
            )
            plugin_data[plugin_name] = result.plugin_data
            report.mapped_plugins.append(plugin_name)
        else:
            report.omitted_plugins[plugin_name] = "adapter produced no plugin data"
    report.notes.extend(_unclaimed_basics_notes(document, adapters))
    report.mapped_plugins.sort()
    report.omitted_plugins = dict(sorted(report.omitted_plugins.items()))
    return plugin_data, report


def _unclaimed_basics_notes(document: dict, adapters: list) -> list[str]:
    """Report filled ``basics`` keys that no import adapter claims.

    ``basics`` is shared by several adapters (identity, about), so the check
    runs here rather than in one adapter, which may not run at all.
    """
    basics = document.get("basics")
    if not isinstance(basics, dict):
        return []
    source_paths = [
        path for _plugin_name, adapter in adapters for path in adapter.source_paths
    ]
    # An adapter claiming all of ``basics`` consumes every basics key itself.
    if "/basics" in source_paths:
        return []
    claimed = {
        path.split("/")[2] for path in source_paths if path.startswith("/basics/")
    }
    return unimported_item_fields("basics", basics, claimed)


def _build_source_adapter_document(
    *,
    plugin_data: dict,
    owner,
    slug: str,
    name: str,
    registry,
) -> tuple[dict | None, list[str]]:
    shadow_resume = Resume(
        name=name,
        slug=slug,
        owner=owner,
        plugin_data=deepcopy(plugin_data),
        integration_data={},
    )
    try:
        resolved, _omitted = collect_adapters(
            registry.get_all_plugins(), shadow_resume, FORMAT_ID
        )
        document, _notes = build_document(
            resolved, reserved_paths=RESERVED_EXPORT_PATHS
        )
    except PathConflictError as exc:
        return None, [
            "source JSON Resume document was not stored for exact re-export "
            f"because export adapters conflict: {exc}"
        ]
    return document, []


def _validate_resume_metadata(*, slug: str, name: str) -> None:
    slug_max_length = cast(int, Resume._meta.get_field("slug").max_length)
    if len(slug) > slug_max_length:
        raise JsonResumeImportError(
            f"Resume slug exceeds maximum length of {slug_max_length} characters",
            field="slug",
        )
    try:
        validate_slug(slug)
    except ValidationError as exc:
        raise JsonResumeImportError(
            f"Invalid resume slug {slug!r}", field="slug"
        ) from exc
    try:
        validate_resume_slug(slug)
    except ValidationError as exc:
        raise JsonResumeImportError(exc.messages[0], field="slug") from exc

    name_max_length = cast(int, Resume._meta.get_field("name").max_length)
    if len(name) > name_max_length:
        raise JsonResumeImportError(
            f"Resume name exceeds maximum length of {name_max_length} characters",
            field="name",
        )


@dataclass
class JsonResumeImportPlan:
    slug: str
    name: str
    plugin_data: dict
    integration_data: dict
    restore_django_resume_data: bool
    # Top-level portable sections that no created plugin data came from.
    unmapped_sections: list[str]

    def digest(self, report: ImportReport) -> str:
        """Return a stable digest of the planned rows and the report."""
        payload = {
            "slug": self.slug,
            "name": self.name,
            "plugin_data": self.plugin_data,
            "integration_data": self.integration_data,
            "restore_django_resume_data": self.restore_django_resume_data,
            "unmapped_sections": self.unmapped_sections,
            "report": asdict(report),
        }
        # ASCII escapes keep lone surrogates (valid JSON escapes) encodable.
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode("ascii")
        return hashlib.sha256(encoded).hexdigest()


@dataclass
class PreparedJsonResumeImport:
    """Planned create import computed without touching the database.

    ``plan`` is ``None`` when the document is invalid; ``report`` then carries
    the validation errors. Otherwise ``plan`` holds exactly the values the
    create writer stores.
    """

    plan: JsonResumeImportPlan | None
    report: ImportReport


def _adapter_source_roots(registry, plugin_names: set[str]) -> set[str]:
    """Top-level document keys claimed by the named plugins' import adapters."""
    roots = set()
    for plugin in registry.get_all_plugins():
        if plugin.name not in plugin_names:
            continue
        adapter = find_adapter(plugin, "get_import_adapters", FORMAT_ID)
        for path in getattr(adapter, "source_paths", None) or ():
            root = path.split("/")[1] if path.startswith("/") else path
            if root:
                roots.add(root)
    return roots


def _restored_section_roots(registry, plugin_names: set[str]) -> set[str]:
    """Top-level document keys whose facts the named restored plugins carry.

    A plugin without an import adapter, such as the freelance timeline, still
    covers the sections it exports.
    """
    roots = _adapter_source_roots(registry, plugin_names)
    for plugin in registry.get_all_plugins():
        if plugin.name not in plugin_names:
            continue
        adapter = find_adapter(plugin, "get_export_adapters", FORMAT_ID)
        for path in getattr(adapter, "owned_paths", None) or ():
            # Invalid declarations are reported when the adapters are resolved.
            roots.add(path.removeprefix("/").split("/")[0])
    return roots


def _invalid_import(errors: list[str]) -> PreparedJsonResumeImport:
    return PreparedJsonResumeImport(
        plan=None, report=ImportReport(valid=False, validation_errors=errors)
    )


@dataclass
class _Envelope:
    """The private ``meta.django_resume`` data this import may use."""

    data: dict
    notes: list[str]
    # Its version is not supported, so portable mode reads nothing from it.
    ignored: bool = False


def _read_envelope(document: dict, *, restore: bool) -> _Envelope | str:
    """Return the envelope or the reason why it makes the document invalid."""
    envelope = get_pointer(document, "/meta/django_resume", None)
    if envelope is None:
        return _Envelope(data={}, notes=[])
    if not isinstance(envelope, dict):
        return "meta.django_resume must be an object"
    if "version" in envelope:
        version = envelope["version"]
        if type(version) is int and version == DJANGO_RESUME_META_VERSION:
            return _Envelope(data=envelope, notes=[])
        message = "meta.django_resume.version must be the supported integer 1"
        if restore:
            return message
        # Portable mode must not retain private data for a later exact export.
        return _Envelope(
            data={},
            notes=[f"{message}; private envelope ignored in portable mode"],
            ignored=True,
        )
    notes = []
    if envelope and restore:
        notes.append(
            "accepted legacy meta.django_resume envelope without version as v1"
        )
    return _Envelope(data=envelope, notes=notes)


def _plan_integration_data(
    document: dict,
    envelope: _Envelope,
    *,
    plugin_data: dict,
    source_adapter_document: dict | None,
    keep_source_document: bool,
) -> tuple[dict, list[str]]:
    """Return what later exports need from the source document, and report notes."""
    state: dict[str, Any] = {"source_plugin_data": deepcopy(plugin_data)}
    notes = []
    if keep_source_document:
        state["source_document"] = deepcopy(document)
    if source_adapter_document is not None:
        state["source_adapter_document"] = source_adapter_document
        if keep_source_document:
            notes.append(
                "stored source JSON Resume document for exact re-export while mapped "
                "projection and plugin data remain unchanged"
            )
    meta = document.get("meta")
    meta_extensions = third_party_meta(meta)
    if meta_extensions:
        state["meta_extensions"] = meta_extensions
        notes.append(
            "stored third-party meta key(s) "
            f"{', '.join(sorted(meta_extensions))} for re-export"
        )
    stale_meta_keys = sorted(
        key
        for key in SOURCE_DOCUMENT_META_KEYS
        if isinstance(meta, dict) and key in meta
    )
    if stale_meta_keys:
        notes.append(
            f"meta {', '.join(stale_meta_keys)} describe the source document and "
            "are re-exported only while the resume is unchanged"
        )
    preserved_extensions = envelope.data.get("preserved_extensions")
    if isinstance(preserved_extensions, list):
        state["preserved_extensions"] = deepcopy(preserved_extensions)
        notes.append("stored meta.django_resume.preserved_extensions")
    return {"json_resume": state}, notes


def prepare_resume_import(
    document: dict,
    *,
    slug: str,
    name: str | None = None,
    owner=None,
    registry=None,
    restore_django_resume_data: bool = True,
) -> PreparedJsonResumeImport:
    """Plan a create import without database access or creating a resume.

    Validates the document and nesting before schema/adapter/copy work, resolves
    plugin mappings and resume metadata, and returns the plan and import report.
    Does not check slug availability; ``create_prepared_import`` does that.
    Raises ``JsonResumeImportError`` for unsupported nesting, recursion
    exhaustion, adapter conflicts and invalid slug/name metadata.
    """
    document = coerce_document(document)
    check_nesting_depth(document)
    try:
        return _prepare_resume_import(
            document,
            slug=slug,
            name=name,
            owner=owner,
            registry=registry,
            restore_django_resume_data=restore_django_resume_data,
        )
    except RecursionError as exc:
        raise JsonResumeImportError("Input nesting exceeds supported limits") from exc


def _prepare_resume_import(
    document: dict,
    *,
    slug: str,
    name: str | None = None,
    owner=None,
    registry=None,
    restore_django_resume_data: bool = True,
) -> PreparedJsonResumeImport:
    """Plan a create import of a JSON Resume document without database access.

    Validates the document, resolves the round-trip envelope or plugin adapter
    mappings, the resume name and the integration data, and returns the plan
    plus the import report. It never creates a resume and does not check slug
    availability; ``create_prepared_import`` does that at creation time.
    Raises ``JsonResumeImportError`` for adapter conflicts and invalid
    slug/name metadata.
    """
    registry = registry or plugin_registry
    document, normalization_notes = drop_empty_dates(document)
    errors = validate_document(document)
    if errors:
        prepared = _invalid_import(errors)
        prepared.report.notes.extend(normalization_notes)
        return prepared

    envelope = _read_envelope(document, restore=restore_django_resume_data)
    if isinstance(envelope, str):
        return _invalid_import([envelope])
    portable_sections = sorted(set(document) - {"$schema", "meta"})
    if restore_django_resume_data and "plugin_data" in envelope.data:
        envelope_errors = _validate_restored_plugin_data(envelope.data["plugin_data"])
        if envelope_errors:
            return _invalid_import(envelope_errors)
        # Also keeps the tokens out of the source document stored for re-export.
        tokenless = without_access_tokens(document)
        if tokenless is not document:
            document = tokenless
            envelope.data = document["meta"]["django_resume"]
            envelope.notes.append(
                "CV access tokens are not imported; links to the original resume "
                "do not open the new one"
            )
        plugin_data = deepcopy(envelope.data["plugin_data"])
        report = ImportReport(restored_plugins=sorted(plugin_data))
        report.notes.append("restored plugin data from meta.django_resume.plugin_data")
        unmapped_sections = portable_sections
        source_roots = _restored_section_roots(registry, set(plugin_data))
    else:
        plugin_data, report = _collect_adapter_plugin_data(document, registry)
        source_roots = _adapter_source_roots(registry, set(report.mapped_plugins))
        unmapped_sections = [
            section for section in portable_sections if section not in source_roots
        ]

    unimported_sections = [
        section
        for section in unmapped_sections
        if section not in source_roots and is_filled(document[section])
    ]
    if unimported_sections:
        report.notes.append(
            f"section(s) {', '.join(unimported_sections)} not imported into any plugin"
        )
    report.notes[:0] = normalization_notes + envelope.notes
    if report.validation_errors:
        report.valid = False
        return PreparedJsonResumeImport(plan=None, report=report)
    resume_name = name or get_pointer(document, "/basics/name", "") or slug
    _validate_resume_metadata(slug=slug, name=resume_name)
    not_stored_because = None
    if envelope.ignored:
        not_stored_because = "the unsupported meta.django_resume envelope was ignored"
    elif not restore_django_resume_data and "plugin_data" in envelope.data:
        not_stored_because = "meta.django_resume.plugin_data was ignored"
    if not_stored_because:
        report.notes.append(
            "did not store source JSON Resume document for exact re-export because "
            f"{not_stored_because}"
        )
    source_adapter_document, source_notes = _build_source_adapter_document(
        plugin_data=plugin_data,
        owner=owner,
        slug=slug,
        name=resume_name,
        registry=registry,
    )
    integration_data, integration_notes = _plan_integration_data(
        document,
        envelope,
        plugin_data=plugin_data,
        source_adapter_document=source_adapter_document,
        keep_source_document=not_stored_because is None,
    )
    report.notes.extend(source_notes + integration_notes)
    return PreparedJsonResumeImport(
        plan=JsonResumeImportPlan(
            slug=slug,
            name=resume_name,
            plugin_data=plugin_data,
            integration_data=integration_data,
            restore_django_resume_data=restore_django_resume_data,
            unmapped_sections=unmapped_sections,
        ),
        report=report,
    )


def create_prepared_import(
    prepared: PreparedJsonResumeImport, *, owner
) -> JsonResumeImport:
    """Create the new resume for a prepared import; the sole import writer.

    Refuses an existing slug, and maps a unique-slug race at insert time to the
    same error, so an existing resume is never overwritten.
    """
    plan = prepared.plan
    if plan is None:
        return JsonResumeImport(resume=None, report=prepared.report)
    resume = Resume(
        name=plan.name,
        slug=plan.slug,
        owner=owner,
        plugin_data=plan.plugin_data,
        integration_data=plan.integration_data,
    )
    # Choose the write database once: the slug check, the atomic block and the
    # insert all use it, so a routed import never splits across aliases.
    alias = router.db_for_write(Resume, instance=resume)
    resumes = Resume.objects.using(alias)
    if resumes.filter(slug=plan.slug).exists():
        raise JsonResumeImportError(
            f"A resume with slug {plan.slug!r} already exists", field="slug"
        )
    try:
        with transaction.atomic(using=alias):
            resume.save(using=alias, force_insert=True)
    except IntegrityError as exc:
        # Query after the savepoint has rolled back, on the writer database.
        if not resumes.filter(slug=plan.slug).exists():
            raise
        raise JsonResumeImportError(
            f"A resume with slug {plan.slug!r} already exists", field="slug"
        ) from exc
    return JsonResumeImport(resume=resume, report=prepared.report)


def import_resume_document(
    document: dict,
    *,
    owner,
    slug: str,
    name: str | None = None,
    registry=None,
    restore_django_resume_data: bool = True,
) -> JsonResumeImport:
    """Create a new resume from a JSON Resume document."""
    prepared = prepare_resume_import(
        document,
        slug=slug,
        name=name,
        owner=owner,
        registry=registry,
        restore_django_resume_data=restore_django_resume_data,
    )
    return create_prepared_import(prepared, owner=owner)


def import_resume_file(
    path: str | Path,
    *,
    owner,
    slug: str,
    name: str | None = None,
    registry=None,
    restore_django_resume_data: bool = True,
) -> JsonResumeImport:
    document = load_document(path)
    return import_resume_document(
        document,
        owner=owner,
        slug=slug,
        name=name,
        registry=registry,
        restore_django_resume_data=restore_django_resume_data,
    )


def get_owner(username: str):
    user_model = get_user_model()
    try:
        return user_model.objects.get(**{user_model.USERNAME_FIELD: username})
    except user_model.DoesNotExist as exc:
        raise JsonResumeImportError(
            f"No user found with username {username!r}"
        ) from exc
