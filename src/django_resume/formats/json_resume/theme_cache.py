"""The private directory with the installed themes and their renderer.

An install builds a complete new generation next to the active one and then
switches a pointer file. One lock covers installs and renders, so a render
never sees a half-installed or removed generation.
"""

import json
import os
import re
import shutil
import stat
import tempfile
import time
from collections.abc import Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path

from django.conf import settings
from filelock import FileLock, Timeout

from . import theme_files, theme_process
from .parsing import check_nesting_depth, reject_duplicate_keys
from .theme_catalog import (
    ThemeCatalogEntry,
    catalog_theme,
    resumed_version,
    theme_catalog,
    validate_theme_name,
)
from .theme_errors import JsonResumeThemeError, ThemePublicationUncertain

_METADATA_MAX_BYTES = 1024 * 1024


_COPY_MAX_ENTRIES = 100_000

_COPY_MAX_BYTES = 1024 * 1024 * 1024

_COPY_MAX_DEPTH = 64

_COPY_TIMEOUT = 30.0

_GENERATION_MANIFESTS = ("package.json", "package-lock.json", "npm-shrinkwrap.json")

_GENERATION_SOURCES = ("node_modules", *_GENERATION_MANIFESTS)


def _cache_path() -> Path:
    configured = getattr(settings, "DJANGO_RESUME_JSON_RESUME_THEME_DIR", None)
    if configured:
        return Path(configured)
    base_dir = Path(getattr(settings, "BASE_DIR", Path.cwd()))
    return base_dir / ".django-resume-jsonresume-themes"


def cache_dir() -> Path:
    path = _cache_path().absolute()
    descriptor = theme_files.open_directory(path, create=True)
    try:
        os.fchmod(descriptor, 0o700)
    finally:
        os.close(descriptor)
    return path


@contextmanager
def theme_cache_lock():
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
            held = theme_files.open_directory(target)
            stack.callback(os.close, held)
            token = theme_files.cache_authority.set(((target, held),))
            stack.callback(theme_files.cache_authority.reset, token)
            with FileLock(target / ".cache.lock", timeout=timeout, mode=0o600):
                theme_files.check_cache_authority()
                active = _active_generation(target)
                if active != target:
                    generation = theme_files.open_directory(active)
                    stack.callback(os.close, generation)
                    theme_files.cache_authority.set(
                        ((target, held), (active, generation))
                    )
                theme_files.check_cache_authority()
                yield active
    except Timeout as exc:
        raise JsonResumeThemeError(
            "JSON Resume theme cache is busy; retry the operation"
        ) from exc
    except OSError as exc:
        raise JsonResumeThemeError(
            "JSON Resume theme cache could not be accessed"
        ) from exc


def catalog_theme_installed(entry: ThemeCatalogEntry) -> bool:
    """Return whether the pinned catalog version and ``resumed`` are in the cache."""
    return catalog_themes_installed([entry])


def catalog_themes_installed(entries: Sequence[ThemeCatalogEntry]) -> bool:
    """Return whether one generation has all pinned versions and ``resumed``."""
    with theme_cache_lock() as target:
        return all(generation_has_catalog_theme(target, entry) for entry in entries)


def generation_has_catalog_theme(target: Path, entry: ThemeCatalogEntry) -> bool:
    if not resumed_bin(target).exists():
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


def resumed_bin(target: Path) -> Path:
    suffix = ".cmd" if os.name == "nt" else ""
    return target / "node_modules" / ".bin" / f"resumed{suffix}"


def _read_manifest(path: Path) -> dict | None:
    try:
        raw = theme_files.read_regular(path, _METADATA_MAX_BYTES)
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=reject_duplicate_keys)
        if not isinstance(data, dict):
            raise ValueError("manifest must be an object")
        check_nesting_depth(data)
        return data
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        raise JsonResumeThemeError("Invalid JSON Resume cache manifest") from exc


def install_theme(package_name: str, *, timeout: float = 90.0) -> None:
    validate_theme_name(package_name)
    _install_theme_packages([package_name], timeout=timeout)


def install_catalog_theme(key: str, *, timeout: float = 90.0) -> ThemeCatalogEntry:
    entry = catalog_theme(key)
    _install_theme_packages([f"{entry.package}@{entry.version}"], timeout=timeout)
    return entry


def requested_catalog_themes(
    keys: list[str] | None = None,
) -> tuple[ThemeCatalogEntry, ...]:
    """Return the catalog themes for the keys (all enabled ones by default)."""
    if keys:
        entries = tuple(catalog_theme(key) for key in keys)
    else:
        entries = tuple(entry for entry in theme_catalog() if entry.enabled)
    if not entries:
        raise JsonResumeThemeError(
            "The JSON Resume theme catalog has no enabled themes"
        )
    return entries


def install_catalog_themes(
    keys: list[str] | None = None, *, timeout: float = 300.0, rebuild: bool = False
) -> tuple[ThemeCatalogEntry, ...]:
    """Install several pinned catalog themes (all enabled ones by default).

    ``rebuild`` fetches every installed package again instead of copying it.
    """
    entries = requested_catalog_themes(keys)
    _install_theme_packages(
        [f"{entry.package}@{entry.version}" for entry in entries],
        timeout=timeout,
        rebuild=rebuild,
    )
    return entries


def _install_theme_packages(
    packages: list[str], *, timeout: float, rebuild: bool = False
) -> None:
    theme_process.process_limits(timeout)
    npm = shutil.which("npm")
    if npm is None:
        raise JsonResumeThemeError("npm is required to install JSON Resume themes")
    with theme_cache_lock() as current:
        root = cache_dir()
        required = _generation_requirements(current, any_version=rebuild)
        theme_files.check_cache_authority()
        for spec in [f"resumed@{resumed_version()}", *packages]:
            name, separator, version = spec.rpartition("@")
            if not separator or not name:
                name, version = spec, ""
            required[name] = version or None
        staged = Path(tempfile.mkdtemp(prefix="generation-", dir=root))
        staged_fd = theme_files.open_directory(staged)
        authority_token = theme_files.cache_authority.set(
            (*theme_files.cache_authority.get(), (staged, staged_fd))
        )
        pointer = root / ".current-next"
        published = False
        try:
            # Copy, never hard-link: npm may mutate any file in its prefix.
            # A rebuild keeps only the manifest and the lock file: npm does not
            # repair damaged files of a package that is already there.
            sources = _GENERATION_MANIFESTS if rebuild else _GENERATION_SOURCES
            _copy_generation(current, staged, sources)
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
            theme_files.check_cache_authority()
            completed = theme_process.run_process(command, cwd=staged, timeout=timeout)
            if completed.returncode != 0:
                raise JsonResumeThemeError(
                    theme_process.bounded_error("npm install failed", completed)
                )
            _verify_generation(staged, required)
            _sync_generation(staged)
            _sync_directory(root)
            with pointer.open("w", encoding="ascii") as marker:
                theme_files.chmod_owner_only(pointer)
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
            theme_files.cache_authority.reset(authority_token)
            os.close(staged_fd)
            if not published:
                # Even an interrupt between replace and the flag must retain the
                # now-authoritative generation.
                if _active_generation(root) != staged:
                    shutil.rmtree(staged, ignore_errors=True)
            pointer.unlink(missing_ok=True)


def _active_generation(root: Path) -> Path:
    try:
        name = theme_files.read_regular(root / ".current", 128).decode("ascii")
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
        descriptor = theme_files.open_directory(target)
        os.close(descriptor)
    except OSError as exc:
        raise JsonResumeThemeError(
            "JSON Resume cache generation is missing or redirected"
        ) from exc
    return target


def _generation_requirements(
    target: Path, *, any_version: bool = False
) -> dict[str, str | None]:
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
        return {
            name: None if any_version else _installed_package_version(target, name)
            for name in dependencies
        }
    except (ValueError, AttributeError) as exc:
        raise JsonResumeThemeError("Invalid JSON Resume cache manifest") from exc


def _verify_generation(target: Path, required: dict[str, str | None]) -> None:
    if not resumed_bin(target).is_file():
        raise JsonResumeThemeError("Installed generation has no resumed renderer")
    for name, expected in required.items():
        actual = _installed_package_version(target, name)
        if actual is None or (expected is not None and actual != expected):
            raise JsonResumeThemeError(
                "Installed generation has missing or mismatched package manifests"
            )


def _copy_generation(current: Path, staged: Path, names: Sequence[str]) -> None:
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

        for name in names:
            source = current / name
            if source.is_symlink():
                raise JsonResumeThemeError("Redirected JSON Resume cache source")
            if source.exists():
                visit(source, staged / name, 0)
        check()


def _sync_directory(path: Path) -> None:
    descriptor = theme_files.open_directory(path)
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
