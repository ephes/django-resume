"""Search, select and render JSON Resume themes.

This is the import path for host projects. The catalog, the cache with the
installed themes and the process runner have their own modules.
"""

import json
import os
import shutil
import stat
import sys
import tempfile
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from urllib.request import urlopen

from django.db import DatabaseError, router, transaction

from ...models import Resume
from . import theme_cache, theme_files, theme_process
from .export import export_resume, portable_document
from .theme_cache import (
    _cache_path as _cache_path,  # used by host projects
    cache_dir as cache_dir,
    catalog_theme_installed as catalog_theme_installed,
    catalog_themes_installed as catalog_themes_installed,
    install_catalog_theme as install_catalog_theme,
    install_catalog_themes as install_catalog_themes,
    install_theme as install_theme,
    requested_catalog_themes as requested_catalog_themes,
)
from .theme_catalog import (
    DEFAULT_THEME_CATALOG as DEFAULT_THEME_CATALOG,
    RESUMED_VERSION as RESUMED_VERSION,
    THEME_CATALOG_KEY_RE as THEME_CATALOG_KEY_RE,
    THEME_EXACT_VERSION_RE as THEME_EXACT_VERSION_RE,
    THEME_PACKAGE_RE as THEME_PACKAGE_RE,
    ThemeCatalogEntry,
    catalog_theme,
    catalog_theme_install_allowed as catalog_theme_install_allowed,
    dynamic_theme_install_allowed as dynamic_theme_install_allowed,
    execution_flag as execution_flag,
    is_theme_package_name,
    resumed_version as resumed_version,
    theme_catalog as theme_catalog,
    validate_theme_name,
)
from .theme_errors import (
    CatalogThemeNotInstalled,
    JsonResumeThemeError,
    ThemeOwnershipChanged,
    ThemePublicationUncertain as ThemePublicationUncertain,
    UnknownThemeCatalogKey as UnknownThemeCatalogKey,
)

NPM_SEARCH_URL = "https://registry.npmjs.org/-/v1/search"

THEME_SEARCH_SIZE = 100


@dataclass(frozen=True)
class ThemeSearchResult:
    name: str
    version: str
    description: str
    keywords: tuple[str, ...]


@dataclass(frozen=True)
class RenderedTheme:
    html: str
    theme_name: str
    notes: tuple[str, ...]


def selected_theme_name(resume: Resume) -> str | None:
    theme_state = _theme_state(resume)
    key = theme_state.get("key")
    if isinstance(key, str):
        try:
            return catalog_theme(key).package
        except JsonResumeThemeError:
            return None
    package = theme_state.get("package")
    return (
        package if isinstance(package, str) and is_theme_package_name(package) else None
    )


def selected_catalog_theme_key(resume: Resume) -> str | None:
    theme_state = _theme_state(resume)
    key = theme_state.get("key")
    if isinstance(key, str):
        try:
            return catalog_theme(key).key
        except JsonResumeThemeError:
            return None
    return None


def set_selected_theme(
    resume: Resume, package_name: str, *, expected_owner_id: Any = None
) -> None:
    validate_theme_name(package_name)
    _set_theme_state(
        resume, {"package": package_name}, expected_owner_id=expected_owner_id
    )


def set_selected_catalog_theme(
    resume: Resume, key: str, *, expected_owner_id: Any = None
) -> None:
    entry = catalog_theme(key)
    _set_theme_state(
        resume,
        {
            "key": entry.key,
            "package": entry.package,
            "version": entry.version,
        },
        expected_owner_id=expected_owner_id,
    )


def _set_theme_state(
    resume: Resume, theme_state: dict[str, str], *, expected_owner_id: Any
) -> None:
    if expected_owner_id is None:
        expected_owner_id = resume.owner_id
    database = router.db_for_write(Resume, instance=resume)
    resumes = Resume.objects.using(database)
    conflict = (
        "Resume integration data changed during theme selection; retry the operation"
    )
    try:
        with transaction.atomic(using=database):
            current = resumes.select_for_update().get(pk=resume.pk)
            if current.owner_id != expected_owner_id:
                raise ThemeOwnershipChanged(
                    "Resume owner changed during theme selection"
                )
            original = current.integration_data
            integration_data = deepcopy(original) if isinstance(original, dict) else {}
            json_resume_state = integration_data.get("json_resume")
            if not isinstance(json_resume_state, dict):
                json_resume_state = {}
            json_resume_state["theme"] = theme_state
            integration_data["json_resume"] = json_resume_state
            # Row locks protect supported locking backends. The comparison also
            # prevents silent lost updates on backends such as SQLite.
            changed = resumes.filter(
                pk=resume.pk, owner_id=expected_owner_id, integration_data=original
            ).update(integration_data=integration_data)
            if changed != 1:
                raise JsonResumeThemeError(conflict)
    except (DatabaseError, Resume.DoesNotExist) as exc:
        raise JsonResumeThemeError(conflict) from exc
    resume.integration_data = integration_data


def search_themes(
    query: str = "", *, size: int = THEME_SEARCH_SIZE, timeout: float = 8.0
) -> list[ThemeSearchResult]:
    query = query.strip()
    search_text = "keywords:jsonresume-theme"
    params = urlencode({"text": search_text, "size": min(max(size, 1), 250)})
    url = f"{NPM_SEARCH_URL}?{params}"
    try:
        with urlopen(url, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except OSError as exc:
        raise JsonResumeThemeError(f"Could not search npm registry: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise JsonResumeThemeError("npm registry returned invalid JSON") from exc
    results = _parse_search_results(payload)
    if query:
        results = _filter_theme_results(results, query)
    return results


def render_selected_theme(resume: Resume, *, timeout: float = 30.0) -> RenderedTheme:
    _render_limits(timeout)
    key = selected_catalog_theme_key(resume)
    if key is not None:
        return render_catalog_theme(resume, key, timeout=timeout)
    theme_name = selected_theme_name(resume)
    if theme_name is None:
        raise JsonResumeThemeError("No JSON Resume theme is selected")
    return render_theme(resume, theme_name, timeout=timeout)


def render_theme(
    resume: Resume, theme_name: str, *, timeout: float = 30.0
) -> RenderedTheme:
    return _render_theme(
        resume, theme_name, timeout=timeout, max_bytes=_render_limits(timeout)
    )


def _render_theme(
    resume: Resume,
    theme_name: str,
    *,
    timeout: float,
    max_bytes: int,
    entry: ThemeCatalogEntry | None = None,
) -> RenderedTheme:
    validate_theme_name(theme_name)
    try:
        exported = export_resume(resume)
        if not exported.report.valid:
            errors = "; ".join(exported.report.validation_errors)
            raise JsonResumeThemeError(f"JSON Resume export is invalid: {errors}")
        document = _theme_document(portable_document(exported.document))

        tmp_path = Path(tempfile.mkdtemp(prefix="django-resume-jsonresume-"))
        try:
            theme_files.chmod_owner_only(tmp_path, directory=True)
            resume_path = tmp_path / "resume.json"
            input_bytes = json.dumps(document, ensure_ascii=False).encode("utf-8")
            if resume_path.write_bytes(input_bytes) != len(input_bytes):
                raise JsonResumeThemeError(
                    "Short write while preparing JSON Resume theme render input"
                )
            theme_files.chmod_owner_only(resume_path)
            with theme_cache.theme_cache_lock() as target:
                if entry is not None and not theme_cache.generation_has_catalog_theme(
                    target, entry
                ):
                    raise CatalogThemeNotInstalled(
                        "The pinned theme and renderer must be installed in the cache by the operator"
                    )
                html = _render_theme_html(
                    theme_name,
                    resume_path,
                    target=target,
                    timeout=timeout,
                    max_bytes=max_bytes,
                )
        except BaseException:
            # A propagating render, pin or admission error keeps priority over
            # a failure to remove the private render input.
            shutil.rmtree(tmp_path, ignore_errors=True)
            raise
        shutil.rmtree(tmp_path)
    except OSError as exc:
        raise JsonResumeThemeError(
            "JSON Resume theme render input could not be prepared or cleaned up"
        ) from exc

    return RenderedTheme(
        html=html,
        theme_name=theme_name,
        notes=tuple(exported.report.notes),
    )


def _render_theme_html(
    theme_name: str, resume_path: Path, *, target: Path, timeout: float, max_bytes: int
) -> str:
    theme_files.check_cache_authority()
    resumed = theme_cache.resumed_bin(target)
    if not resumed.exists():
        raise JsonResumeThemeError(
            "The resumed renderer is not installed; install and apply a theme first"
        )
    output_path = resume_path.with_name("resume.html")
    command = [
        str(resumed),
        "render",
        str(resume_path),
        "--theme",
        theme_name,
        "--output",
        str(output_path),
    ]
    # Leave one overflow byte so a renderer that ignores a short write
    # still fails the post-run size check.
    completed = theme_process.run_process(
        command,
        cwd=target,
        timeout=timeout,
        file_size_limit=min(max_bytes + 1, sys.maxsize),
    )
    if completed.returncode != 0:
        raise JsonResumeThemeError(
            theme_process.bounded_error("Theme render failed", completed)
        )
    return _read_render_output(output_path, max_bytes)


def _read_render_output(output_path: Path, max_bytes: int) -> str:
    """Read the HTML a theme wrote, refusing links, changes and oversize output."""
    try:
        output_stat = output_path.lstat()
        if not stat.S_ISREG(output_stat.st_mode):
            raise JsonResumeThemeError("Theme render output must be a regular file")
        if output_stat.st_size > max_bytes:
            raise JsonResumeThemeError(
                f"Theme render output exceeds maximum size of {max_bytes} bytes"
            )
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        descriptor = os.open(output_path, flags)
        admitted = False
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode) or (
                opened.st_dev,
                opened.st_ino,
            ) != (output_stat.st_dev, output_stat.st_ino):
                raise JsonResumeThemeError(
                    "Theme render output changed or is not a regular file"
                )
            if opened.st_size > max_bytes:
                raise JsonResumeThemeError(
                    f"Theme render output exceeds maximum size of {max_bytes} bytes"
                )
            # Read only this admitted descriptor; bound growth after fstat too.
            content = bytearray()
            while len(content) <= max_bytes:
                chunk = os.read(descriptor, min(65536, max_bytes + 1 - len(content)))
                if not chunk:
                    break
                content.extend(chunk)
            final = os.fstat(descriptor)
            if (
                opened.st_size != final.st_size
                or opened.st_mtime_ns != final.st_mtime_ns
                or opened.st_ctime_ns != final.st_ctime_ns
                or len(content) != final.st_size
            ):
                raise JsonResumeThemeError("Theme render output changed during read")
            if len(content) > max_bytes:
                raise JsonResumeThemeError(
                    f"Theme render output exceeds maximum size of {max_bytes} bytes"
                )
            html = content.decode("utf-8")
            admitted = True
        finally:
            try:
                os.close(descriptor)
            except OSError as exc:
                # Preserve an admission error that is already propagating.
                if admitted:
                    raise JsonResumeThemeError(
                        "Theme render output descriptor could not be closed"
                    ) from exc
    except FileNotFoundError as exc:
        raise JsonResumeThemeError(
            "Theme render did not write an HTML output file"
        ) from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise JsonResumeThemeError(
            "Theme render output could not be read as UTF-8 HTML"
        ) from exc

    return html


def render_catalog_theme(
    resume: Resume, key: str, *, timeout: float = 30.0
) -> RenderedTheme:
    max_bytes = _render_limits(timeout)
    entry = catalog_theme(key)
    return _render_theme(
        resume, entry.package, timeout=timeout, max_bytes=max_bytes, entry=entry
    )


def _parse_search_results(payload: dict[str, Any]) -> list[ThemeSearchResult]:
    results = []
    for item in payload.get("objects", []):
        package = item.get("package", {}) if isinstance(item, dict) else {}
        name = package.get("name")
        if not isinstance(name, str) or not is_theme_package_name(name):
            continue
        keywords = package.get("keywords", [])
        if not isinstance(keywords, list):
            keywords = []
        if "jsonresume-theme" not in keywords and not name.startswith(
            ("jsonresume-theme-", "@jsonresume/jsonresume-theme-")
        ):
            continue
        results.append(
            ThemeSearchResult(
                name=name,
                version=str(package.get("version", "")),
                description=str(package.get("description", "")),
                keywords=tuple(str(keyword) for keyword in keywords),
            )
        )
    return results


def _theme_document(document: dict[str, Any]) -> dict[str, Any]:
    basics = document.setdefault("basics", {})
    if isinstance(basics, dict):
        location = basics.get("location")
        if not isinstance(location, dict):
            location = {}
            basics["location"] = location
        for key in ("address", "postalCode", "city", "region", "countryCode"):
            if not isinstance(location.get(key), str):
                location[key] = ""
        if "website" not in basics:
            basics["website"] = basics.get("url", "")
        if "picture" not in basics:
            basics["picture"] = basics.get("image", "")
    return document


def _filter_theme_results(
    results: list[ThemeSearchResult], query: str
) -> list[ThemeSearchResult]:
    terms = [term.casefold() for term in query.split() if term.strip()]
    if not terms:
        return results

    def searchable_text(result: ThemeSearchResult) -> str:
        return " ".join(
            (
                result.name,
                result.version,
                result.description,
                " ".join(result.keywords),
            )
        ).casefold()

    return [
        result
        for result in results
        if all(term in searchable_text(result) for term in terms)
    ]


def _theme_state(resume: Resume) -> dict:
    integration_data = resume.integration_data
    if not isinstance(integration_data, dict):
        return {}
    json_resume_state = integration_data.get("json_resume", {})
    if not isinstance(json_resume_state, dict):
        return {}
    theme_state = json_resume_state.get("theme", {})
    return theme_state if isinstance(theme_state, dict) else {}


def _render_limits(timeout: float) -> int:
    theme_process.process_limits(timeout)
    return theme_process.byte_limit(
        "DJANGO_RESUME_JSON_RESUME_RENDER_MAX_BYTES", 5_000_000
    )
