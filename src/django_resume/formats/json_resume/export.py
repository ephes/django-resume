import json
from dataclasses import dataclass
from copy import deepcopy
from itertools import zip_longest

from ...interchange.coordinator import build_document, collect_adapters
from ...interchange.pointer import get_pointer
from ...interchange.report import ExportReport
from ...models import Resume
from ...plugins import plugin_registry
from .validation import MAX_NESTING_DEPTH, validate_document

FORMAT_ID = "json_resume"
DJANGO_RESUME_META_VERSION = 1
# The private round-trip envelope is written by the exporter itself. Adapters
# may not declare it, anything inside it, or an ancestor such as ``/meta``.
RESERVED_EXPORT_PATHS = ("/meta/django_resume",)
_TOKEN_ITEMS_PATH = "/meta/django_resume/plugin_data/token/items"
# Schema-defined ``meta`` keys that describe one concrete document (its
# location, version and modification time). They go stale once the resume is
# edited, so only third-party ``meta`` keys are carried over to new exports.
SOURCE_DOCUMENT_META_KEYS = frozenset({"canonical", "lastModified", "version"})


def third_party_meta(meta: object) -> dict:
    """Return the ``meta`` keys that are neither schema-defined nor ours."""
    if not isinstance(meta, dict):
        return {}
    return {
        key: deepcopy(value)
        for key, value in meta.items()
        if key != "django_resume" and key not in SOURCE_DOCUMENT_META_KEYS
    }


@dataclass
class JsonResumeExport:
    document: dict
    report: ExportReport


def portable_document(document: dict) -> dict:
    """Return a JSON Resume document suitable for external tools.

    django-resume's private round-trip envelope lives at
    ``meta.django_resume``. External JSON Resume themes should not receive that
    data by default because it can contain application-private plugin payloads.
    """
    result = deepcopy(document)
    meta = result.get("meta")
    if isinstance(meta, dict) and "django_resume" in meta:
        del meta["django_resume"]
        if not meta:
            del result["meta"]
    return result


def without_access_tokens(document: dict) -> dict:
    """Return the document without the CV access tokens in its private envelope.

    A token opens exactly the resume it was created for. In an export it would
    be a leaked secret, and in an import it would open the copy as well. The
    setting whether a token is required stays. Malformed items stay too: they
    deny access, and an import refuses them. Returns a copy only when tokens
    were dropped.
    """
    items = get_pointer(document, _TOKEN_ITEMS_PATH)
    if not isinstance(items, list) or not items:
        return document
    result = deepcopy(document)
    get_pointer(result, "/meta/django_resume/plugin_data/token")["items"] = []
    return result


def _is_json_snapshot(value: object, depth: int = 1) -> bool:
    # The encoder also accepts tuples and coerces non-string object keys.
    # Refuse those before comparing snapshots of stored JSON.
    if isinstance(value, dict):
        return depth <= MAX_NESTING_DEPTH and all(
            isinstance(key, str) and _is_json_snapshot(child, depth + 1)
            for key, child in value.items()
        )
    if isinstance(value, list):
        return depth <= MAX_NESTING_DEPTH and all(
            _is_json_snapshot(child, depth + 1) for child in value
        )
    return value is None or isinstance(value, (str, bool, int, float))


def _same_json(left: object, right: object) -> bool:
    """Compare canonical JSON without assembling either serialized snapshot."""
    encoder = json.JSONEncoder(sort_keys=True, allow_nan=False)
    try:
        if not (_is_json_snapshot(left) and _is_json_snapshot(right)):
            return False
        return all(
            a == b
            for a, b in zip_longest(encoder.iterencode(left), encoder.iterencode(right))
        )
    except (TypeError, ValueError, RecursionError):
        return False


def _same_projection(document: dict, stored: dict) -> bool:
    """Compare adapter projections, ignoring the order of ``work`` entries.

    Projections stored by earlier releases list work oldest first. A changed
    order of the items themselves still shows in the stored plugin data.
    """
    if _same_json(document, stored):
        return True
    work, stored_work = document.get("work"), stored.get("work")
    if not isinstance(work, list) or not isinstance(stored_work, list):
        return False
    if not (_is_json_snapshot(work) and _is_json_snapshot(stored_work)):
        return False

    def canonical(entry: object) -> str:
        return json.dumps(entry, sort_keys=True)

    return _same_json(
        {**document, "work": sorted(work, key=canonical)},
        {**stored, "work": sorted(stored_work, key=canonical)},
    )


def _source_document_for_unchanged_import(
    resume: Resume, document: dict
) -> dict | None:
    integration_data = resume.integration_data
    if not isinstance(integration_data, dict):
        return None
    json_resume_state = integration_data.get("json_resume", {})
    if not isinstance(json_resume_state, dict):
        return None
    source_document = json_resume_state.get("source_document")
    source_adapter_document = json_resume_state.get("source_adapter_document")
    source_plugin_data = json_resume_state.get("source_plugin_data")
    if not isinstance(source_document, dict) or not isinstance(
        source_adapter_document, dict
    ):
        return None
    if not isinstance(source_plugin_data, dict) or not _same_json(
        resume.plugin_data, source_plugin_data
    ):
        return None
    if not _same_projection(document, source_adapter_document):
        return None
    return deepcopy(source_document)


def export_resume(resume: Resume, *, registry=None) -> JsonResumeExport:
    """Assemble, validate, and report a JSON Resume document for ``resume``.

    Raises ``PathConflictError`` (from the coordinator) on adapter
    misconfiguration; callers decide how to surface that.
    """
    registry = registry or plugin_registry
    plugins = registry.get_all_plugins()
    resolved, omitted = collect_adapters(plugins, resume, FORMAT_ID)
    document, notes = build_document(resolved, reserved_paths=RESERVED_EXPORT_PATHS)
    source_document = _source_document_for_unchanged_import(resume, document)
    if source_document is not None:
        document = source_document
        notes.append(
            "re-exported unchanged source JSON Resume document because plugin data "
            "is unchanged"
        )
    else:
        django_resume_meta = {
            "version": DJANGO_RESUME_META_VERSION,
            "plugin_data": deepcopy(resume.plugin_data),
        }
        integration_data = resume.integration_data
        if not isinstance(integration_data, dict):
            integration_data = {}
        json_resume_state = integration_data.get("json_resume", {})
        if not isinstance(json_resume_state, dict):
            json_resume_state = {}
        preserved_extensions = json_resume_state.get("preserved_extensions")
        if isinstance(preserved_extensions, list):
            django_resume_meta["preserved_extensions"] = deepcopy(preserved_extensions)
        meta = document.setdefault("meta", {})
        meta_extensions = third_party_meta(json_resume_state.get("meta_extensions"))
        for key, value in meta_extensions.items():
            meta.setdefault(key, value)
        if meta_extensions:
            notes.append(
                "re-exported third-party meta key(s) "
                f"{', '.join(sorted(meta_extensions))} stored at import"
            )
        meta["django_resume"] = django_resume_meta
    tokenless = without_access_tokens(document)
    if tokenless is not document:
        document = tokenless
        notes.append("CV access tokens are not exported")
    errors = validate_document(document)
    report = ExportReport(
        mapped_plugins=sorted(item.plugin_name for item in resolved),
        omitted_plugins=dict(sorted(omitted.items())),
        notes=notes,
        valid=not errors,
        validation_errors=errors,
    )
    return JsonResumeExport(document=document, report=report)
