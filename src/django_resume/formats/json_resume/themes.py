import json
import math
import sys
import os
import re
import signal
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager, ExitStack
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from urllib.request import urlopen

from filelock import FileLock, Timeout

from copy import deepcopy

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError, router, transaction

from ...models import Resume
from .export import export_resume, portable_document

NPM_SEARCH_URL = "https://registry.npmjs.org/-/v1/search"
THEME_SEARCH_SIZE = 100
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


class JsonResumeThemeError(RuntimeError):
    """Raised when theme discovery, installation, or rendering fails."""


class ThemePublicationUncertain(JsonResumeThemeError):
    """The new generation is visible, but its publication could not be synced."""


class ThemeOwnershipChanged(JsonResumeThemeError):
    """Raised when the selecting owner no longer owns the current resume."""


class UnknownThemeCatalogKey(JsonResumeThemeError):
    """Raised when a requested catalog key is unknown or disabled."""


class CatalogThemeNotInstalled(JsonResumeThemeError):
    """Raised when a catalog theme is not installed and installs are disabled."""


@dataclass(frozen=True)
class ThemeSearchResult:
    name: str
    version: str
    description: str
    keywords: tuple[str, ...]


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


@dataclass(frozen=True)
class RenderedTheme:
    html: str
    theme_name: str
    notes: tuple[str, ...]


class _OutputLimitExceeded(RuntimeError):
    def __init__(self, stream_name: str):
        super().__init__(stream_name)
        self.stream_name = stream_name


class _CapturedProcess:
    def __init__(self, returncode: int, stdout: str, stderr: str):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


_READER_JOIN_TIMEOUT = 1.0
_METADATA_MAX_BYTES = 1024 * 1024
_METADATA_MAX_DEPTH = 64
_COPY_MAX_ENTRIES = 100_000
_COPY_MAX_BYTES = 1024 * 1024 * 1024
_COPY_MAX_DEPTH = 64
_COPY_TIMEOUT = 30.0
_GENERATION_SOURCES = (
    "node_modules",
    "package.json",
    "package-lock.json",
    "npm-shrinkwrap.json",
)
_cache_authority: ContextVar[tuple[tuple[Path, int], ...]] = ContextVar(
    "theme_cache_authority", default=()
)


# Ancestors only need search (execute) permission; O_SEARCH (macOS/BSD) and
# O_PATH (Linux) open them without requiring read permission.
_SEARCH_FLAG = getattr(os, "O_SEARCH", 0) or getattr(os, "O_PATH", 0) or os.O_RDONLY


def _open_directory(path: Path, *, create: bool = False) -> int:
    """Walk an absolute path without following directory links."""
    if not hasattr(os, "O_DIRECTORY") or not hasattr(os, "O_NOFOLLOW"):
        raise JsonResumeThemeError(
            "Theme cache requires no-follow directory descriptors"
        )
    parts = path.parts[1:]
    descriptor = os.open(
        path.anchor, (os.O_RDONLY if not parts else _SEARCH_FLAG) | os.O_DIRECTORY
    )
    try:
        current_path = Path(path.anchor)
        for index, part in enumerate(parts):
            access = os.O_RDONLY if index == len(parts) - 1 else _SEARCH_FLAG
            flags = access | os.O_DIRECTORY | os.O_NOFOLLOW
            try:
                child = os.open(part, flags, dir_fd=descriptor)
            except FileNotFoundError:
                # Create only missing components: mkdir on an existing
                # ancestor can fail with EPERM/EACCES under access control.
                if not create:
                    raise
                try:
                    os.mkdir(part, mode=0o700, dir_fd=descriptor)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
            current_path /= part
            for trusted_path, held in _cache_authority.get():
                if current_path == trusted_path:
                    expected, opened = os.fstat(held), os.fstat(descriptor)
                    if (expected.st_dev, expected.st_ino) != (
                        opened.st_dev,
                        opened.st_ino,
                    ):
                        raise JsonResumeThemeError(
                            "JSON Resume cache directory changed"
                        )
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _check_cache_authority() -> None:
    for path, held in _cache_authority.get():
        try:
            opened = _open_directory(path)
            try:
                expected, current = os.fstat(held), os.fstat(opened)
                if expected.st_uid != os.getuid() or expected.st_mode & 0o022:
                    raise JsonResumeThemeError(
                        "JSON Resume cache directory must be privately owned"
                    )
                if (expected.st_dev, expected.st_ino) != (
                    current.st_dev,
                    current.st_ino,
                ):
                    raise JsonResumeThemeError("JSON Resume cache directory changed")
            finally:
                os.close(opened)
        except OSError as exc:
            raise JsonResumeThemeError("JSON Resume cache directory changed") from exc


def _read_regular(path: Path, limit: int) -> bytes:
    _check_cache_authority()
    parent = _open_directory(path.parent)
    try:
        descriptor = os.open(
            path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent
        )
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                raise JsonResumeThemeError(
                    "Invalid or oversized JSON Resume cache file"
                )
            data = bytearray()
            while len(data) <= limit:
                chunk = os.read(descriptor, min(65536, limit + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
            if len(data) > limit:
                raise JsonResumeThemeError("Oversized JSON Resume cache file")
            return bytes(data)
        finally:
            os.close(descriptor)
    finally:
        os.close(parent)


def _read_manifest(path: Path) -> dict | None:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate member")
            result[key] = value
        return result

    try:
        raw = _read_regular(path, _METADATA_MAX_BYTES)
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
        if not isinstance(data, dict):
            raise ValueError("manifest must be an object")
        pending: list[tuple[dict | list, int]] = [(data, 1)]
        while pending:
            value, depth = pending.pop()
            if depth > _METADATA_MAX_DEPTH:
                raise ValueError("manifest too deep")
            children = value.values() if isinstance(value, dict) else value
            if isinstance(value, (dict, list)):
                pending.extend(
                    (child, depth + 1)
                    for child in children
                    if isinstance(child, (dict, list))
                )
        return data
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        raise JsonResumeThemeError("Invalid JSON Resume cache manifest") from exc


def is_theme_package_name(value: str) -> bool:
    return bool(THEME_PACKAGE_RE.fullmatch(value))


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


def catalog_theme_installed(entry: ThemeCatalogEntry) -> bool:
    """Return whether the pinned catalog version and ``resumed`` are in the cache."""
    with _theme_cache_lock() as target:
        return _catalog_theme_installed(target, entry)


def _catalog_theme_installed(target: Path, entry: ThemeCatalogEntry) -> bool:
    if not _resumed_bin(target).exists():
        return False
    return (
        _installed_package_version(target, entry.package) == entry.version
        and _installed_package_version(target, "resumed") == resumed_version()
    )


def _installed_package_version(target: Path, package_name: str) -> str | None:
    manifest = target / "node_modules" / Path(*package_name.split("/")) / "package.json"
    data = _read_manifest(manifest)
    version = data.get("version") if data is not None else None
    return version if isinstance(version, str) else None


def theme_catalog() -> tuple[ThemeCatalogEntry, ...]:
    configured = getattr(settings, "DJANGO_RESUME_JSON_RESUME_THEME_CATALOG", None)
    raw_catalog = DEFAULT_THEME_CATALOG if configured is None else configured
    return tuple(_catalog_entries(raw_catalog))


def catalog_theme(key: str, *, enabled_only: bool = True) -> ThemeCatalogEntry:
    for entry in theme_catalog():
        if entry.key == key and (entry.enabled or not enabled_only):
            return entry
    raise UnknownThemeCatalogKey(f"Unknown JSON Resume theme catalog key {key!r}")


def _cache_path() -> Path:
    configured = getattr(settings, "DJANGO_RESUME_JSON_RESUME_THEME_DIR", None)
    if configured:
        return Path(configured)
    base_dir = Path(getattr(settings, "BASE_DIR", Path.cwd()))
    return base_dir / ".django-resume-jsonresume-themes"


def cache_dir() -> Path:
    path = _cache_path().absolute()
    descriptor = _open_directory(path, create=True)
    try:
        os.fchmod(descriptor, 0o700)
    finally:
        os.close(descriptor)
    return path


@contextmanager
def _theme_cache_lock():
    configured = getattr(settings, "DJANGO_RESUME_JSON_RESUME_CACHE_LOCK_TIMEOUT", 10.0)
    try:
        timeout = float(configured)
        if isinstance(configured, bool) or not 0 < timeout < float("inf"):
            raise ValueError("invalid timeout")
    except (ValueError, TypeError) as exc:
        raise JsonResumeThemeError(
            "JSON Resume theme cache lock timeout must be positive and finite"
        ) from exc
    try:
        target = cache_dir()
        with ExitStack() as stack:
            held = _open_directory(target)
            stack.callback(os.close, held)
            token = _cache_authority.set(((target, held),))
            stack.callback(_cache_authority.reset, token)
            with FileLock(target / ".cache.lock", timeout=timeout, mode=0o600):
                _check_cache_authority()
                active = _active_generation(target)
                if active != target:
                    generation = _open_directory(active)
                    stack.callback(os.close, generation)
                    _cache_authority.set(((target, held), (active, generation)))
                _check_cache_authority()
                yield active
    except Timeout as exc:
        raise JsonResumeThemeError(
            "JSON Resume theme cache is busy; retry the operation"
        ) from exc
    except OSError as exc:
        raise JsonResumeThemeError(
            "JSON Resume theme cache could not be accessed"
        ) from exc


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
    _validate_theme_name(package_name)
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


def install_theme(package_name: str, *, timeout: float = 90.0) -> None:
    _validate_theme_name(package_name)
    _install_theme_packages([package_name], timeout=timeout)


def install_catalog_theme(key: str, *, timeout: float = 90.0) -> ThemeCatalogEntry:
    entry = catalog_theme(key)
    _install_theme_packages([f"{entry.package}@{entry.version}"], timeout=timeout)
    return entry


def install_catalog_themes(
    keys: list[str] | None = None, *, timeout: float = 300.0
) -> tuple[ThemeCatalogEntry, ...]:
    """Install several pinned catalog themes (all enabled ones by default)."""
    if keys:
        entries = tuple(catalog_theme(key) for key in keys)
    else:
        entries = tuple(entry for entry in theme_catalog() if entry.enabled)
    if not entries:
        raise JsonResumeThemeError(
            "The JSON Resume theme catalog has no enabled themes"
        )
    _install_theme_packages(
        [f"{entry.package}@{entry.version}" for entry in entries], timeout=timeout
    )
    return entries


def _active_generation(root: Path) -> Path:
    try:
        name = _read_regular(root / ".current", 128).decode("ascii")
    except FileNotFoundError:
        return root  # Existing caches remain usable until their first install.
    except (OSError, UnicodeError) as exc:
        raise JsonResumeThemeError(
            "Invalid JSON Resume cache generation marker"
        ) from exc
    if not re.fullmatch(r"generation-[a-z0-9_]+", name):
        raise JsonResumeThemeError("Invalid JSON Resume cache generation")
    target = root / name
    try:
        descriptor = _open_directory(target)
        os.close(descriptor)
    except OSError as exc:
        raise JsonResumeThemeError(
            "JSON Resume cache generation is missing or redirected"
        ) from exc
    return target


def _generation_requirements(target: Path) -> dict[str, str | None]:
    manifest = target / "package.json"
    data = _read_manifest(manifest)
    if data is None:
        return {}
    try:
        dependencies = data.get("dependencies", {})
        if not isinstance(dependencies, dict):
            raise ValueError("invalid dependencies")
        if any(
            not isinstance(name, str)
            or not re.fullmatch(r"(?:@[a-z0-9._-]+/)?[a-z0-9][a-z0-9._-]*", name)
            for name in dependencies
        ):
            raise ValueError("invalid package name")
        return {name: _installed_package_version(target, name) for name in dependencies}
    except (ValueError, AttributeError) as exc:
        raise JsonResumeThemeError("Invalid JSON Resume cache manifest") from exc


def _verify_generation(target: Path, required: dict[str, str | None]) -> None:
    if not _resumed_bin(target).is_file():
        raise JsonResumeThemeError("Installed generation has no resumed renderer")
    for name, expected in required.items():
        actual = _installed_package_version(target, name)
        if actual is None or (expected is not None and actual != expected):
            raise JsonResumeThemeError(
                "Installed generation has missing or mismatched package manifests"
            )


def _copy_generation(current: Path, staged: Path) -> None:
    deadline = time.monotonic() + _COPY_TIMEOUT

    def check() -> None:
        if time.monotonic() >= deadline:
            raise JsonResumeThemeError("Theme generation copy budget exceeded")

    # Preflight the entire tree before copying, then account again while copying
    # actual bytes. Neither walk follows npm's executable symlinks.
    for copying in (False, True):
        entries = total = 0

        def visit(source: Path, destination: Path, depth: int) -> None:
            nonlocal entries, total
            check()
            entries += 1
            if entries > _COPY_MAX_ENTRIES or depth > _COPY_MAX_DEPTH:
                raise JsonResumeThemeError("Theme generation copy budget exceeded")
            info = source.lstat()
            if stat.S_ISLNK(info.st_mode):
                link = os.readlink(source)
                total += len(os.fsencode(link))
                if copying:
                    destination.symlink_to(link)
            elif stat.S_ISDIR(info.st_mode):
                if copying:
                    destination.mkdir(mode=0o700)
                with os.scandir(source) as children:
                    for child in children:
                        visit(source / child.name, destination / child.name, depth + 1)
            elif stat.S_ISREG(info.st_mode):
                if not copying:
                    total += info.st_size
                else:
                    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    try:
                        opened = os.fstat(fd)
                        if not stat.S_ISREG(opened.st_mode) or (
                            info.st_dev,
                            info.st_ino,
                        ) != (opened.st_dev, opened.st_ino):
                            raise JsonResumeThemeError(
                                "Theme generation copy source changed"
                            )
                        start_total = total
                        with destination.open("xb") as output:
                            while True:
                                check()
                                chunk = os.read(
                                    fd, min(65536, _COPY_MAX_BYTES + 1 - total)
                                )
                                check()
                                total += len(chunk)
                                if total > _COPY_MAX_BYTES:
                                    raise JsonResumeThemeError(
                                        "Theme generation copy budget exceeded"
                                    )
                                if not chunk:
                                    break
                                if output.write(chunk) != len(chunk):
                                    raise JsonResumeThemeError(
                                        "Theme generation copy destination accepted a short write"
                                    )
                        final = os.fstat(fd)
                        if (
                            opened.st_size != final.st_size
                            or opened.st_mtime_ns != final.st_mtime_ns
                            or opened.st_ctime_ns != final.st_ctime_ns
                            or total - start_total != final.st_size
                        ):
                            raise JsonResumeThemeError(
                                "Theme generation copy source changed"
                            )
                        destination.chmod(stat.S_IMODE(opened.st_mode))
                    finally:
                        os.close(fd)
            else:
                raise JsonResumeThemeError("Invalid theme generation copy source")
            check()
            if total > _COPY_MAX_BYTES:
                raise JsonResumeThemeError("Theme generation copy budget exceeded")

        for name in _GENERATION_SOURCES:
            source = current / name
            if source.is_symlink():
                raise JsonResumeThemeError("Redirected JSON Resume cache source")
            if source.exists():
                visit(source, staged / name, 0)
        check()


def _sync_directory(path: Path) -> None:
    descriptor = _open_directory(path)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _sync_generation(target: Path) -> None:
    # Sync file content before directory entries, bottom up. npm symlinks do
    # not own their targets; their directory entries are synced with the parent.
    def fail(error: OSError) -> None:
        # os.walk skips unreadable directories by default; never publish them unsynced.
        raise error

    for directory, _, files in os.walk(
        target, topdown=False, onerror=fail, followlinks=False
    ):
        for name in files:
            path = Path(directory) / name
            if path.is_symlink():
                continue
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise JsonResumeThemeError("Invalid staged theme generation file")
                os.fsync(fd)
            finally:
                os.close(fd)
        _sync_directory(Path(directory))


def _install_theme_packages(packages: list[str], *, timeout: float) -> None:
    _process_limits(timeout)
    npm = shutil.which("npm")
    if npm is None:
        raise JsonResumeThemeError("npm is required to install JSON Resume themes")
    with _theme_cache_lock() as current:
        root = cache_dir()
        required = _generation_requirements(current)
        _check_cache_authority()
        for spec in [f"resumed@{resumed_version()}", *packages]:
            name, separator, version = spec.rpartition("@")
            if not separator or not name:
                name, version = spec, ""
            required[name] = version or None
        staged = Path(tempfile.mkdtemp(prefix="generation-", dir=root))
        staged_fd = _open_directory(staged)
        authority_token = _cache_authority.set(
            (*_cache_authority.get(), (staged, staged_fd))
        )
        pointer = root / ".current-next"
        published = False
        try:
            # Copy, never hard-link: npm may mutate any file in its prefix.
            _copy_generation(current, staged)
            # Never run npm lifecycle scripts as the web server user.
            command = [
                npm,
                "install",
                "--prefix",
                str(staged),
                "--no-audit",
                "--no-fund",
                "--ignore-scripts",
                "--save",
                "--save-exact",
                f"resumed@{resumed_version()}",
                *packages,
            ]
            _check_cache_authority()
            completed = _run_process(command, cwd=staged, timeout=timeout)
            if completed.returncode != 0:
                raise JsonResumeThemeError(
                    _bounded_error("npm install failed", completed)
                )
            _verify_generation(staged, required)
            _sync_generation(staged)
            _sync_directory(root)
            with pointer.open("w", encoding="ascii") as marker:
                _chmod_owner_only(pointer)
                marker.write(staged.name)
                marker.flush()
                os.fsync(marker.fileno())
            os.replace(pointer, root / ".current")
            published = True
            _sync_directory(root)
            # All renders hold the same lock through output reading; no retired
            # generation can still be in use here. Also collect crash leftovers.
            for retired in root.glob("generation-*"):
                if retired != staged and retired.is_dir():
                    shutil.rmtree(retired, ignore_errors=True)
        except OSError as exc:
            if published or _active_generation(root) == staged:
                raise ThemePublicationUncertain(
                    "Theme generation is visible but publication durability is uncertain; "
                    "previous generations retained for recovery"
                ) from exc
            raise JsonResumeThemeError(
                "Theme generation staging/publication failed"
            ) from exc
        finally:
            _cache_authority.reset(authority_token)
            os.close(staged_fd)
            if not published:
                # Even an interrupt between replace and the flag must retain the
                # now-authoritative generation.
                if _active_generation(root) != staged:
                    shutil.rmtree(staged, ignore_errors=True)
            pointer.unlink(missing_ok=True)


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
    _validate_theme_name(theme_name)
    try:
        exported = export_resume(resume)
        if not exported.report.valid:
            errors = "; ".join(exported.report.validation_errors)
            raise JsonResumeThemeError(f"JSON Resume export is invalid: {errors}")
        document = _theme_document(portable_document(exported.document))

        tmp_path = Path(tempfile.mkdtemp(prefix="django-resume-jsonresume-"))
        try:
            _chmod_owner_only(tmp_path, directory=True)
            resume_path = tmp_path / "resume.json"
            input_bytes = json.dumps(document, ensure_ascii=False).encode("utf-8")
            if resume_path.write_bytes(input_bytes) != len(input_bytes):
                raise JsonResumeThemeError(
                    "Short write while preparing JSON Resume theme render input"
                )
            _chmod_owner_only(resume_path)
            with _theme_cache_lock() as target:
                if entry is not None and not _catalog_theme_installed(target, entry):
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
    _check_cache_authority()
    resumed = _resumed_bin(target)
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
    completed = _run_process(
        command,
        cwd=target,
        timeout=timeout,
        file_size_limit=min(max_bytes + 1, sys.maxsize),
    )
    if completed.returncode != 0:
        raise JsonResumeThemeError(_bounded_error("Theme render failed", completed))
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


def _validate_theme_name(package_name: str) -> None:
    if not is_theme_package_name(package_name):
        raise JsonResumeThemeError(f"Unsupported JSON Resume theme {package_name!r}")


def _resumed_bin(target: Path) -> Path:
    suffix = ".cmd" if os.name == "nt" else ""
    return target / "node_modules" / ".bin" / f"resumed{suffix}"


def _byte_limit(name: str, default: int) -> int:
    value = getattr(settings, name, default)
    if type(value) is not int or not 1 <= value <= sys.maxsize:
        raise JsonResumeThemeError(f"{name} must be a positive bounded integer")
    return value


def _trampoline_python() -> str:
    """Interpreter that starts theme processes in the pinned working directory.

    Embedded WSGI hosts (uWSGI, mod_wsgi) may report their own binary or an
    empty string as ``sys.executable``; such deployments set
    ``DJANGO_RESUME_JSON_RESUME_PYTHON`` to a real Python interpreter.
    """
    configured = getattr(settings, "DJANGO_RESUME_JSON_RESUME_PYTHON", None)
    candidate = sys.executable if configured is None else configured
    path = os.fspath(candidate) if isinstance(candidate, (str, os.PathLike)) else None
    if (
        not isinstance(path, str)
        or not path
        or not os.path.isabs(path)
        or not os.path.isfile(path)
        or not os.access(path, os.X_OK)
    ):
        raise JsonResumeThemeError(
            "DJANGO_RESUME_JSON_RESUME_PYTHON must name an absolute, executable "
            "Python interpreter (sys.executable is not usable here)"
        )
    # An explicit setting is trusted (e.g. /usr/libexec/platform-python); only
    # the implicit sys.executable fallback is checked for a Python-like name.
    name = os.path.basename(path).lower()
    if configured is None and not name.startswith(("python", "pypy")):
        raise JsonResumeThemeError(
            "sys.executable is not a Python interpreter "
            f"({name!r}); set DJANGO_RESUME_JSON_RESUME_PYTHON"
        )
    return path


def _process_limits(timeout: float) -> tuple[float, int]:
    try:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ValueError("invalid timeout")
        admitted = float(timeout)
        if not math.isfinite(admitted) or not 0 < admitted <= threading.TIMEOUT_MAX:
            raise ValueError("invalid timeout")
    except (ValueError, TypeError, OverflowError) as exc:
        raise JsonResumeThemeError(
            "Command timeout must be positive, finite and bounded"
        ) from exc
    # Fail before cache locks, staging copies or any child process.
    _trampoline_python()
    return admitted, _byte_limit(
        "DJANGO_RESUME_JSON_RESUME_PROCESS_OUTPUT_MAX_BYTES", 200_000
    )


def _render_limits(timeout: float) -> int:
    _process_limits(timeout)
    return _byte_limit("DJANGO_RESUME_JSON_RESUME_RENDER_MAX_BYTES", 5_000_000)


def _run_process(
    command: list[str],
    *,
    cwd: Path,
    timeout: float,
    file_size_limit: int | None = None,
):
    _check_cache_authority()
    env = _minimal_env()
    timeout, max_output_bytes = _process_limits(timeout)
    try:
        directory = _open_directory(cwd.absolute())
        try:
            _check_cache_authority()
            pinned_command = [
                "." + arg[len(str(cwd)) :]
                if arg == str(cwd) or arg.startswith(str(cwd) + os.sep)
                else arg
                for arg in command
            ]
            # A tiny exec trampoline uses public fchdir/pass_fds APIs. macOS
            # cannot chdir through /dev/fd; preexec_fn is unsafe with threads.
            launch = [
                _trampoline_python(),
                "-c",
                "import os, sys\n"
                "fd = int(sys.argv[1])\n"
                "if sys.argv[2]:\n"
                "    import resource\n"
                "    limit = int(sys.argv[2])\n"
                "    inherited, _ = resource.getrlimit(resource.RLIMIT_FSIZE)\n"
                "    if inherited != resource.RLIM_INFINITY:\n"
                "        limit = min(limit, inherited)\n"
                "    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))\n"
                "os.fchdir(fd)\n"
                "os.close(fd)\n"
                "os.execvpe(sys.argv[3], sys.argv[3:], os.environ)",
                str(directory),
                "" if file_size_limit is None else str(file_size_limit),
                *pinned_command,
            ]
            process = subprocess.Popen(
                launch,
                pass_fds=(directory,),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **_process_group_kwargs(),
            )
        finally:
            os.close(directory)
        started_threads: list[threading.Thread] = []
        reaped = False
        stop = threading.Event()
        try:
            assert process.stdout is not None
            assert process.stderr is not None
            stdout = bytearray()
            stderr = bytearray()
            output_error: list[_OutputLimitExceeded] = []
            reader_errors: list[str] = []

            def read_stream(stream, buffer: bytearray, stream_name: str) -> None:
                try:
                    while True:
                        chunk = stream.read(8192)
                        if not chunk:
                            return
                        buffer.extend(chunk)
                        if len(buffer) > max_output_bytes:
                            output_error.append(_OutputLimitExceeded(stream_name))
                            stop.set()
                            return
                except Exception:
                    # Never expose stream content or accept truncated evidence.
                    reader_errors.append(stream_name)
                    stop.set()

            threads = [
                threading.Thread(
                    target=read_stream,
                    args=(process.stdout, stdout, "stdout"),
                    daemon=True,
                ),
                threading.Thread(
                    target=read_stream,
                    args=(process.stderr, stderr, "stderr"),
                    daemon=True,
                ),
            ]
            for thread in threads:
                thread.start()
                started_threads.append(thread)
            _wait_process_exit(process, timeout, stop)
            # Reserve the leader PID/group identity until all owned work is killed.
            _terminate_process_tree(process)
            returncode = process.wait(timeout=_READER_JOIN_TIMEOUT)
            reaped = True
            if not _join_reader_threads(threads):
                raise JsonResumeThemeError(
                    "Command output streams did not close after child process exited"
                )
            if reader_errors:
                raise JsonResumeThemeError("Command output could not be read")
            if output_error:
                stream_name = output_error[0].stream_name
                raise JsonResumeThemeError(
                    f"Command {stream_name} exceeded maximum size of "
                    f"{max_output_bytes} bytes"
                )
            _close_process_streams(process)
            return _CapturedProcess(
                returncode=returncode,
                stdout=stdout.decode("utf-8", errors="replace"),
                stderr=stderr.decode("utf-8", errors="replace"),
            )
        except BaseException:
            # Ownership starts at Popen, including partial reader startup and
            # interruptions. Attempt every cleanup step, preserving the cause.
            for cleanup in (
                lambda: None if reaped else _terminate_process_tree(process),
                lambda: None if reaped else _wait_after_terminate(process),
                lambda: _close_process_streams(process),
                lambda: _join_reader_threads(started_threads),
            ):
                try:
                    cleanup()
                except BaseException:
                    pass
            raise
    except subprocess.TimeoutExpired as exc:
        raise JsonResumeThemeError(
            f"Command timed out after {timeout:g} seconds"
        ) from exc
    except OSError as exc:
        raise JsonResumeThemeError(f"Could not run command: {exc}") from exc


def _wait_process_exit(process, timeout: float, stop: threading.Event) -> None:
    if os.name == "nt":
        process.wait(timeout=timeout)
        return
    deadline = time.monotonic() + timeout
    while not stop.is_set():
        if _leader_exited(process):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(process.args, timeout)
        time.sleep(min(0.01, remaining))


def _process_group_kwargs() -> dict:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def _terminate_process_tree(process) -> None:
    if os.name == "nt":
        if process.poll() is None:
            process.kill()
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except PermissionError:
        # Darwin killpg1 excludes zombies, returning EPERM when no signalable
        # live member remains. Only accept it after observing our leader's exit
        # (unreaped via waitid; poll() reaps it on macOS without os.waitid), and
        # never hide a live leader's failure.
        # https://github.com/apple-oss-distributions/xnu/blob/main/bsd/kern/kern_sig.c
        if sys.platform == "darwin" and _leader_exited(process):
            return
        raise


def _leader_exited(process) -> bool:
    waitid = getattr(os, "waitid", None)
    if waitid is None:
        # CPython before 3.13 on macOS lacks os.waitid. Fall back to poll(),
        # which reaps the leader; the group ID stays reserved while any member
        # remains, so the following group SIGKILL still targets owned work.
        return process.poll() is not None
    # WNOWAIT observes exit without releasing the process-group identity.
    return (
        waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None
    )


def _wait_after_terminate(process) -> None:
    try:
        process.wait(timeout=_READER_JOIN_TIMEOUT)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=_READER_JOIN_TIMEOUT)


def _close_process_streams(process) -> None:
    for stream in (process.stdout, process.stderr):
        if stream is None:
            continue
        try:
            stream.close()
        except OSError:
            pass


def _join_reader_threads(threads: list[threading.Thread]) -> bool:
    for thread in threads:
        thread.join(timeout=_READER_JOIN_TIMEOUT)
    return not any(thread.is_alive() for thread in threads)


def _minimal_env() -> dict[str, str]:
    env = {"PATH": os.environ.get("PATH", "")}
    for key in ("SYSTEMROOT", "SystemRoot", "WINDIR"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def _bounded_error(prefix: str, completed) -> str:
    stderr = (completed.stderr or "").strip()
    stdout = (completed.stdout or "").strip()
    detail = stderr or stdout or f"exit status {completed.returncode}"
    if len(detail) > 2000:
        detail = f"{detail[:2000]}..."
    return f"{prefix}: {detail}"


def _chmod_owner_only(path: Path, *, directory: bool = False) -> None:
    if os.name == "nt":
        return
    mode = stat.S_IRUSR | stat.S_IWUSR
    if directory:
        mode |= stat.S_IXUSR
    path.chmod(mode)
