"""Read one untrusted JSON document within fixed limits.

Size, nesting depth and number limits apply before anything else looks at the
data. This module knows neither plugins nor resumes, so plugin forms can use it.
"""

import json
import math
import os
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .validation import MAX_NESTING_DEPTH

MAX_INPUT_BYTES = 2 * 1024 * 1024
MAX_INTEGER_DIGITS = 4300


class JsonResumeImportError(ValueError):
    """Raised when a JSON Resume document cannot be imported."""

    def __init__(self, message: str, *, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise JsonResumeImportError(f"Duplicate JSON object key {key!r}")
        result[key] = value
    return result


def coerce_document(document: object) -> dict:
    if not isinstance(document, dict):
        raise JsonResumeImportError("JSON Resume document must be an object")
    return document


def _finite_json_number(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise JsonResumeImportError("Non-finite JSON number is not supported")
    return value


def _json_integer(token: str) -> int:
    # A fixed ceiling also applies when the interpreter's digit limit is disabled.
    if len(token.lstrip("-")) > MAX_INTEGER_DIGITS:
        raise JsonResumeImportError("JSON integer exceeds supported limits")
    try:
        return int(token)
    except ValueError as exc:
        raise JsonResumeImportError("JSON integer exceeds supported limits") from exc


def check_nesting_depth(document: dict) -> None:
    """Count container levels iteratively, with the root object at depth one."""
    stack: list[Iterator[Any]] = [iter(document.values())]
    while stack:
        for child in stack[-1]:
            if not isinstance(child, (dict, list)):
                continue
            if len(stack) >= MAX_NESTING_DEPTH:
                raise JsonResumeImportError(
                    f"Input exceeds maximum nesting depth of {MAX_NESTING_DEPTH}"
                )
            stack.append(iter(child.values() if isinstance(child, dict) else child))
            break
        else:
            stack.pop()


def _loads_document(text: str) -> dict:
    try:
        document = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_finite_json_number,
            parse_float=_finite_json_number,
            parse_int=_json_integer,
        )
    except RecursionError as exc:
        raise JsonResumeImportError("Input nesting exceeds supported limits") from exc
    except json.JSONDecodeError as exc:
        raise JsonResumeImportError(f"Invalid JSON: {exc}") from exc
    document = coerce_document(document)
    check_nesting_depth(document)
    return document


def load_document(path: str | Path) -> dict:
    input_path = Path(path)
    try:
        # Nonblocking open avoids waiting for a FIFO writer before fstat.
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(input_path, flags)
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode):
                raise JsonResumeImportError(
                    f"Could not read {input_path}: input must be a regular file"
                )
            stream = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
        with stream:
            data = stream.read(MAX_INPUT_BYTES + 1)
            if len(data) <= MAX_INPUT_BYTES:
                final = os.fstat(fd)
                if (
                    len(data) != opened.st_size
                    or final.st_size != opened.st_size
                    or final.st_mtime_ns != opened.st_mtime_ns
                ):
                    raise JsonResumeImportError(
                        f"Could not read {input_path}: input changed during read"
                    )
                # A rewrite can restore mtime, and ctime is unreliable (Windows
                # reports creation time; renaming the open inode updates it),
                # so always confirm the bytes with a second bounded read.
                stream.seek(0)
                reread = stream.read(MAX_INPUT_BYTES + 1)
                checked = os.fstat(fd)
                if reread != data or (checked.st_size, checked.st_mtime_ns) != (
                    final.st_size,
                    final.st_mtime_ns,
                ):
                    raise JsonResumeImportError(
                        f"Could not read {input_path}: input changed during read"
                    )
    except OSError as exc:
        raise JsonResumeImportError(f"Could not read {input_path}: {exc}") from exc
    return load_document_bytes(data, source=str(input_path))


def load_document_bytes(data: bytes, *, source: str = "input") -> dict:
    if len(data) > MAX_INPUT_BYTES:
        raise JsonResumeImportError(
            f"Input exceeds maximum size of {MAX_INPUT_BYTES} bytes"
        )
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise JsonResumeImportError(f"Invalid UTF-8 in {source}: {exc}") from exc
    return _loads_document(text)
