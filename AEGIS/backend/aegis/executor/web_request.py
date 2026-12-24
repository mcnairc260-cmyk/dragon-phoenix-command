"""HTTP requests to an address that was checked first.

The name is looked up one time. The connection then goes to exactly that address, so a DNS server
cannot give a safe address for the check and a private one for the connection. Redirects are not
followed: a redirect is a new target, and a new target needs a new decision.
"""

from __future__ import annotations

import contextlib
import http.client
import ipaddress
import socket
import ssl
import threading
from collections.abc import Mapping
from urllib.parse import urlsplit

from .errors import AdapterError
from .operation import Operation

_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_SAFE_RESPONSE_HEADERS = frozenset(
    {
        "content-type",
        "content-length",
        "location",
        "date",
        "etag",
        "last-modified",
        "retry-after",
        "cache-control",
        "x-request-id",
        "link",
    }
)


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        # Some IPv6 forms carry an IPv4 address inside. Check that one too.
        if ip.teredo:
            return False
        inner = ip.ipv4_mapped or ip.sixtofour
        if inner is None and ip in _NAT64:
            inner = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if inner is not None:
            return is_public(str(inner))
    return ip.is_global and not (
        ip.is_multicast
        or ip.is_reserved
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
    )


def find_address(host: str, port: int, private_hosts: frozenset[str]) -> str:
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise AdapterError("HOST_NOT_FOUND", "The host name was not found.", started=False) from exc
    addresses = list(dict.fromkeys(str(item[4][0]) for item in found))
    if f"{host}:{port}" not in private_hosts:
        # One bad address is enough to refuse. A mix of good and bad ones is a known trick.
        for address in addresses:
            if not is_public(address):
                raise AdapterError(
                    "DESTINATION_PRIVATE",
                    "The host name points to a private or special network address.",
                    started=False,
                )
    if not addresses:
        raise AdapterError("HOST_NOT_FOUND", "The host name was not found.", started=False)
    return addresses[0]


class _FixedConnection(http.client.HTTPConnection):
    def __init__(
        self, host: str, port: int, address: str, tls: ssl.SSLContext | None, timeout: float
    ):
        super().__init__(host, port, timeout=timeout)
        self._address, self._tls = address, tls
        self._wire: socket.socket | None = None

    def connect(self) -> None:
        sock = socket.create_connection((self._address, self.port), self.timeout)
        if self._tls is not None:
            try:
                sock = self._tls.wrap_socket(sock, server_hostname=self.host)
            except BaseException:
                sock.close()
                raise
        self.sock = self._wire = sock

    def cut(self) -> None:
        """Break the connection from another thread.

        ``self.sock`` is not enough: http.client sets it to None while the answer is still open.
        """
        if self._wire is not None:
            with contextlib.suppress(OSError):
                self._wire.shutdown(socket.SHUT_RDWR)


def send(
    operation: Operation,
    *,
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: str | None,
    timeout: int,
    limit: int,
    private_hosts: frozenset[str],
) -> dict[str, object]:
    parts = urlsplit(url)
    host = parts.hostname or ""
    secure = parts.scheme == "https"
    port = parts.port or (443 if secure else 80)
    address = find_address(host, port, private_hosts)
    if operation.cancelled.is_set():
        raise AdapterError("STOPPED", "The action was stopped before it started.", started=False)
    connection = _FixedConnection(
        host, port, address, ssl.create_default_context() if secure else None, timeout
    )
    operation.on_cancel(connection.cut)
    # A server can send one byte at a time for ever. This clock ends the whole exchange.
    expired = threading.Event()

    def end() -> None:
        expired.set()
        connection.cut()

    clock = threading.Timer(timeout, end)
    clock.daemon = True
    clock.start()
    connected = False
    try:
        connection.connect()
        connected = True
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        data = body.encode("utf-8") if body is not None else None
        fixed = {"user-agent": "AEGIS", "accept-encoding": "identity", "connection": "close"}
        connection.request(method, target, body=data, headers={**fixed, **headers})
        response = connection.getresponse()
        content = response.read(limit + 1)
        if (
            expired.is_set()
            or operation.cancelled.is_set()
            or (response.length and len(content) <= limit)
        ):
            # A cut connection looks like a normal end. A half answer must not look complete.
            raise ConnectionError("the answer is not complete")
        text_like = _is_text(response.headers.get("content-type", ""))
        return {
            "status_code": response.status,
            "headers": {
                k.lower(): v
                for k, v in response.getheaders()
                if k.lower() in _SAFE_RESPONSE_HEADERS
            },
            "body": content[:limit].decode("utf-8", "replace") if text_like else "",
            "body_omitted": bool(content) and not text_like,
            "truncated": len(content) > limit,
            "address": address,
        }
    except ssl.SSLCertVerificationError as exc:
        raise AdapterError(
            "TLS_FAILED", "The server certificate is not valid.", started=False
        ) from exc
    except (OSError, http.client.HTTPException, ValueError) as exc:
        if expired.is_set() or isinstance(exc, TimeoutError):
            raise AdapterError("TIMED_OUT", "The server took too long.", started=connected) from exc
        raise AdapterError(
            "REQUEST_FAILED", f"The connection failed ({type(exc).__name__}).", started=connected
        ) from exc
    finally:
        clock.cancel()
        connection.close()


def _is_text(content_type: str) -> bool:
    kind = content_type.split(";", 1)[0].strip().lower()
    return (
        kind.startswith("text/")
        or kind
        in {
            "",
            "application/json",
            "application/xml",
            "application/javascript",
            "application/x-www-form-urlencoded",
            "application/x-ndjson",
        }
        or kind.endswith(("+json", "+xml"))
    )
