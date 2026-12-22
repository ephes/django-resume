"""Fetch a JSON Resume document from a public HTTP(S) URL.

Every hop must resolve to public addresses, the connection goes to the address
that was checked, and one deadline covers all redirects and the body.
"""

import errno
import http.client
import ipaddress
import socket
import ssl
import string
import time
from dataclasses import dataclass
from threading import Event, Timer
from urllib.parse import quote, urljoin, urlsplit

from .parsing import MAX_INPUT_BYTES, JsonResumeImportError, load_document_bytes

URL_FETCH_TIMEOUT_SECONDS = 10
URL_FETCH_TOTAL_SECONDS = 15
MAX_URL_REDIRECTS = 5


@dataclass(frozen=True)
class _ResolvedImportURL:
    url: str
    scheme: str
    hostname: str
    port: int
    address: str
    request_target: str
    host_header: str


def _url_error(message: str) -> JsonResumeImportError:
    return JsonResumeImportError(message, field="source_url")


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
        raise _url_error("Invalid JSON Resume URL authority") from exc
    if parsed.scheme not in {"http", "https"}:
        raise _url_error("JSON Resume URL must use http or https")
    if username or password:
        raise _url_error("JSON Resume URL must not include credentials")
    if not hostname:
        raise _url_error("JSON Resume URL must include a host")
    request_target = parsed.path or "/"
    if parsed.query:
        request_target = f"{request_target}?{parsed.query}"
    try:
        hostname = hostname.encode("idna").decode("ascii")
        # Keep existing percent escapes and delimiters.
        request_target = quote(request_target, safe=string.punctuation)
    except UnicodeError as exc:
        raise _url_error("JSON Resume URL cannot be encoded") from exc
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    try:
        resolved = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise _url_error(f"Could not resolve JSON Resume URL: {exc}") from exc
    if not resolved:
        raise _url_error("Could not resolve JSON Resume URL")
    address = str(resolved[0][4][0])
    for _family, _type, _proto, _canonname, sockaddr in resolved:
        if not _is_public_address(str(sockaddr[0])):
            raise _url_error("JSON Resume URL host must resolve to a public address")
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


def _redirect_url(current_url: str, response: http.client.HTTPResponse) -> str:
    location = response.getheader("Location")
    if not location:
        raise _url_error("Could not read JSON Resume URL: redirect without Location")
    try:
        # http.client decodes header bytes as Latin-1.
        location = location.encode("iso-8859-1").decode("utf-8")
    except UnicodeError:
        pass  # The next hop encodes it as it is.
    try:
        return urljoin(current_url, location)
    except ValueError as exc:
        raise _url_error("Invalid JSON Resume URL authority") from exc


def _refuse_error_or_oversize(response: http.client.HTTPResponse) -> None:
    if response.status >= 400:
        raise _url_error(f"Could not read JSON Resume URL: HTTP {response.status}")
    content_length = response.headers.get("Content-Length")
    if content_length is None:
        return
    try:
        content_length_value = int(content_length)
    except ValueError:
        return
    if content_length_value > MAX_INPUT_BYTES:
        raise _url_error(f"Input exceeds maximum size of {MAX_INPUT_BYTES} bytes")


def _read_body(
    connection: http.client.HTTPConnection,
    response: http.client.HTTPResponse,
    deadline: float,
    expired: Event,
) -> bytes:
    """Read at most one byte more than the size limit."""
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
    return bytes(data)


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
                current_url = _redirect_url(checked_url.url, response)
                continue
            _refuse_error_or_oversize(response)
            data = _read_body(connection, response, deadline, expired)
        except JsonResumeImportError:
            raise
        except (http.client.HTTPException, OSError) as exc:
            message = (
                "total fetch deadline exceeded"
                if expired.is_set() or time.monotonic() >= deadline
                else str(exc)
            )
            raise _url_error(f"Could not read JSON Resume URL: {message}") from exc
        finally:
            if timer is not None:
                timer.cancel()
            if response is not None:
                response.close()
            if connection is not None:
                connection.close()
        if len(data) > MAX_INPUT_BYTES:
            raise _url_error(f"Input exceeds maximum size of {MAX_INPUT_BYTES} bytes")
        try:
            return load_document_bytes(data, source=checked_url.url)
        except JsonResumeImportError as exc:
            exc.field = "source_url"
            raise
    raise _url_error(
        f"Could not read JSON Resume URL: exceeded {MAX_URL_REDIRECTS} redirects"
    )
