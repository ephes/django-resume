import errno
import hashlib
import http.client
import json
import math
import os
import stat
import ipaddress
import socket
import ssl
import string
import time
from threading import Event, Timer
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, cast
from urllib.parse import quote, urljoin, urlsplit

from django.contrib.auth import get_user_model
from django.forms import CharField, Form
from django.core.exceptions import ValidationError
from django.core.validators import validate_slug
from django.db import IntegrityError, router, transaction

from ...interchange.coordinator import (
    PathConflictError,
    build_document,
    collect_adapters,
)
from ...interchange.conflicts import detect_path_conflicts
from ...interchange.pointer import get_pointer, has_pointer, validate_pointer
from ...interchange.report import ImportReport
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
)
from .mapping import is_filled, unimported_item_fields
from .validation import MAX_NESTING_DEPTH, drop_empty_dates, validate_document

FORMAT_ID = "json_resume"
MAX_INPUT_BYTES = 2 * 1024 * 1024
MAX_INTEGER_DIGITS = 4300
URL_FETCH_TIMEOUT_SECONDS = 10
URL_FETCH_TOTAL_SECONDS = 15
MAX_URL_REDIRECTS = 5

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


class JsonResumeImportError(ValueError):
    """Raised when a JSON Resume document cannot be imported."""

    def __init__(self, message: str, *, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field


@dataclass
class JsonResumeImport:
    resume: Resume | None
    report: ImportReport


@dataclass(frozen=True)
class _ResolvedImportURL:
    url: str
    scheme: str
    hostname: str
    port: int
    address: str
    request_target: str
    host_header: str


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise JsonResumeImportError(f"Duplicate JSON object key {key!r}")
        result[key] = value
    return result


def _coerce_document(document: object) -> dict:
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


def _check_nesting_depth(document: dict) -> None:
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
    document = _coerce_document(document)
    _check_nesting_depth(document)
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


def _is_public_address(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_global
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_private
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def _validate_import_url(url: str) -> _ResolvedImportURL:
    try:
        parsed = urlsplit(url)
        username, password = parsed.username, parsed.password
        hostname, port = parsed.hostname, parsed.port
    except ValueError as exc:
        raise JsonResumeImportError(
            "Invalid JSON Resume URL authority", field="source_url"
        ) from exc
    if parsed.scheme not in {"http", "https"}:
        raise JsonResumeImportError(
            "JSON Resume URL must use http or https", field="source_url"
        )
    if username or password:
        raise JsonResumeImportError(
            "JSON Resume URL must not include credentials", field="source_url"
        )
    if not hostname:
        raise JsonResumeImportError(
            "JSON Resume URL must include a host", field="source_url"
        )
    request_target = parsed.path or "/"
    if parsed.query:
        request_target = f"{request_target}?{parsed.query}"
    try:
        hostname = hostname.encode("idna").decode("ascii")
        # Keep existing percent escapes and delimiters.
        request_target = quote(request_target, safe=string.punctuation)
    except UnicodeError as exc:
        raise JsonResumeImportError(
            "JSON Resume URL cannot be encoded", field="source_url"
        ) from exc
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    try:
        resolved = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise JsonResumeImportError(
            f"Could not resolve JSON Resume URL: {exc}", field="source_url"
        ) from exc
    if not resolved:
        raise JsonResumeImportError(
            "Could not resolve JSON Resume URL", field="source_url"
        )
    address = str(resolved[0][4][0])
    for _family, _type, _proto, _canonname, sockaddr in resolved:
        if not _is_public_address(str(sockaddr[0])):
            raise JsonResumeImportError(
                "JSON Resume URL host must resolve to a public address",
                field="source_url",
            )
    host_header = hostname
    if ":" in host_header and not host_header.startswith("["):
        host_header = f"[{host_header}]"
    default_port = 443 if parsed.scheme == "https" else 80
    if port != default_port:
        host_header = f"{host_header}:{port}"
    return _ResolvedImportURL(
        url=url,
        scheme=parsed.scheme,
        hostname=hostname,
        port=port,
        address=address,
        request_target=request_target,
        host_header=host_header,
    )


def _set_tcp_no_delay(sock: socket.socket) -> None:
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError as exc:
        if exc.errno != errno.ENOPROTOOPT:
            raise


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, address: str) -> None:
        super().__init__(host, port=port, timeout=URL_FETCH_TIMEOUT_SECONDS)
        self._resolved_address = address

    def connect(self) -> None:
        self.sock = socket.create_connection(
            (self._resolved_address, self.port),
            self.timeout,
        )
        _set_tcp_no_delay(self.sock)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, address: str) -> None:
        self._ssl_context = ssl.create_default_context()
        super().__init__(
            host,
            port=port,
            timeout=URL_FETCH_TIMEOUT_SECONDS,
            context=self._ssl_context,
        )
        self._resolved_address = address

    def connect(self) -> None:
        assert self.timeout is not None
        deadline = time.monotonic() + self.timeout
        sock = socket.create_connection(
            (self._resolved_address, self.port),
            self.timeout,
        )
        _set_tcp_no_delay(sock)
        try:
            sock.settimeout(_remaining_fetch_time(deadline))
        except TimeoutError:
            sock.close()
            raise
        self.sock = self._ssl_context.wrap_socket(
            sock,
            server_hostname=self.host,
        )


def _connection_for_url(url: _ResolvedImportURL) -> http.client.HTTPConnection:
    connection_class = (
        _PinnedHTTPSConnection if url.scheme == "https" else _PinnedHTTPConnection
    )
    return connection_class(url.hostname, url.port, url.address)


def _remaining_fetch_time(deadline: float, expired: Event | None = None) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0 or (expired is not None and expired.is_set()):
        raise TimeoutError("total fetch deadline exceeded")
    return min(URL_FETCH_TIMEOUT_SECONDS, remaining)


def _interrupt_fetch(sock: socket.socket, expired: Event) -> None:
    # Also interrupt a peer dripping headers or chunk framing inside read1().
    expired.set()
    try:
        # Bypass SSLSocket.shutdown: it clears _sslobj concurrently with reads.
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except OSError:
        pass


def load_document_url(url: str) -> dict:
    deadline = time.monotonic() + URL_FETCH_TOTAL_SECONDS
    expired = Event()
    current_url = url
    for _redirect in range(MAX_URL_REDIRECTS + 1):
        connection = None
        timer = None
        response = None
        try:
            _remaining_fetch_time(deadline, expired)
            checked_url = _validate_import_url(current_url)
            connection = _connection_for_url(checked_url)
            connection.timeout = _remaining_fetch_time(deadline, expired)
            connection.connect()
            sock = connection.sock
            if sock is not None:
                sock.settimeout(_remaining_fetch_time(deadline, expired))
                timer = Timer(
                    deadline - time.monotonic(), _interrupt_fetch, (sock, expired)
                )
                timer.daemon = True
                timer.start()
            connection.request(
                "GET",
                checked_url.request_target,
                headers={
                    "Host": checked_url.host_header,
                    "Accept": (
                        "application/json, application/schema+json;q=0.9, */*;q=0.1"
                    ),
                    "User-Agent": "django-resume-json-import",
                },
            )
            response = connection.getresponse()
            _remaining_fetch_time(deadline, expired)
            if response.status in {301, 302, 303, 307, 308}:
                location = response.getheader("Location")
                if not location:
                    raise JsonResumeImportError(
                        "Could not read JSON Resume URL: redirect without Location",
                        field="source_url",
                    )
                try:
                    # http.client decodes header bytes as Latin-1.
                    location = location.encode("iso-8859-1").decode("utf-8")
                except UnicodeError:
                    pass  # The next hop encodes it as it is.
                try:
                    current_url = urljoin(checked_url.url, location)
                except ValueError as exc:
                    raise JsonResumeImportError(
                        "Invalid JSON Resume URL authority", field="source_url"
                    ) from exc
                continue
            if response.status >= 400:
                raise JsonResumeImportError(
                    f"Could not read JSON Resume URL: HTTP {response.status}",
                    field="source_url",
                )
            content_length = response.headers.get("Content-Length")
            if content_length is not None:
                try:
                    content_length_value = int(content_length)
                except ValueError:
                    content_length_value = 0
                if content_length_value > MAX_INPUT_BYTES:
                    raise JsonResumeImportError(
                        f"Input exceeds maximum size of {MAX_INPUT_BYTES} bytes",
                        field="source_url",
                    )
            data = bytearray()
            while len(data) <= MAX_INPUT_BYTES:
                timeout = _remaining_fetch_time(deadline, expired)
                # getresponse() transfers close-style transports to the response.
                # Its file owns that socket until EOF; only the connection-owned
                # socket may still be configured here. The timer remains armed
                # against the original transport while the response is reading.
                live_sock = connection.sock
                if live_sock is not None:
                    live_sock.settimeout(timeout)
                chunk = response.read1(min(64 * 1024, MAX_INPUT_BYTES + 1 - len(data)))
                _remaining_fetch_time(deadline, expired)
                if not chunk:
                    break
                data.extend(chunk)
        except JsonResumeImportError:
            raise
        except (http.client.HTTPException, OSError) as exc:
            message = (
                "total fetch deadline exceeded"
                if expired.is_set() or time.monotonic() >= deadline
                else str(exc)
            )
            raise JsonResumeImportError(
                f"Could not read JSON Resume URL: {message}", field="source_url"
            ) from exc
        finally:
            if timer is not None:
                timer.cancel()
            if response is not None:
                response.close()
            if connection is not None:
                connection.close()
        if len(data) > MAX_INPUT_BYTES:
            raise JsonResumeImportError(
                f"Input exceeds maximum size of {MAX_INPUT_BYTES} bytes",
                field="source_url",
            )
        try:
            return load_document_bytes(bytes(data), source=checked_url.url)
        except JsonResumeImportError as exc:
            exc.field = "source_url"
            raise
    raise JsonResumeImportError(
        f"Could not read JSON Resume URL: exceeded {MAX_URL_REDIRECTS} redirects",
        field="source_url",
    )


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
        get_adapters = getattr(plugin, "get_import_adapters", None)
        adapter = get_adapters().get(FORMAT_ID) if callable(get_adapters) else None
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


def _report_restored_plugin_data(plugin_data: dict) -> ImportReport:
    return ImportReport(restored_plugins=sorted(plugin_data))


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
        get_adapters = getattr(plugin, "get_import_adapters", None)
        adapter = get_adapters().get(FORMAT_ID) if callable(get_adapters) else None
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
        get_adapters = getattr(plugin, "get_export_adapters", None)
        if plugin.name in plugin_names and callable(get_adapters):
            adapter = get_adapters().get(FORMAT_ID)
            for path in getattr(adapter, "owned_paths", None) or ():
                # Invalid declarations are reported when the adapters are resolved.
                roots.add(path.removeprefix("/").split("/")[0])
    return roots


def _invalid_import(errors: list[str]) -> PreparedJsonResumeImport:
    return PreparedJsonResumeImport(
        plan=None, report=ImportReport(valid=False, validation_errors=errors)
    )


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
    document = _coerce_document(document)
    _check_nesting_depth(document)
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

    django_resume_meta_value = get_pointer(document, "/meta/django_resume", None)
    if django_resume_meta_value is None:
        django_resume_meta = {}
    elif isinstance(django_resume_meta_value, dict):
        django_resume_meta = django_resume_meta_value
    else:
        return _invalid_import(["meta.django_resume must be an object"])
    envelope_notes = []
    ignored_envelope = False
    if "version" in django_resume_meta:
        version = django_resume_meta["version"]
        if type(version) is not int or version != DJANGO_RESUME_META_VERSION:
            message = "meta.django_resume.version must be the supported integer 1"
            if restore_django_resume_data:
                return _invalid_import([message])
            envelope_notes.append(
                f"{message}; private envelope ignored in portable mode"
            )
            ignored_envelope = True
    elif django_resume_meta and restore_django_resume_data:
        envelope_notes.append(
            "accepted legacy meta.django_resume envelope without version as v1"
        )
    if ignored_envelope:
        # Portable mode must not retain private data for a later exact export.
        django_resume_meta = {}
    restored_plugin_data = django_resume_meta.get("plugin_data")
    portable_sections = sorted(set(document) - {"$schema", "meta"})
    if restore_django_resume_data and "plugin_data" in django_resume_meta:
        envelope_errors = _validate_restored_plugin_data(restored_plugin_data)
        if envelope_errors:
            return _invalid_import(envelope_errors)
        restored_plugin_data = cast(dict, restored_plugin_data)
        plugin_data = deepcopy(restored_plugin_data)
        report = _report_restored_plugin_data(plugin_data)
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
    report.notes[:0] = normalization_notes + envelope_notes
    if report.validation_errors:
        report.valid = False
        return PreparedJsonResumeImport(plan=None, report=report)
    resume_name = name or get_pointer(document, "/basics/name", "") or slug
    _validate_resume_metadata(slug=slug, name=resume_name)
    json_resume_state: dict[str, Any] = {"source_plugin_data": deepcopy(plugin_data)}
    if not ignored_envelope and (
        restore_django_resume_data or "plugin_data" not in django_resume_meta
    ):
        json_resume_state["source_document"] = deepcopy(document)
    elif ignored_envelope:
        report.notes.append(
            "did not store source JSON Resume document for exact re-export because "
            "the unsupported meta.django_resume envelope was ignored"
        )
    else:
        report.notes.append(
            "did not store source JSON Resume document for exact re-export because "
            "meta.django_resume.plugin_data was ignored"
        )
    integration_data: dict[str, Any] = {"json_resume": json_resume_state}
    source_adapter_document, source_notes = _build_source_adapter_document(
        plugin_data=plugin_data,
        owner=owner,
        slug=slug,
        name=resume_name,
        registry=registry,
    )
    report.notes.extend(source_notes)
    if source_adapter_document is not None:
        integration_data["json_resume"]["source_adapter_document"] = (
            source_adapter_document
        )
        if "source_document" in integration_data["json_resume"]:
            report.notes.append(
                "stored source JSON Resume document for exact re-export while mapped "
                "projection and plugin data remain unchanged"
            )
    meta = document.get("meta")
    meta_extensions = third_party_meta(meta)
    if meta_extensions:
        integration_data["json_resume"]["meta_extensions"] = meta_extensions
        report.notes.append(
            "stored third-party meta key(s) "
            f"{', '.join(sorted(meta_extensions))} for re-export"
        )
    stale_meta_keys = sorted(
        key
        for key in SOURCE_DOCUMENT_META_KEYS
        if isinstance(meta, dict) and key in meta
    )
    if stale_meta_keys:
        report.notes.append(
            f"meta {', '.join(stale_meta_keys)} describe the source document and "
            "are re-exported only while the resume is unchanged"
        )
    preserved_extensions = django_resume_meta.get("preserved_extensions")
    if isinstance(preserved_extensions, list):
        integration_data["json_resume"]["preserved_extensions"] = deepcopy(
            preserved_extensions
        )
        report.notes.append("stored meta.django_resume.preserved_extensions")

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
