"""SSRF-hardened HTTP client for auditing third-party websites.

Protections:
  * Only http/https, only ports 80/443, no credentials in URLs.
  * Hostnames are resolved and EVERY resolved address must be public
    (blocks loopback, private, link-local incl. 169.254.169.254 metadata,
    CGNAT, multicast, reserved, IPv6 ULA, IPv4-mapped tricks).
  * The address actually connected to is re-checked at socket level
    (defeats DNS rebinding between the check and the connection).
  * Redirects are followed manually; every hop is validated again.
  * Environment proxies are ignored; response bodies are size-capped;
    strict timeouts.
"""
from __future__ import annotations

import ipaddress
import socket
import time
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

BLOCKED_HOSTNAMES = {"localhost", "metadata.google.internal", "metadata", "instance-data"}
BLOCKED_SUFFIXES = (".localhost", ".internal", ".local", ".localdomain", ".home.arpa", ".lan", ".corp")
ALLOWED_PORTS = {None, 80, 443}
MAX_REDIRECTS = 5
DEFAULT_MAX_BYTES = 2_500_000
CONNECT_TIMEOUT = 6
READ_TIMEOUT = 12

# Toggled only by the test suite (Config.ALLOW_PRIVATE_NETWORK).
_allow_private = False


def set_allow_private(value: bool) -> None:
    global _allow_private
    _allow_private = bool(value)


class BlockedURL(Exception):
    """URL rejected by SSRF policy."""


def ip_is_public(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
            or ip.is_reserved or ip.is_unspecified or not ip.is_global):
        return False
    return True


def _check_ip(ip_str: str) -> None:
    if _allow_private:
        return
    if not ip_is_public(ip_str):
        raise BlockedURL(f"Address {ip_str} is not a public internet address")


def validate_url(url: str) -> str:
    """Validate scheme/host/port and resolve DNS. Returns the normalized URL."""
    if not isinstance(url, str) or len(url) > 2048:
        raise BlockedURL("Invalid URL")
    url = url.strip()
    if "://" not in url:
        url = "https://" + url
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise BlockedURL(f"Scheme '{parts.scheme}' is not allowed")
    if parts.username or parts.password:
        raise BlockedURL("Credentials in URLs are not allowed")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise BlockedURL("Missing host")
    try:
        port = parts.port
    except ValueError:
        raise BlockedURL("Invalid port")
    if port not in ALLOWED_PORTS and not _allow_private:
        raise BlockedURL(f"Port {port} is not allowed")
    if not _allow_private and (host in BLOCKED_HOSTNAMES or host.endswith(BLOCKED_SUFFIXES)):
        raise BlockedURL(f"Host '{host}' is not allowed")
    # IP literal (including decimal/octal forms that getaddrinfo would normalize)
    try:
        infos = socket.getaddrinfo(host, port or (443 if parts.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise DNSError(host, exc) from exc
    if not infos:
        raise DNSError(host, None)
    for info in infos:
        _check_ip(info[4][0])
    return url


class DNSError(Exception):
    def __init__(self, host, exc):
        self.host = host
        self.exc = exc
        code = getattr(exc, "errno", None)
        # EAI_NONAME (-2) / EAI_NODATA (-5): the name does not exist → likely expired/unregistered.
        # EAI_AGAIN (-3): temporary resolver failure.
        self.permanent = code in (socket.EAI_NONAME, getattr(socket, "EAI_NODATA", -5))
        super().__init__(f"DNS lookup failed for {host}: {exc}")


# ---------- socket-level guard (anti DNS-rebinding) -----------------------
class _GuardMixin:
    def _new_conn(self):  # type: ignore[override]
        sock = super()._new_conn()
        try:
            peer = sock.getpeername()[0]
            _check_ip(peer)
        except BlockedURL:
            sock.close()
            raise
        return sock


class GuardedHTTPConnection(_GuardMixin, HTTPConnection):
    pass


class GuardedHTTPSConnection(_GuardMixin, HTTPSConnection):
    pass


class GuardedHTTPPool(HTTPConnectionPool):
    ConnectionCls = GuardedHTTPConnection


class GuardedHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = GuardedHTTPSConnection


class GuardedAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": GuardedHTTPPool, "https": GuardedHTTPSPool}


def make_session(user_agent: str) -> requests.Session:
    s = requests.Session()
    s.trust_env = False                      # ignore HTTP(S)_PROXY etc.
    # Redirects are followed manually in fetch() (allow_redirects=False), each hop re-validated.
    adapter = GuardedAdapter(max_retries=0, pool_connections=4, pool_maxsize=4)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    s.headers.update({
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
        "Accept-Language": "en-US,en;q=0.8",
    })
    return s


# ---------- fetch ---------------------------------------------------------
@dataclass
class FetchResult:
    url: str
    final_url: str | None = None
    status: int | None = None
    headers: dict = field(default_factory=dict)
    body: bytes = b""
    elapsed_ms: int | None = None
    redirects: list = field(default_factory=list)
    error_kind: str | None = None     # blocked|dns_permanent|dns_temporary|timeout|connection|tls|too_large|too_many_redirects
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error_kind is None and self.status is not None and 200 <= self.status < 300

    @property
    def is_temporary_failure(self) -> bool:
        if self.error_kind in ("timeout", "connection", "dns_temporary"):
            return True
        return self.status is not None and (self.status >= 500 or self.status == 429)

    @property
    def content_type(self) -> str:
        return (self.headers.get("content-type") or "").lower()

    def text(self) -> str:
        enc = "utf-8"
        ct = self.content_type
        if "charset=" in ct:
            enc = ct.split("charset=", 1)[1].split(";")[0].strip() or "utf-8"
        try:
            return self.body.decode(enc, errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")


def fetch(session: requests.Session, url: str, method: str = "GET", max_bytes: int = DEFAULT_MAX_BYTES) -> FetchResult:
    result = FetchResult(url=url)
    current = url
    started = time.monotonic()
    for _hop in range(MAX_REDIRECTS + 1):
        try:
            current = validate_url(current)
        except BlockedURL as exc:
            result.error_kind, result.error = "blocked", str(exc)
            return result
        except DNSError as exc:
            result.error_kind = "dns_permanent" if exc.permanent else "dns_temporary"
            result.error = str(exc)
            return result
        try:
            resp = session.request(method, current, allow_redirects=False, stream=True,
                                   timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
        except BlockedURL as exc:
            result.error_kind, result.error = "blocked", str(exc)
            return result
        except requests.exceptions.SSLError as exc:
            result.error_kind, result.error = "tls", _short(exc)
            return result
        except requests.exceptions.Timeout as exc:
            result.error_kind, result.error = "timeout", _short(exc)
            return result
        except requests.exceptions.ConnectionError as exc:
            # urllib3 wraps our BlockedURL inside connection errors
            if "not a public internet address" in str(exc):
                result.error_kind = "blocked"
            else:
                result.error_kind = "connection"
            result.error = _short(exc)
            return result
        except requests.exceptions.RequestException as exc:
            result.error_kind, result.error = "connection", _short(exc)
            return result

        if resp.is_redirect or resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("location")
            resp.close()
            if not location:
                break
            nxt = urljoin(current, location)
            result.redirects.append({"from": current, "to": nxt, "status": resp.status_code})
            current = nxt
            if resp.status_code == 303:
                method = "GET"
            continue

        result.status = resp.status_code
        result.headers = {k.lower(): v for k, v in resp.headers.items()}
        result.final_url = current
        if method != "HEAD":
            chunks, total = [], 0
            try:
                for chunk in resp.iter_content(65536):
                    total += len(chunk)
                    if total > max_bytes:
                        result.error_kind, result.error = "too_large", f"Response larger than {max_bytes} bytes (truncated)"
                        break
                    chunks.append(chunk)
            except requests.exceptions.RequestException as exc:
                result.error_kind, result.error = "connection", _short(exc)
            result.body = b"".join(chunks)
            if result.error_kind == "too_large":
                result.error_kind = None  # truncated body is still usable; keep note in error
        resp.close()
        result.elapsed_ms = int((time.monotonic() - started) * 1000)
        return result
    result.error_kind, result.error = "too_many_redirects", f"More than {MAX_REDIRECTS} redirects"
    return result


def _short(exc: Exception) -> str:
    return str(exc)[:300]
