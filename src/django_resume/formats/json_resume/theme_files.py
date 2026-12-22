"""Open files and directories of the theme cache without following links.

While the cache is locked, ``cache_authority`` holds open descriptors of its
directories. Every access compares the path with them, so a directory that was
exchanged in the meantime is refused.
"""

import os
import stat
from contextvars import ContextVar
from pathlib import Path

from .theme_errors import JsonResumeThemeError

cache_authority: ContextVar[tuple[tuple[Path, int], ...]] = ContextVar(
    "theme_cache_authority", default=()
)

# Ancestors only need search (execute) permission; O_SEARCH (macOS/BSD) and
# O_PATH (Linux) open them without requiring read permission.
_SEARCH_FLAG = getattr(os, "O_SEARCH", 0) or getattr(os, "O_PATH", 0) or os.O_RDONLY


def open_directory(path: Path, *, create: bool = False) -> int:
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
            for trusted_path, held in cache_authority.get():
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


def check_cache_authority() -> None:
    for path, held in cache_authority.get():
        try:
            opened = open_directory(path)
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


def read_regular(path: Path, limit: int) -> bytes:
    check_cache_authority()
    parent = open_directory(path.parent)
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


def chmod_owner_only(path: Path, *, directory: bool = False) -> None:
    if os.name == "nt":
        return
    mode = stat.S_IRUSR | stat.S_IWUSR
    if directory:
        mode |= stat.S_IXUSR
    path.chmod(mode)
