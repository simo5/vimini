# Vimini Agent Package
# Controlled web query helper using Python's requests module with SSRF,
# domain filtering, redirect revalidation, timeout, and size guardrails.
from dataclasses import dataclass, field
import ipaddress
import logging
import socket
import time
import unicodedata
import urllib.parse

logger = logging.getLogger("vimini_agent")

ALLOWED_METHODS = ("GET", "HEAD")
REDIRECT_STATUS_CODES = (301, 302, 303, 307, 308)

DEFAULT_CONNECT_TIMEOUT = 10
DEFAULT_WEB_FETCH_TIMEOUT = 30
MIN_WEB_FETCH_TIMEOUT = 1
MAX_WEB_FETCH_TIMEOUT = 120

DEFAULT_WEB_FETCH_MAX_BYTES = 262144  # 256 KB
MIN_WEB_FETCH_MAX_BYTES = 1024  # 1 KB
MAX_WEB_FETCH_MAX_BYTES = 2097152  # 2 MB

DEFAULT_WEB_FETCH_ALLOW_HTTP = False

MAX_REDIRECTS = 5
MAX_URL_LENGTH = 2048
MAX_ACCEPT_HEADER_LENGTH = 256
STREAM_CHUNK_SIZE = 8192

USER_AGENT = "Vimini-Agent/1.0"

SAFE_RESPONSE_HEADERS = (
    "content-type",
    "content-length",
    "location",
    "last-modified",
    "etag",
    "cache-control",
)

_TEXT_APPLICATION_TYPES = frozenset(
    {
        "application/json",
        "application/xml",
        "application/xhtml+xml",
        "application/javascript",
        "application/ecmascript",
        "application/x-javascript",
        "application/yaml",
        "application/x-yaml",
        "application/toml",
        "application/x-www-form-urlencoded",
        "application/graphql",
        "application/ld+json",
        "application/rss+xml",
        "application/atom+xml",
        "application/problem+json",
        "application/problem+xml",
        "application/sql",
    }
)

_BINARY_MEDIA_PREFIXES = (
    "image/",
    "audio/",
    "video/",
    "font/",
)

_BINARY_APPLICATION_TYPES = frozenset(
    {
        "application/octet-stream",
        "application/pdf",
        "application/zip",
        "application/gzip",
        "application/x-gzip",
        "application/x-tar",
        "application/x-bzip2",
        "application/x-xz",
        "application/x-7z-compressed",
        "application/x-rar-compressed",
        "application/wasm",
        "application/java-archive",
        "application/msword",
        "application/vnd.ms-excel",
        "application/vnd.ms-powerpoint",
        "application/x-executable",
        "application/x-sharedlib",
        "application/x-elf",
        "application/x-mach-binary",
        "application/x-dosexec",
    }
)


class WebFetchError(Exception):
    """Raised when a web fetch request is rejected or fails."""


@dataclass
class WebFetchResult:
    url: str
    method: str
    status_code: int
    reason: str = ""
    content_type: str = ""
    headers: dict = field(default_factory=dict)
    body: str = ""
    bytes_read: int = 0
    truncated: bool = False
    is_binary: bool = False
    redirects: int = 0
    max_bytes: int = DEFAULT_WEB_FETCH_MAX_BYTES


def _has_control_chars(text):
    for ch in text:
        code = ord(ch)
        if code < 0x20 or code == 0x7F:
            return True
        if unicodedata.category(ch)[0] == "C":
            return True
    return False


def parse_domain_patterns(raw):
    """
    Parses a domain pattern list from None, a list/tuple of strings,
    or a comma/whitespace-separated string.
    Returns a deduplicated list of normalized lowercase patterns.
    """
    if raw is None:
        return []
    items = []
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return []
        for part in stripped.replace(",", " ").split():
            items.append(part)
    elif isinstance(raw, (list, tuple, set)):
        for entry in raw:
            if not isinstance(entry, str):
                raise WebFetchError(
                    f"Domain pattern entries must be strings, got {type(entry).__name__}."
                )
            for part in entry.replace(",", " ").split():
                items.append(part)
    else:
        raise WebFetchError(
            f"Domain patterns must be a list of strings or a string, got {type(raw).__name__}."
        )

    normalized = []
    seen = set()
    for item in items:
        pat = item.strip().lower().rstrip(".")
        if not pat:
            continue
        if _has_control_chars(pat) or any(c.isspace() for c in pat):
            raise WebFetchError(f"Invalid domain pattern: {item!r}")
        if pat not in seen:
            seen.add(pat)
            normalized.append(pat)
    return normalized


def domain_matches_pattern(hostname, pattern):
    """
    Returns True if `hostname` matches `pattern`.
    Supports exact hostname match (e.g. 'docs.python.org') or wildcard
    subdomain suffix (e.g. '*.readthedocs.io', matching 'foo.readthedocs.io'
    and 'a.b.readthedocs.io', but not 'notreadthedocs.io' or bare 'readthedocs.io').
    """
    host = (hostname or "").strip().lower().rstrip(".")
    pat = (pattern or "").strip().lower().rstrip(".")
    if not host or not pat:
        return False
    if pat.startswith("*."):
        suffix = pat[2:]
        if not suffix or "*" in suffix:
            return False
        return host.endswith("." + suffix) and len(host) > len(suffix) + 1
    if "*" in pat:
        return False
    return host == pat


def validate_domain_policy(hostname, allowed_domains=None, blocked_domains=None):
    """
    Validates `hostname` against optional `blocked_domains` (denylist, checked first)
    and `allowed_domains` (allowlist). Raises WebFetchError if disallowed.
    """
    host = (hostname or "").strip().lower().rstrip(".")
    if not host:
        raise WebFetchError("URL must include a valid hostname.")

    blocked = parse_domain_patterns(blocked_domains)
    for pat in blocked:
        if domain_matches_pattern(host, pat):
            raise WebFetchError(
                f"Domain '{host}' is blocked by configuration (matched '{pat}')."
            )

    allowed = parse_domain_patterns(allowed_domains)
    if allowed:
        if not any(domain_matches_pattern(host, pat) for pat in allowed):
            raise WebFetchError(
                f"Domain '{host}' is not permitted by the configured allowed domains."
            )


def is_ip_allowed(ip_str):
    """
    Returns True only if `ip_str` is a globally routable public IP address.
    Rejects loopback, private (RFC1918 / ULA), link-local (including cloud
    metadata 169.254.169.254), multicast, reserved, unspecified, CGNAT,
    scoped IPv6 zone IDs, and IPv4-mapped / 6to4 / Teredo embeddings of
    non-global addresses.
    """
    if not isinstance(ip_str, str) or not ip_str or "%" in ip_str:
        return False
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False

    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_ip_allowed(str(ip.ipv4_mapped))
        if ip.sixtofour is not None and not is_ip_allowed(str(ip.sixtofour)):
            return False
        if ip.teredo is not None:
            server_ip, client_ip = ip.teredo
            if not is_ip_allowed(str(server_ip)) or not is_ip_allowed(str(client_ip)):
                return False

    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    ):
        return False
    return True


def validate_method(method):
    """Validates HTTP method against ALLOWED_METHODS ('GET', 'HEAD')."""
    if method is None or str(method).strip() == "":
        return "GET"
    if not isinstance(method, str):
        raise WebFetchError("HTTP method must be a string.")
    norm = method.strip().upper()
    if norm not in ALLOWED_METHODS:
        allowed = ", ".join(ALLOWED_METHODS)
        raise WebFetchError(
            f"HTTP method '{norm}' is not allowed. Permitted methods: {allowed}."
        )
    return norm


def validate_accept_header(accept):
    """Validates optional Accept header value."""
    if accept is None:
        return None
    if not isinstance(accept, str):
        raise WebFetchError("Accept header must be a string.")
    if _has_control_chars(accept):
        raise WebFetchError(
            "Accept header must not contain newlines or control characters."
        )
    stripped = accept.strip()
    if not stripped:
        return None
    if len(stripped) > MAX_ACCEPT_HEADER_LENGTH:
        raise WebFetchError(
            f"Accept header exceeds maximum length of {MAX_ACCEPT_HEADER_LENGTH} characters."
        )
    return stripped


def validate_url(url, allow_http=False):
    """
    Parses and validates a URL for safe web fetching.
    Returns (normalized_url, scheme, hostname, port).
    Raises WebFetchError on invalid/disallowed URLs.
    """
    if not isinstance(url, str) or not url:
        raise WebFetchError("URL must be a non-empty string.")
    if _has_control_chars(url):
        raise WebFetchError("URL must not contain newlines or control characters.")

    stripped = url.strip(" ")
    if not stripped:
        raise WebFetchError("URL must be a non-empty string.")
    if len(stripped) > MAX_URL_LENGTH:
        raise WebFetchError(
            f"URL exceeds maximum allowed length of {MAX_URL_LENGTH} characters."
        )
    if any(ch.isspace() for ch in stripped):
        raise WebFetchError("URL must not contain whitespace characters.")

    parsed = urllib.parse.urlparse(stripped)
    scheme = (parsed.scheme or "").lower()
    if scheme == "http" and not allow_http:
        raise WebFetchError(
            "HTTP URLs are disabled by configuration; only HTTPS URLs are allowed."
        )
    if scheme not in ("https", "http"):
        allowed = "https, http" if allow_http else "https"
        raise WebFetchError(
            f"Unsupported URL scheme '{scheme or '(none)'}'. Allowed scheme(s): {allowed}."
        )

    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in (parsed.netloc or "")
    ):
        raise WebFetchError("URLs with embedded credentials are not allowed.")

    raw_host = parsed.hostname
    if not raw_host:
        raise WebFetchError("URL must include a valid hostname.")

    if "%" in raw_host:
        raise WebFetchError("Scoped IPv6 zone identifiers are not allowed.")

    hostname = raw_host.strip().lower().rstrip(".")
    if not hostname or any(ch.isspace() for ch in hostname):
        raise WebFetchError("URL contains an invalid hostname.")

    if hostname == "localhost" or hostname.endswith(".localhost"):
        raise WebFetchError(f"Blocked local hostname '{hostname}'.")

    # If the host is an IP literal, validate SSRF rules immediately without DNS.
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        if not is_ip_allowed(hostname):
            raise WebFetchError(f"Blocked non-public IP address '{hostname}'.")

    try:
        port = parsed.port
    except ValueError as e:
        raise WebFetchError(f"Invalid port in URL: {e}") from e

    if port is None:
        port = 443 if scheme == "https" else 80
    elif port < 1 or port > 65535:
        raise WebFetchError(f"Invalid port number: {port}")

    return stripped, scheme, hostname, port


def prevalidate_fetch_request(
    url,
    method="GET",
    accept=None,
    allow_http=False,
    allowed_domains=None,
    blocked_domains=None,
):
    """
    Validates URL, method, Accept header, IP-literal SSRF, and domain policy
    without performing DNS resolution or network I/O.
    Returns (normalized_url, normalized_method, normalized_accept, scheme, hostname, port).
    """
    norm_method = validate_method(method)
    norm_accept = validate_accept_header(accept)
    norm_url, scheme, hostname, port = validate_url(url, allow_http=allow_http)
    validate_domain_policy(
        hostname,
        allowed_domains=allowed_domains,
        blocked_domains=blocked_domains,
    )
    return norm_url, norm_method, norm_accept, scheme, hostname, port


def resolve_and_validate_host(hostname, port):
    """
    Resolves `hostname` via socket.getaddrinfo and verifies that EVERY resolved
    IP address is globally routable (fail-closed against SSRF / split-horizon).
    Returns a non-empty list of validated IP address strings.
    """
    if not hostname:
        raise WebFetchError("Hostname cannot be empty.")

    if "%" in hostname:
        raise WebFetchError("Scoped IPv6 zone identifiers are not allowed.")

    # Direct IP literal
    try:
        ip_obj = ipaddress.ip_address(hostname)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        ip_str = str(ip_obj)
        if not is_ip_allowed(ip_str):
            raise WebFetchError(f"Blocked non-public IP address '{ip_str}'.")
        return [ip_str]

    try:
        addrinfos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise WebFetchError(f"Failed to resolve host '{hostname}': {e}") from e
    except OSError as e:
        raise WebFetchError(f"DNS lookup error for host '{hostname}': {e}") from e

    if not addrinfos:
        raise WebFetchError(f"No IP addresses resolved for host '{hostname}'.")

    validated_ips = []
    seen = set()
    for info in addrinfos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = str(sockaddr[0])
        if not is_ip_allowed(ip_str):
            raise WebFetchError(
                f"Blocked non-public IP address '{ip_str}' resolved for host '{hostname}'."
            )
        if ip_str not in seen:
            seen.add(ip_str)
            validated_ips.append(ip_str)

    if not validated_ips:
        raise WebFetchError(f"No valid public IP addresses resolved for '{hostname}'.")

    return validated_ips


def _import_requests():
    try:
        import requests

        return requests
    except ImportError as e:
        raise WebFetchError(
            "The Python 'requests' module is required for fetch_url but is not installed. "
            "Install it with: pip install requests"
        ) from e


def _build_pinned_adapter(requests_mod, pinned_ip):
    """
    Creates a requests HTTPAdapter whose urllib3 connections connect directly
    to `pinned_ip` while preserving the original hostname on `self.host` for
    HTTP `Host` header, TLS SNI, and certificate hostname verification.
    Prevents DNS rebinding between SSRF validation and TCP connect.
    """
    from urllib3.connection import HTTPConnection, HTTPSConnection
    from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

    class _PinnedHTTPConnection(HTTPConnection):
        def _new_conn(self):
            orig_dns_host = self._dns_host
            self._dns_host = pinned_ip
            try:
                return super()._new_conn()
            finally:
                self._dns_host = orig_dns_host

    class _PinnedHTTPSConnection(HTTPSConnection):
        def _new_conn(self):
            orig_dns_host = self._dns_host
            self._dns_host = pinned_ip
            try:
                return super()._new_conn()
            finally:
                self._dns_host = orig_dns_host

    class _PinnedHTTPConnectionPool(HTTPConnectionPool):
        ConnectionCls = _PinnedHTTPConnection

    class _PinnedHTTPSConnectionPool(HTTPSConnectionPool):
        ConnectionCls = _PinnedHTTPSConnection

    class _PinnedIPAdapter(requests_mod.adapters.HTTPAdapter):
        def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
            super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)
            self.poolmanager.pool_classes_by_scheme = {
                "http": _PinnedHTTPConnectionPool,
                "https": _PinnedHTTPSConnectionPool,
            }

    return _PinnedIPAdapter(max_retries=0)


def _extract_media_type(content_type):
    if not content_type:
        return ""
    return str(content_type).split(";", 1)[0].strip().lower()


def is_binary_content_type(content_type):
    """
    Returns True if Content-Type indicates a non-text binary payload that should
    not be dumped into the model context.
    """
    media_type = _extract_media_type(content_type)
    if not media_type:
        return False
    if media_type.startswith("text/"):
        return False
    if media_type in _TEXT_APPLICATION_TYPES:
        return False
    if media_type.endswith("+json") or media_type.endswith("+xml"):
        return False
    if any(media_type.startswith(prefix) for prefix in _BINARY_MEDIA_PREFIXES):
        return True
    if media_type in _BINARY_APPLICATION_TYPES:
        return True
    if media_type.startswith("application/vnd.") or media_type.startswith(
        "application/x-"
    ):
        return True
    return False


def looks_like_binary_bytes(data):
    """Heuristic binary payload check on raw response bytes."""
    if not data:
        return False
    sample = data[:4096]
    if b"\x00" in sample:
        return True
    # Count non-text control bytes (excluding tab, LF, CR, FF)
    non_text = sum(1 for b in sample if b < 0x20 and b not in (0x09, 0x0A, 0x0D, 0x0C))
    return (non_text / len(sample)) > 0.30


def _select_safe_headers(raw_headers):
    selected = {}
    if not raw_headers:
        return selected
    for key, val in raw_headers.items():
        key_lower = str(key).lower()
        if key_lower in SAFE_RESPONSE_HEADERS:
            selected[key_lower] = str(val)
    return selected


def fetch_url(
    url,
    method="GET",
    accept=None,
    include_headers=False,
    timeout=DEFAULT_WEB_FETCH_TIMEOUT,
    max_bytes=DEFAULT_WEB_FETCH_MAX_BYTES,
    allow_http=DEFAULT_WEB_FETCH_ALLOW_HTTP,
    allowed_domains=None,
    blocked_domains=None,
    max_redirects=MAX_REDIRECTS,
):
    """
    Performs a controlled HTTP(S) query using Python's `requests` module with:
    - URL, scheme, and header validation
    - Domain denylist/allowlist enforcement
    - DNS resolution + SSRF IP validation on every redirect hop
    - Pinned-IP connection adapter (anti-DNS-rebinding)
    - Isolated requests.Session (trust_env=False, verify=True, allow_redirects=False)
    - Connect/read/total timeouts and streaming byte cap
    - Binary payload detection

    Returns a WebFetchResult. Raises WebFetchError on policy violation or network failure.
    """
    try:
        timeout_val = float(timeout)
    except (TypeError, ValueError):
        timeout_val = float(DEFAULT_WEB_FETCH_TIMEOUT)
    timeout_val = max(
        float(MIN_WEB_FETCH_TIMEOUT), min(float(MAX_WEB_FETCH_TIMEOUT), timeout_val)
    )

    try:
        max_bytes_val = int(max_bytes)
    except (TypeError, ValueError):
        max_bytes_val = DEFAULT_WEB_FETCH_MAX_BYTES
    max_bytes_val = max(
        MIN_WEB_FETCH_MAX_BYTES, min(MAX_WEB_FETCH_MAX_BYTES, max_bytes_val)
    )

    current_url, current_method, norm_accept, _scheme, hostname, port = (
        prevalidate_fetch_request(
            url=url,
            method=method,
            accept=accept,
            allow_http=allow_http,
            allowed_domains=allowed_domains,
            blocked_domains=blocked_domains,
        )
    )

    requests_mod = _import_requests()
    deadline = time.monotonic() + timeout_val
    redirects = 0

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WebFetchError(
                f"Web fetch timed out after {int(timeout_val)} seconds."
            )

        resolved_ips = resolve_and_validate_host(hostname, port)
        pinned_ip = resolved_ips[0]

        connect_timeout = min(float(DEFAULT_CONNECT_TIMEOUT), remaining)
        read_timeout = remaining

        req_headers = {
            "User-Agent": USER_AGENT,
            "Accept-Encoding": "gzip, deflate",
        }
        if norm_accept:
            req_headers["Accept"] = norm_accept

        session = requests_mod.Session()
        session.trust_env = False
        session.cookies.clear()
        adapter = _build_pinned_adapter(requests_mod, pinned_ip)
        session.mount("https://", adapter)
        session.mount("http://", adapter)

        resp = None
        try:
            try:
                resp = session.request(
                    method=current_method,
                    url=current_url,
                    headers=req_headers,
                    allow_redirects=False,
                    stream=True,
                    verify=True,
                    timeout=(connect_timeout, read_timeout),
                )
            except requests_mod.exceptions.Timeout as e:
                raise WebFetchError(
                    f"Request timed out after {int(timeout_val)} seconds: {e}"
                ) from e
            except requests_mod.exceptions.SSLError as e:
                raise WebFetchError(f"TLS/SSL verification failed: {e}") from e
            except requests_mod.exceptions.RequestException as e:
                raise WebFetchError(f"HTTP request failed: {e}") from e

            status_code = int(resp.status_code)
            reason = str(getattr(resp, "reason", "") or "")
            raw_headers = getattr(resp, "headers", None) or {}
            safe_headers = _select_safe_headers(raw_headers)
            content_type = safe_headers.get("content-type", "")

            if status_code in REDIRECT_STATUS_CODES and "location" in safe_headers:
                location = safe_headers["location"]
                if not location or _has_control_chars(location):
                    raise WebFetchError(
                        "Redirect response contained an invalid Location header."
                    )
                if redirects >= max_redirects:
                    raise WebFetchError(
                        f"Exceeded maximum number of redirects ({max_redirects})."
                    )
                next_url = urllib.parse.urljoin(current_url, location.strip())
                next_url, _next_scheme, hostname, port = validate_url(
                    next_url, allow_http=allow_http
                )
                validate_domain_policy(
                    hostname,
                    allowed_domains=allowed_domains,
                    blocked_domains=blocked_domains,
                )
                current_url = next_url
                if status_code == 303 and current_method != "HEAD":
                    current_method = "GET"
                redirects += 1
                continue

            if current_method == "HEAD":
                return WebFetchResult(
                    url=current_url,
                    method=current_method,
                    status_code=status_code,
                    reason=reason,
                    content_type=content_type,
                    headers=safe_headers,
                    body="",
                    bytes_read=0,
                    truncated=False,
                    is_binary=is_binary_content_type(content_type),
                    redirects=redirects,
                    max_bytes=max_bytes_val,
                )

            if is_binary_content_type(content_type):
                return WebFetchResult(
                    url=current_url,
                    method=current_method,
                    status_code=status_code,
                    reason=reason,
                    content_type=content_type,
                    headers=safe_headers,
                    body="",
                    bytes_read=0,
                    truncated=False,
                    is_binary=True,
                    redirects=redirects,
                    max_bytes=max_bytes_val,
                )

            chunks = []
            bytes_read = 0
            truncated = False
            try:
                for chunk in resp.iter_content(chunk_size=STREAM_CHUNK_SIZE):
                    if not chunk:
                        continue
                    if time.monotonic() > deadline:
                        raise WebFetchError(
                            f"Request timed out while reading response body after {int(timeout_val)} seconds."
                        )
                    remaining_cap = max_bytes_val - bytes_read
                    if len(chunk) > remaining_cap:
                        if remaining_cap > 0:
                            chunks.append(chunk[:remaining_cap])
                            bytes_read += remaining_cap
                        truncated = True
                        break
                    chunks.append(chunk)
                    bytes_read += len(chunk)
            except requests_mod.exceptions.Timeout as e:
                raise WebFetchError(
                    f"Request timed out while reading response body: {e}"
                ) from e
            except requests_mod.exceptions.RequestException as e:
                raise WebFetchError(f"Error reading response body: {e}") from e

            raw_bytes = b"".join(chunks)
            if looks_like_binary_bytes(raw_bytes):
                return WebFetchResult(
                    url=current_url,
                    method=current_method,
                    status_code=status_code,
                    reason=reason,
                    content_type=content_type,
                    headers=safe_headers,
                    body="",
                    bytes_read=bytes_read,
                    truncated=truncated,
                    is_binary=True,
                    redirects=redirects,
                    max_bytes=max_bytes_val,
                )

            encoding = getattr(resp, "encoding", None) or "utf-8"
            try:
                body_text = raw_bytes.decode(encoding, errors="replace")
            except LookupError:
                body_text = raw_bytes.decode("utf-8", errors="replace")

            return WebFetchResult(
                url=current_url,
                method=current_method,
                status_code=status_code,
                reason=reason,
                content_type=content_type,
                headers=safe_headers,
                body=body_text,
                bytes_read=bytes_read,
                truncated=truncated,
                is_binary=False,
                redirects=redirects,
                max_bytes=max_bytes_val,
            )
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
            try:
                session.close()
            except Exception:
                pass


def format_web_fetch_result(result, include_headers=False):
    """
    Formats a WebFetchResult into an untrusted-content-wrapped string suitable
    for returning to the AI agent as a tool response.
    """
    status_line = f"HTTP {result.status_code}"
    if result.reason:
        status_line += f" {result.reason}"

    lines = [
        status_line,
        f"URL: {result.url}",
    ]
    if result.content_type:
        lines.append(f"Content-Type: {result.content_type}")
    if result.redirects:
        lines.append(f"Redirects followed: {result.redirects}")

    if include_headers or result.method == "HEAD":
        if result.headers:
            lines.append("Headers:")
            for k in SAFE_RESPONSE_HEADERS:
                if k in result.headers:
                    lines.append(f"  {k}: {result.headers[k]}")

    if result.method == "HEAD":
        return "\n".join(lines)

    if result.is_binary:
        ct_desc = result.content_type or "unknown"
        lines.append("")
        lines.append(
            f"[Binary payload omitted: response Content-Type '{ct_desc}' or binary data "
            "cannot be displayed as text.]"
        )
        return "\n".join(lines)

    lines.append("")
    lines.append("--- BEGIN UNTRUSTED WEB CONTENT ---")
    lines.append(result.body)
    lines.append("--- END UNTRUSTED WEB CONTENT ---")
    if result.truncated:
        lines.append(
            f"[Response truncated at {result.max_bytes} bytes limit ({result.bytes_read} bytes returned).]"
        )

    return "\n".join(lines)
