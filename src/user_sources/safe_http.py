"""SSRF-safe HTTP GET for user-defined data sources.

The URL of a user source comes from the user, so a fetch must never reach our own
host, the internal network or a cloud metadata service. Independent layers:

1. URL policy (check_url), before any I/O: http/https only, no userinfo, the
   default port or 80/443/8080/8443, and a host that is either a public IP
   literal or a DNS name with a dot that is not localhost-like or an internal
   suffix (.local, .internal, ...). Odd IPv4 spellings (127.1, 2130706433,
   0x7f.0.0.1) are refused.
2. Address policy at CONNECT time (SafeNetworkBackend): the backend resolves the
   name itself, refuses the connection if ANY resolved address is not public and
   then connects to the vetted IP. There is no second lookup, so DNS rebinding
   cannot swap the answer between the check and the connection. TLS SNI and the
   certificate check still use the hostname: httpcore passes the origin host to
   start_tls, not the address we connected to. "Public" is an allowlist for IPv6
   (global unicast 2000::/3, minus special ranges; embedded IPv4 forms are judged
   by their IPv4 address) and a blocklist on top of is_global for IPv4. Every
   lookup runs in its own thread with a time limit, so names served by a hanging
   DNS server cannot stall other fetches.
3. Redirects are followed manually (max 3). Every hop passes 1 and 2 again and
   the auth header is dropped for good once the origin changes.
4. Limits: connect 5 s, read 15 s, a hard overall deadline of 25 s (enforced on
   every socket operation, so a slow drip cannot stretch it), 3 MB per response
   on the wire and after decompression (streamed and aborted early), no
   cookies, no proxies from the environment, a generic User-Agent.

Resolver, connector, clock and transport are injectable, so tests never touch
the network.
"""

from __future__ import annotations

import codecs
import ipaddress
import logging
import re
import socket
import ssl
import threading
import time
import zlib
from dataclasses import dataclass
from typing import Any, Callable, Iterable

import httpcore
import httpx

log = logging.getLogger(__name__)

USER_AGENT = "agent-platform/0.2 (user source fetcher)"
ALLOWED_SCHEMES = ("http", "https")
ALLOWED_PORTS = frozenset({80, 443, 8080, 8443})
DEFAULT_PORTS = {"http": 80, "https": 443}
MAX_URL_CHARS = 2048
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 15.0
DEADLINE = 25.0
MAX_BYTES = 3 * 1024 * 1024
MAX_REDIRECTS = 3
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
MAX_CONNECT_ATTEMPTS = 4  # addresses tried per connection (all of them were vetted)

Resolver = Callable[[str, int], Iterable[str]]
Connector = Callable[[str, int, "float | None"], httpcore.NetworkStream]
Clock = Callable[[], float]

PRIVATE_ADDRESS = (
    "Adres prowadzi do sieci lokalnej, wewnętrznej lub zastrzeżonej. Podaj publiczny adres w internecie."
)


class FetchError(Exception):
    """A fetch failed.

    `message` is Polish and safe to show: it never contains secrets, a query string or
    free text taken from the remote server.
    `kind`: blocked | dns | network | tls | timeout | too_large | redirect | encoding | busy.
    """

    def __init__(self, message: str, kind: str = "network") -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind


class BlockedUrl(FetchError):
    """The URL, a redirect target or a resolved address is not allowed (SSRF policy)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, kind="blocked")


# ---------------------------------------------------------------------------
# Address policy
# ---------------------------------------------------------------------------


def _networks(*cidrs: str) -> tuple[Any, ...]:
    return tuple(ipaddress.ip_network(c) for c in cidrs)


# Belt and braces next to ipaddress.is_global (whose tables vary between Python
# versions and which counts multicast and some special ranges as global).
_BLOCKED_V4 = _networks(
    "0.0.0.0/8",  # "this network", 0.0.0.0
    "10.0.0.0/8",
    "100.64.0.0/10",  # carrier-grade NAT (also some cloud metadata, e.g. 100.100.100.200)
    "127.0.0.0/8",
    "169.254.0.0/16",  # link-local, cloud metadata 169.254.169.254
    "172.16.0.0/12",
    "192.0.0.0/24",  # IETF protocol assignments
    "192.0.2.0/24",  # documentation
    "192.88.99.0/24",  # deprecated 6to4 relay anycast
    "192.168.0.0/16",
    "198.18.0.0/15",  # benchmarking
    "198.51.100.0/24",  # documentation
    "203.0.113.0/24",  # documentation
    "224.0.0.0/4",  # multicast
    "240.0.0.0/4",  # reserved, incl. 255.255.255.255
)
_BLOCKED_V6 = _networks(
    "::/128",
    "::1/128",
    "64:ff9b:1::/48",  # local-use NAT64
    "100::/64",  # discard-only
    "2001::/32",  # Teredo
    "2001:2::/48",  # benchmarking
    "2001:10::/28",  # ORCHID
    "2001:20::/28",  # ORCHIDv2
    "2001:db8::/32",  # documentation
    "2002::/16",  # 6to4
    "3fff::/20",  # documentation
    "5f00::/16",  # SRv6 SIDs
    "fc00::/7",  # unique local (ULA), e.g. AWS metadata fd00:ec2::254
    "fe80::/10",  # link-local
    "fec0::/10",  # deprecated site-local
    "ff00::/8",  # multicast
)
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
# Only global unicast (2000::/3) is routed on the internet. The rest of the IPv6
# space is reserved, local or special, and ipaddress.is_global still calls much of
# it global: e.g. ::ffff:0:a.b.c.d, the IPv4-translated form that a stateless
# translator (SIIT, some IPv6-only clusters) turns into a.b.c.d - including
# 127.0.0.1 or 169.254.169.254. Allowlist, not blocklist.
_GLOBAL_UNICAST_V6 = ipaddress.ip_network("2000::/3")


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """The IPv4 address an IPv6 address really points to (mapped, compatible, NAT64)."""
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    packed = ip.packed
    if packed[:12] == bytes(12) and int(ip) > 1:  # IPv4-compatible ::a.b.c.d (deprecated)
        return ipaddress.IPv4Address(packed[12:])
    if ip in _NAT64:
        return ipaddress.IPv4Address(packed[12:])
    return None


def _public_v4(ip: ipaddress.IPv4Address) -> bool:
    if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local:
        return False
    return not any(ip in net for net in _BLOCKED_V4)


def is_public_ip(value: Any) -> bool:
    """True only for a globally routable unicast address (anything unparsable is not)."""
    try:
        ip = value if isinstance(value, (ipaddress.IPv4Address, ipaddress.IPv6Address)) else ipaddress.ip_address(str(value))
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv4Address):
        return _public_v4(ip)
    if ip.scope_id:
        return False  # zone-scoped addresses are link-local by nature
    embedded = _embedded_ipv4(ip)
    if embedded is not None:
        return _public_v4(embedded)
    if ip not in _GLOBAL_UNICAST_V6:
        return False
    if not ip.is_global or ip.is_multicast or ip.is_site_local or ip.is_link_local or ip.is_loopback:
        return False
    return not any(ip in net for net in _BLOCKED_V6)


def _connect_address(value: str) -> str:
    """Where to connect for a vetted answer: mapped/compatible IPv6 goes straight to its IPv4."""
    ip = ipaddress.ip_address(value)
    if isinstance(ip, ipaddress.IPv6Address) and ip not in _NAT64:
        embedded = _embedded_ipv4(ip)
        if embedded is not None:
            return str(embedded)
    return str(ip)


# ---------------------------------------------------------------------------
# URL policy
# ---------------------------------------------------------------------------

_LOCAL_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback", "broadcasthost"})
_LOCAL_SUFFIXES = (
    ".localhost",
    ".local",
    ".localdomain",
    ".internal",  # e.g. metadata.google.internal
    ".intranet",
    ".lan",
    ".home",
    ".corp",
    ".private",
    ".arpa",  # reverse DNS and home.arpa
)
_LABEL = r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"
_HOST_RE = re.compile(rf"^{_LABEL}(?:\.{_LABEL})+$")
_NUMERIC_LABEL = re.compile(r"^(?:0x[0-9a-f]*|[0-9]+)$")


def check_url(url: Any) -> httpx.URL:
    """Parse and vet a URL before any network I/O. Raises BlockedUrl with a Polish message."""
    if not isinstance(url, str):
        raise BlockedUrl("Podaj adres URL jako tekst.")
    text = url.strip()
    if not text:
        raise BlockedUrl("Podaj adres URL.")
    if len(text) > MAX_URL_CHARS:
        raise BlockedUrl(f"Adres jest za długi (maks. {MAX_URL_CHARS} znaków).")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        raise BlockedUrl("Adres nie może zawierać spacji ani znaków sterujących.")
    try:
        parsed = httpx.URL(text)
    except (httpx.InvalidURL, ValueError, UnicodeError):
        raise BlockedUrl("To nie jest poprawny adres URL.") from None

    if parsed.scheme not in ALLOWED_SCHEMES:
        raise BlockedUrl("Adres musi zaczynać się od http:// lub https://.")
    if parsed.userinfo:
        raise BlockedUrl(
            "Adres nie może zawierać loginu ani hasła (użytkownik:hasło@). Klucz do API podaj jako nagłówek i sekret."
        )
    if parsed.port is not None and parsed.port not in ALLOWED_PORTS:
        raise BlockedUrl(f"Niedozwolony port {parsed.port}. Dozwolone są porty 80, 443, 8080 i 8443.")
    _check_host(parsed)
    return parsed


def _check_host(parsed: httpx.URL) -> None:
    host = parsed.raw_host.decode("ascii", "replace").lower()  # the IDNA form DNS sees
    if host.endswith("."):
        host = host[:-1]  # one root dot is fine; "example.com.." is not a valid name
    if not host:
        raise BlockedUrl("Adres nie zawiera nazwy serwera.")
    try:
        literal = ipaddress.ip_address(host)  # IPv6 literals come without brackets
    except ValueError:
        literal = None
    if literal is not None:
        if not is_public_ip(literal):
            raise BlockedUrl(PRIVATE_ADDRESS)
        return
    labels = host.split(".")
    if _NUMERIC_LABEL.fullmatch(labels[-1]):
        # No TLD is numeric, so this is an IPv4 address in a non-standard spelling
        raise BlockedUrl("Nietypowy zapis adresu IP. Podaj nazwę domeny albo adres w postaci 203.0.113.7.")
    if host in _LOCAL_NAMES or host.endswith(_LOCAL_SUFFIXES):
        raise BlockedUrl(f"Nazwa {host} jest zarezerwowana dla sieci lokalnej. Podaj publiczny adres w internecie.")
    if len(labels) < 2:
        raise BlockedUrl("Podaj pełną nazwę domeny z kropką, np. example.com.")
    if len(host) > 253 or not _HOST_RE.fullmatch(host):
        raise BlockedUrl("Niepoprawna nazwa serwera w adresie.")


def origin_of(url: httpx.URL) -> tuple[str, str, int]:
    host = url.raw_host.decode("ascii", "replace").lower().rstrip(".")
    return url.scheme, host, url.port or DEFAULT_PORTS.get(url.scheme, 0)


def origin_text(url: httpx.URL | str) -> str:
    """The origin of `url` as text, "scheme://host[:port]", normalized exactly like origin_of.

    Lower-case scheme and host (the IDNA form DNS sees, without the root dot), IPv6
    literals in brackets, and the port written only when it is not the scheme's
    default: https://example.com and https://example.com:443 are one origin,
    https://example.com:8443 is another (the web's origin serialization, RFC 6454).
    Two URLs give the same text exactly when origin_of calls them the same origin.
    Raises ValueError for a URL without a scheme or host.
    """
    try:
        parsed = url if isinstance(url, httpx.URL) else httpx.URL(url)
    except (httpx.InvalidURL, ValueError, UnicodeError, TypeError):
        raise ValueError("not a valid URL") from None
    scheme, host, port = origin_of(parsed)
    if not scheme or not host:
        raise ValueError("URL without a scheme or host")
    if ":" in host:
        host = f"[{host}]"
    return f"{scheme}://{host}" if port == DEFAULT_PORTS.get(scheme) else f"{scheme}://{host}:{port}"


# ---------------------------------------------------------------------------
# Auth header policy (shared with the service's input validation)
# ---------------------------------------------------------------------------

HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
FORBIDDEN_HEADERS = frozenset(
    {
        "host",
        "cookie",
        "cookie2",
        "set-cookie",
        "content-length",
        "content-type",
        "content-encoding",
        "content-range",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "te",
        "trailer",
        "upgrade",
        "expect",
        "http2-settings",
        "accept-encoding",
        "user-agent",
        "via",
        "forwarded",
        "origin",
        "referer",
        "date",
        "range",
        "if-range",
        "max-forwards",
        # Headers that some proxies and frameworks trust for routing or method overrides
        "x-real-ip",
        "x-client-ip",
        "true-client-ip",
        "x-host",
        "x-original-host",
        "x-original-url",
        "x-rewrite-url",
        "x-http-method-override",
        "x-http-method",
        "x-method-override",
    }
)
FORBIDDEN_HEADER_PREFIXES = ("proxy-", "sec-", "x-forwarded-", "access-control-")
MAX_SECRET_CHARS = 2000


def auth_header_problem(name: Any) -> str | None:
    """Why `name` cannot carry a user's secret (Polish), or None when it can."""
    if not isinstance(name, str) or not HEADER_NAME_RE.fullmatch(name):
        return "Nazwa nagłówka może zawierać tylko litery, cyfry i myślniki (do 64 znaków), np. Authorization lub X-API-Key."
    lowered = name.lower()
    if lowered in FORBIDDEN_HEADERS or lowered.startswith(FORBIDDEN_HEADER_PREFIXES):
        return f"Nagłówek {name} jest niedozwolony. Użyj np. Authorization albo X-API-Key."
    return None


def secret_problem(value: Any) -> str | None:
    """Why `value` cannot be sent as a header value (Polish), or None when it can."""
    if not isinstance(value, str) or not value:
        return "Sekret nie może być pusty."
    if len(value) > MAX_SECRET_CHARS:
        return f"Sekret może mieć najwyżej {MAX_SECRET_CHARS} znaków."
    if any(not 0x20 <= ord(ch) <= 0x7E for ch in value):
        return "Sekret może zawierać tylko drukowalne znaki ASCII (bez polskich liter i znaków nowej linii)."
    return None


# ---------------------------------------------------------------------------
# Connect-time policy: resolver, network backend, transport
# ---------------------------------------------------------------------------

MAX_PENDING_LOOKUPS = 32  # DNS lookups in flight at once, process-wide (each holds one thread)
_LOOKUP_SLOTS = threading.BoundedSemaphore(MAX_PENDING_LOOKUPS)
DNS_BUSY = "Serwer wykonuje teraz zbyt wiele zapytań DNS. Spróbuj ponownie za chwilę."


def _lookup(resolver: Resolver, host: str, port: int, timeout: float | None) -> list[str]:
    """Run `resolver` in a daemon thread of its own and wait at most `timeout` seconds.

    getaddrinfo cannot be interrupted, so a lookup that hangs (e.g. a name served by
    an unresponsive DNS server, which any user can point a source at) keeps its
    thread until the OS gives up. With a small shared pool a handful of such names
    would stall every other fetch; here each lookup has its own thread and only the
    number of lookups in flight is capped (fail fast when it is reached).
    """
    slots = _LOOKUP_SLOTS
    if not slots.acquire(blocking=False):
        raise FetchError(DNS_BUSY, kind="busy")
    outcome: dict[str, Any] = {}
    done = threading.Event()

    def work() -> None:
        try:
            outcome["answers"] = resolver(host, port)
        except BaseException as e:  # noqa: BLE001 - handed to the waiting caller
            outcome["error"] = e
        finally:
            slots.release()
            done.set()

    try:
        threading.Thread(target=work, name="user-sources-dns", daemon=True).start()
    except RuntimeError:  # cannot start a thread: out of resources
        slots.release()
        raise FetchError(DNS_BUSY, kind="busy") from None
    if not done.wait(timeout):
        raise httpcore.ConnectTimeout("DNS lookup timed out")
    if "error" in outcome:
        raise FetchError(f"Nie znaleziono serwera {host} (błąd DNS).", kind="dns")
    return [str(a) for a in outcome.get("answers") or []]


def system_resolver(host: str, port: int) -> list[str]:
    """Every A/AAAA answer of the system resolver, in its order, without duplicates."""
    answers: list[str] = []
    for family, _type, _proto, _canon, sockaddr in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        if family in (socket.AF_INET, socket.AF_INET6):
            address = str(sockaddr[0])
            if address not in answers:
                answers.append(address)
    return answers


class _DeadlineStream(httpcore.NetworkStream):
    """Caps every socket operation at the time left until the fetch's deadline."""

    def __init__(self, inner: httpcore.NetworkStream, deadline: float, clock: Clock) -> None:
        self._inner = inner
        self._deadline = deadline
        self._clock = clock

    def _left(self, timeout: float | None, error: type[Exception]) -> float:
        left = self._deadline - self._clock()
        if left <= 0:
            raise error("overall deadline exceeded")
        return left if timeout is None else min(timeout, left)

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._inner.read(max_bytes, self._left(timeout, httpcore.ReadTimeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._inner.write(buffer, self._left(timeout, httpcore.WriteTimeout))

    def close(self) -> None:
        self._inner.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        inner = self._inner.start_tls(
            ssl_context, server_hostname=server_hostname, timeout=self._left(timeout, httpcore.ConnectTimeout)
        )
        return _DeadlineStream(inner, self._deadline, self._clock)

    def get_extra_info(self, info: str) -> Any:
        return self._inner.get_extra_info(info)


class SafeNetworkBackend(httpcore.SyncBackend):
    """httpcore backend that vets every resolved address before connecting to it."""

    def __init__(
        self,
        resolver: Resolver | None = None,
        *,
        connector: Connector | None = None,
        deadline: float | None = None,
        clock: Clock = time.monotonic,
        dns_timeout: float = CONNECT_TIMEOUT,
    ) -> None:
        self._resolver = resolver or system_resolver
        self._connector = connector
        self._deadline = deadline
        self._clock = clock
        self._dns_timeout = dns_timeout

    def _budget(self, timeout: float | None) -> float | None:
        if self._deadline is None:
            return timeout
        left = self._deadline - self._clock()
        if left <= 0:
            raise httpcore.ConnectTimeout("overall deadline exceeded")
        return left if timeout is None else min(timeout, left)

    def resolve(self, host: str, port: int, timeout: float | None = None) -> list[str]:
        """Resolve with a time limit (getaddrinfo itself cannot be given one)."""
        limits = [t for t in (timeout, self._dns_timeout) if t is not None]
        return _lookup(self._resolver, host, port, min(limits) if limits else None)

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        timeout = self._budget(timeout)
        answers = self.resolve(host, port, timeout)
        if not answers:
            raise FetchError(f"Nie znaleziono adresu serwera {host} (DNS).", kind="dns")
        # ANY non-public answer refuses the whole name: with a mixed answer the OS
        # (or a retry) could still pick the private address.
        if not all(is_public_ip(answer) for answer in answers):
            log.warning("user source fetch blocked: %s resolves to a non-public address", host)
            raise BlockedUrl(PRIVATE_ADDRESS)
        targets = list(dict.fromkeys(_connect_address(a) for a in answers))
        last_error: Exception | None = None
        for address in targets[:MAX_CONNECT_ATTEMPTS]:
            try:
                stream = self._open(address, port, self._budget(timeout), local_address, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                last_error = e
                continue
            return stream if self._deadline is None else _DeadlineStream(stream, self._deadline, self._clock)
        assert last_error is not None
        raise last_error

    def _open(
        self,
        address: str,
        port: int,
        timeout: float | None,
        local_address: str | None,
        socket_options: Iterable[Any] | None,
    ) -> httpcore.NetworkStream:
        # Connect to the vetted IP literal: no second DNS lookup can happen here.
        if self._connector is not None:
            return self._connector(address, port, timeout)
        return super().connect_tcp(
            address, port, timeout=timeout, local_address=local_address, socket_options=socket_options
        )

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        raise BlockedUrl("Połączenia przez gniazda lokalne są niedozwolone.")


_SSL_LOCK = threading.Lock()
_SSL_CONTEXT: ssl.SSLContext | None = None


def default_ssl_context() -> ssl.SSLContext:
    """Verifying TLS context (certifi CAs), ignoring SSL_CERT_* environment overrides."""
    global _SSL_CONTEXT
    with _SSL_LOCK:
        if _SSL_CONTEXT is None:
            _SSL_CONTEXT = httpx.create_ssl_context(verify=True, trust_env=False)
        return _SSL_CONTEXT


class SafeTransport(httpx.HTTPTransport):
    """httpx transport that connects only through SafeNetworkBackend (HTTP/1.1, no proxies)."""

    def __init__(
        self,
        *,
        resolver: Resolver | None = None,
        connector: Connector | None = None,
        deadline: float | None = None,
        clock: Clock = time.monotonic,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        context = ssl_context or default_ssl_context()
        super().__init__(verify=context, trust_env=False, http1=True, http2=False, retries=0)
        # httpx has no public hook for the network backend, so the stock pool is
        # replaced by one whose every connection passes the address policy.
        self._safe_pool = httpcore.ConnectionPool(
            ssl_context=context,
            max_connections=4,
            max_keepalive_connections=0,
            http1=True,
            http2=False,
            retries=0,
            network_backend=SafeNetworkBackend(resolver, connector=connector, deadline=deadline, clock=clock),
        )
        self._pool.close()
        self._pool = self._safe_pool

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if self._pool is not self._safe_pool:  # fail closed if httpx internals ever change
            raise BlockedUrl("Wewnętrzny błąd zabezpieczeń pobierania; połączenie przerwano.")
        return super().handle_request(request)


# ---------------------------------------------------------------------------
# Response decoding
# ---------------------------------------------------------------------------


_MIME_TYPE = re.compile(r"^[a-z0-9!#$&^_.+-]{1,64}/[a-z0-9!#$&^_.+-]{1,64}$")
_CHARSET_NAME = re.compile(r"^[a-z0-9_.:-]{1,40}$")
_CODING_NAME = re.compile(r"^[a-z0-9_.+-]{1,20}$")


def parse_content_type(value: str | None) -> tuple[str, str | None]:
    """("text/html", "utf-8") from a Content-Type header ("" and None when absent or malformed).

    Only well-formed tokens are kept: these values end up in messages shown to the
    model and the user, so free text from the remote server must not.
    """
    if not value:
        return "", None
    mime, *params = value.split(";")
    charset = None
    for param in params:
        key, _, val = param.partition("=")
        if key.strip().lower() == "charset":
            charset = val.strip().strip("\"'").lower() or None
    mime = mime.strip().lower()
    if not _MIME_TYPE.fullmatch(mime):
        mime = ""
    if charset is not None and not _CHARSET_NAME.fullmatch(charset):
        charset = None
    return mime, charset


# Text codecs that are not character sets of real documents: escape-sequence
# interpreters and oddities a hostile server could name to garble or hide text.
_REFUSED_CODECS = frozenset({"undefined", "unicode-escape", "raw-unicode-escape", "punycode", "idna", "utf-7"})


def text_codec(name: str | None) -> str | None:
    """The codec name for a declared charset when it is a real text encoding, else None.

    A server (or a <meta charset> in a page) may name any Python codec: binary
    transforms such as base64, zlib or rot13 make bytes.decode() raise LookupError,
    "undefined" always raises UnicodeError.
    """
    if not name or len(name) > 40:
        return None
    try:
        info = codecs.lookup(name)
    except Exception:  # LookupError, or ValueError/TypeError for odd names
        return None
    if not getattr(info, "_is_text_encoding", True) or info.name in _REFUSED_CODECS:
        return None
    return info.name


def decode_text(content: bytes, charset: str | None = None, fallback: str = "utf-8") -> str:
    """Text from bytes: BOM, then the declared charset, then `fallback` (never raises)."""
    if content.startswith(codecs.BOM_UTF8):
        return content[len(codecs.BOM_UTF8) :].decode("utf-8", "replace")
    if content.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return content.decode("utf-16", "replace")
    for encoding in (text_codec(charset), text_codec(fallback)):
        if not encoding:
            continue
        try:
            return content.decode(encoding, "replace")
        except (LookupError, UnicodeError, ValueError):
            continue
    return content.decode("utf-8", "replace")


class _BoundedDecoder:
    """Undoes Content-Encoding without ever holding more than `limit` bytes (zip bombs)."""

    def __init__(self, content_encoding: str, limit: int, too_large: str) -> None:
        codings = [c.strip().lower() for c in content_encoding.split(",") if c.strip()]
        codings = [c for c in codings if c != "identity"]
        self._limit = limit
        self._too_large = too_large
        self._out = bytearray()
        self._started = False
        self._raw_fallback = False
        if not codings:
            self._z = None
        elif codings in (["gzip"], ["x-gzip"]):
            self._z = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif codings == ["deflate"]:
            self._z = zlib.decompressobj(zlib.MAX_WBITS)
            self._raw_fallback = True  # some servers send raw deflate without the zlib header
        else:
            # Name the coding only when it looks like one: the header is the server's free text
            shown = ", ".join(c for c in codings if _CODING_NAME.fullmatch(c))[:40] or "nieznane"
            raise FetchError(f"Serwer użył nieobsługiwanego kodowania treści ({shown}).", kind="encoding")

    def feed(self, data: bytes) -> None:
        if self._z is None:
            self._append(data)
            return
        try:
            self._inflate(data)
        except zlib.error:
            if not (self._raw_fallback and not self._started):
                raise FetchError("Serwer przesłał uszkodzoną skompresowaną odpowiedź.", kind="encoding") from None
            self._z = zlib.decompressobj(-zlib.MAX_WBITS)
            self._raw_fallback = False
            try:
                self._inflate(data)
            except zlib.error:
                raise FetchError("Serwer przesłał uszkodzoną skompresowaną odpowiedź.", kind="encoding") from None
        self._started = True

    def _room(self) -> int:
        return max(1, self._limit - len(self._out) + 1)  # 0 would mean "unlimited" to zlib

    def _inflate(self, data: bytes) -> None:
        z = self._z
        assert z is not None
        while data and not z.eof:
            self._append(z.decompress(data, self._room()))
            data = z.unconsumed_tail
        while not z.eof:  # output zlib still holds, e.g. the rest of a long back-reference
            chunk = z.decompress(b"", self._room())
            if not chunk:
                break
            self._append(chunk)

    def _append(self, chunk: bytes) -> None:
        if chunk:
            self._out += chunk
            if len(self._out) > self._limit:
                raise FetchError(self._too_large, kind="too_large")

    def finish(self) -> bytes:
        if self._z is not None and not self._z.eof:
            self._append(self._z.flush())
        return bytes(self._out)


# ---------------------------------------------------------------------------
# The client
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FetchResult:
    url: str  # final URL, after redirects
    status_code: int
    content_type: str  # lowercased MIME type without parameters ("" when absent)
    charset: str | None
    content: bytes  # decoded body; empty for error statuses (>= 400)
    redirects: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300

    def text(self, fallback: str = "utf-8") -> str:
        return decode_text(self.content, self.charset, fallback)


class SafeHttpClient:
    """One-shot SSRF-safe GETs. Thread-safe: every fetch builds its own connection pool."""

    def __init__(
        self,
        *,
        resolver: Resolver | None = None,
        transport: httpx.BaseTransport | None = None,
        connector: Connector | None = None,
        clock: Clock = time.monotonic,
        connect_timeout: float = CONNECT_TIMEOUT,
        read_timeout: float = READ_TIMEOUT,
        deadline: float = DEADLINE,
        max_bytes: int = MAX_BYTES,
        max_redirects: int = MAX_REDIRECTS,
        user_agent: str = USER_AGENT,
    ) -> None:
        # A custom `transport` (tests) replaces the network layer, and with it the
        # connect-time policy; production code passes none.
        self._transport = transport
        self._resolver = resolver
        self._connector = connector
        self._clock = clock
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.deadline = deadline
        self.max_bytes = max_bytes
        self.max_redirects = max_redirects
        self.user_agent = user_agent

    @property
    def timeout_message(self) -> str:
        return f"Serwer nie odpowiedział w wymaganym czasie (limit {self.deadline:g} s)."

    @property
    def too_large_message(self) -> str:
        size = self.max_bytes / (1024 * 1024)
        return f"Odpowiedź serwera jest większa niż {size:g} MB."

    def get(
        self,
        url: str,
        *,
        auth: tuple[str, str] | None = None,
        accept: str = "*/*",
    ) -> FetchResult:
        """GET `url` under the SSRF policy. Raises FetchError (Polish message)."""
        deadline = self._clock() + self.deadline
        current = check_url(url)
        if auth is not None:
            problem = auth_header_problem(auth[0]) or secret_problem(auth[1])
            if problem:
                raise FetchError(problem, kind="blocked")
        first_origin = origin_of(current)
        send_auth = auth is not None
        redirects: list[str] = []
        transport, owned = self._transport_for(deadline)
        try:
            for hop in range(self.max_redirects + 1):
                response = self._send(transport, current, auth if send_auth else None, accept, deadline)
                try:
                    location = response.headers.get("location")
                    if response.status_code in REDIRECT_STATUSES and location:
                        if hop >= self.max_redirects:
                            raise FetchError(
                                f"Za dużo przekierowań (maks. {self.max_redirects}).", kind="redirect"
                            )
                        current = self._redirect_target(current, location)
                        if origin_of(current) != first_origin:
                            send_auth = False  # the secret never follows a redirect to another origin
                        redirects.append(str(current))
                        continue
                    content = self._read_body(response, deadline) if response.status_code < 400 else b""
                    mime, charset = parse_content_type(response.headers.get("content-type"))
                    return FetchResult(
                        url=str(current),
                        status_code=response.status_code,
                        content_type=mime,
                        charset=charset,
                        content=content,
                        redirects=tuple(redirects),
                    )
                finally:
                    response.close()
            raise FetchError(f"Za dużo przekierowań (maks. {self.max_redirects}).", kind="redirect")
        finally:
            if owned:
                transport.close()

    def _transport_for(self, deadline: float) -> tuple[httpx.BaseTransport, bool]:
        if self._transport is not None:
            return self._transport, False
        transport = SafeTransport(
            resolver=self._resolver, connector=self._connector, deadline=deadline, clock=self._clock
        )
        return transport, True

    @staticmethod
    def _redirect_target(current: httpx.URL, location: str) -> httpx.URL:
        try:
            target = current.join(location.strip()).copy_with(fragment=None)
        except (httpx.InvalidURL, ValueError, UnicodeError):
            raise FetchError("Serwer przekierował na niepoprawny adres.", kind="redirect") from None
        try:
            return check_url(str(target))
        except BlockedUrl as e:
            raise BlockedUrl(f"Serwer przekierował na niedozwolony adres. {e.message}") from None

    def _send(
        self,
        transport: httpx.BaseTransport,
        url: httpx.URL,
        auth: tuple[str, str] | None,
        accept: str,
        deadline: float,
    ) -> httpx.Response:
        left = deadline - self._clock()
        if left <= 0:
            raise FetchError(self.timeout_message, kind="timeout")
        headers = {
            "User-Agent": self.user_agent,
            "Accept": accept,
            "Accept-Encoding": "gzip, deflate",
            "Accept-Language": "pl,en;q=0.8",
        }
        if auth is not None:
            headers[auth[0]] = auth[1]
        timeouts = {
            "connect": min(self.connect_timeout, left),
            "read": min(self.read_timeout, left),
            "write": min(self.read_timeout, left),
            "pool": min(self.connect_timeout, left),
        }
        # No httpx.Client on purpose: no cookie jar, no env proxies, no auth or
        # redirect logic of its own. Each request carries only these headers.
        request = httpx.Request("GET", url, headers=headers, extensions={"timeout": timeouts})
        host = url.host
        try:
            response = transport.handle_request(request)
        except FetchError:
            raise
        except httpx.TimeoutException:
            raise FetchError(self.timeout_message, kind="timeout") from None
        except httpx.HTTPError as e:
            if "CERTIFICATE_VERIFY_FAILED" in str(e) or "certificate" in str(e).lower():
                raise FetchError(f"Certyfikat TLS serwera {host} jest nieprawidłowy.", kind="tls") from None
            raise FetchError(f"Nie udało się połączyć z serwerem {host} ({type(e).__name__}).") from None
        response.request = request
        return response

    def _read_body(self, response: httpx.Response, deadline: float) -> bytes:
        declared = response.headers.get("content-length", "").strip()
        if declared.isdigit() and int(declared) > self.max_bytes:
            raise FetchError(self.too_large_message, kind="too_large")
        try:
            # Only in-memory responses (mock transports) arrive already read and decoded;
            # network responses are always streamed below.
            preloaded = response.content
        except httpx.ResponseNotRead:
            preloaded = None
        if preloaded is not None:
            if len(preloaded) > self.max_bytes:
                raise FetchError(self.too_large_message, kind="too_large")
            return preloaded
        decoder = _BoundedDecoder(response.headers.get("content-encoding", ""), self.max_bytes, self.too_large_message)
        received = 0
        try:
            for chunk in response.iter_raw():
                received += len(chunk)
                if received > self.max_bytes:
                    raise FetchError(self.too_large_message, kind="too_large")
                decoder.feed(chunk)
                if self._clock() > deadline:
                    raise FetchError(self.timeout_message, kind="timeout")
        except httpx.TimeoutException:
            raise FetchError(self.timeout_message, kind="timeout") from None
        except httpx.HTTPError as e:
            raise FetchError(f"Połączenie zerwane podczas pobierania ({type(e).__name__}).") from None
        return decoder.finish()


__all__ = [
    "BlockedUrl",
    "FetchError",
    "FetchResult",
    "SafeHttpClient",
    "SafeNetworkBackend",
    "SafeTransport",
    "auth_header_problem",
    "check_url",
    "decode_text",
    "is_public_ip",
    "origin_of",
    "origin_text",
    "parse_content_type",
    "secret_problem",
    "system_resolver",
    "text_codec",
]
