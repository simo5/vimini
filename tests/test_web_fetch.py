import copy
import os
import socket
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(
    0, os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "python3"))
)

from vimini.common import web
from vimini.common.web import (
    WebFetchError,
    WebFetchResult,
    domain_matches_pattern,
    fetch_url,
    format_web_fetch_result,
    is_binary_content_type,
    is_ip_allowed,
    looks_like_binary_bytes,
    parse_domain_patterns,
    prevalidate_fetch_request,
    resolve_and_validate_host,
    validate_accept_header,
    validate_domain_policy,
    validate_method,
    validate_url,
)


def _fake_addrinfo(ip, port=443, family=None):
    if family is None:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    if family == socket.AF_INET6:
        sockaddr = (ip, port, 0, 0)
    else:
        sockaddr = (ip, port)
    return [(family, socket.SOCK_STREAM, 6, "", sockaddr)]


def _make_mock_response(
    status_code=200,
    reason="OK",
    headers=None,
    chunks=None,
    encoding="utf-8",
):
    resp = MagicMock()
    resp.status_code = status_code
    resp.reason = reason
    resp.headers = dict(headers or {})
    resp.encoding = encoding
    if chunks is None:
        chunks = [b"hello world"]
    resp.iter_content.return_value = iter(chunks)
    return resp


class MockBuffer(list):
    def __init__(self, initial=None, number=1, name=""):
        super().__init__(initial or [])
        self.number = number
        self.name = name
        self.options = {}
        self.vars = {}

    def append(self, item):
        if isinstance(item, list):
            self.extend(item)
        else:
            super().append(item)


# ---------------------------------------------------------------------------
# 1. URL, Scheme, Method, and Header Validation
# ---------------------------------------------------------------------------


def test_validate_url_schemes_and_http_toggle():
    url, scheme, host, port = validate_url("https://docs.python.org/3/")
    assert url == "https://docs.python.org/3/"
    assert scheme == "https"
    assert host == "docs.python.org"
    assert port == 443

    with pytest.raises(WebFetchError, match="HTTP URLs are disabled"):
        validate_url("http://docs.python.org/3/", allow_http=False)

    url, scheme, host, port = validate_url(
        "http://docs.python.org:8080/3/", allow_http=True
    )
    assert scheme == "http"
    assert host == "docs.python.org"
    assert port == 8080

    for bad_url in (
        "file:///etc/passwd",
        "ftp://example.com/file",
        "gopher://example.com/1",
        "dict://example.com:2628/d:word",
        "data:text/plain,hello",
        "javascript:alert(1)",
        "//example.com/no-scheme",
        "example.com/no-scheme",
        "",
        "   ",
    ):
        with pytest.raises(WebFetchError):
            validate_url(bad_url, allow_http=True)


def test_validate_url_rejects_credentials_controls_and_localhost():
    for bad_url in (
        "https://user:pass@example.com/",
        "https://user@example.com/",
        "https://example.com/\r\nX-Injected: 1",
        "https://example.com/\nfoo",
        "https://example.com/\x00foo",
        "https://example.com/has space",
        "https://localhost/admin",
        "https://api.localhost/v1",
        "https://127.0.0.1/secret",
        "https://[::1]/secret",
        "https://169.254.169.254/latest/meta-data/",
        "https://[fe80::1%eth0]/",
        "https://example.com:99999/",
        "https://example.com:0/",
        "https://example.com/" + "a" * 2100,
    ):
        with pytest.raises(WebFetchError):
            validate_url(bad_url, allow_http=True)


def test_validate_method_and_accept_header():
    assert validate_method(None) == "GET"
    assert validate_method("") == "GET"
    assert validate_method("get") == "GET"
    assert validate_method("HEAD") == "HEAD"

    for bad_method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", 123):
        with pytest.raises(WebFetchError):
            validate_method(bad_method)

    assert validate_accept_header(None) is None
    assert validate_accept_header("   ") is None
    assert validate_accept_header("application/json") == "application/json"

    for bad_accept in (
        "text/plain\r\nAuthorization: Bearer secret",
        "text/html\nCookie: a=b",
        "a" * 300,
        123,
    ):
        with pytest.raises(WebFetchError):
            validate_accept_header(bad_accept)


# ---------------------------------------------------------------------------
# 2. SSRF & IP Validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ip_str",
    [
        "127.0.0.1",
        "127.255.255.254",
        "::1",
        "10.0.0.1",
        "172.16.0.1",
        "172.31.255.254",
        "192.168.1.1",
        "169.254.169.254",
        "0.0.0.0",
        "::",
        "fc00::1",
        "fd12:3456:789a::1",
        "fe80::1",
        "ff02::1",
        "224.0.0.1",
        "100.64.0.1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        "::ffff:10.0.0.5",
        "2002:7f00:0001::1",
        "fe80::1%eth0",
        "not-an-ip",
    ],
)
def test_is_ip_allowed_blocks_non_public_ips(ip_str):
    assert is_ip_allowed(ip_str) is False


@pytest.mark.parametrize(
    "ip_str",
    [
        "93.184.216.34",
        "1.1.1.1",
        "8.8.8.8",
        "2606:2800:220:1:248:1893:25c8:1946",
    ],
)
def test_is_ip_allowed_permits_public_ips(ip_str):
    assert is_ip_allowed(ip_str) is True


def test_resolve_and_validate_host_fails_closed_on_mixed_dns():
    mixed = _fake_addrinfo("93.184.216.34") + _fake_addrinfo("127.0.0.1")
    with patch("socket.getaddrinfo", return_value=mixed):
        with pytest.raises(WebFetchError, match="Blocked non-public IP"):
            resolve_and_validate_host("dual.example.com", 443)

    with patch("socket.getaddrinfo", side_effect=socket.gaierror("NXDOMAIN")):
        with pytest.raises(WebFetchError, match="Failed to resolve host"):
            resolve_and_validate_host("nonexistent.example.com", 443)

    with patch("socket.getaddrinfo", return_value=_fake_addrinfo("93.184.216.34")):
        assert resolve_and_validate_host("example.com", 443) == ["93.184.216.34"]


# ---------------------------------------------------------------------------
# 3. Domain Allowlist / Denylist Filtering
# ---------------------------------------------------------------------------


def test_domain_matching_and_policy():
    assert domain_matches_pattern("docs.python.org", "docs.python.org") is True
    assert domain_matches_pattern("DOCS.PYTHON.ORG.", "docs.python.org") is True
    assert domain_matches_pattern("api.readthedocs.io", "*.readthedocs.io") is True
    assert domain_matches_pattern("a.b.readthedocs.io", "*.readthedocs.io") is True
    assert domain_matches_pattern("readthedocs.io", "*.readthedocs.io") is False
    assert domain_matches_pattern("notreadthedocs.io", "*.readthedocs.io") is False
    assert domain_matches_pattern("example.com", "*") is False

    assert parse_domain_patterns("docs.python.org, *.readthedocs.io") == [
        "docs.python.org",
        "*.readthedocs.io",
    ]

    # Allowlist permits matching domain and blocks others
    validate_domain_policy(
        "docs.python.org", allowed_domains=["docs.python.org", "*.readthedocs.io"]
    )
    with pytest.raises(WebFetchError, match="not permitted"):
        validate_domain_policy("evil.example.com", allowed_domains=["docs.python.org"])

    # Denylist takes precedence over allowlist
    with pytest.raises(WebFetchError, match="blocked by configuration"):
        validate_domain_policy(
            "secret.readthedocs.io",
            allowed_domains=["*.readthedocs.io"],
            blocked_domains=["secret.readthedocs.io"],
        )


# ---------------------------------------------------------------------------
# 4. Controlled requests Execution, IP Pinning, Redirects, Limits, Binary
# ---------------------------------------------------------------------------


def test_fetch_url_isolated_session_and_headers():
    requests_mod = pytest.importorskip("requests")
    fake_resp = _make_mock_response(
        status_code=200,
        reason="OK",
        headers={
            "Content-Type": "text/plain; charset=utf-8",
            "Content-Length": "11",
            "Set-Cookie": "session=secret",
            "X-Internal": "hidden",
        },
        chunks=[b"hello world"],
    )

    mock_session = MagicMock()
    mock_session.request.return_value = fake_resp

    with (
        patch("socket.getaddrinfo", return_value=_fake_addrinfo("93.184.216.34")),
        patch.object(requests_mod, "Session", return_value=mock_session),
    ):
        res = fetch_url(
            "https://example.com/doc",
            method="GET",
            accept="text/plain",
            include_headers=True,
            timeout=20,
        )

    assert res.status_code == 200
    assert res.body == "hello world"
    assert res.bytes_read == 11
    assert res.truncated is False
    assert res.is_binary is False

    # Verify session isolation
    assert mock_session.trust_env is False
    mock_session.cookies.clear.assert_called_once()
    assert mock_session.mount.call_count == 2
    mock_session.close.assert_called_once()

    # Verify request kwargs
    req_kwargs = mock_session.request.call_args.kwargs
    assert req_kwargs["method"] == "GET"
    assert req_kwargs["url"] == "https://example.com/doc"
    assert req_kwargs["allow_redirects"] is False
    assert req_kwargs["stream"] is True
    assert req_kwargs["verify"] is True
    assert req_kwargs["headers"]["Accept"] == "text/plain"
    assert "Authorization" not in req_kwargs["headers"]
    assert "Cookie" not in req_kwargs["headers"]
    connect_t, read_t = req_kwargs["timeout"]
    assert 0 < connect_t <= 10.0
    assert 0 < read_t <= 20.0

    # Verify safe header filtering and untrusted content delimiters
    formatted = format_web_fetch_result(res, include_headers=True)
    assert "HTTP 200 OK" in formatted
    assert "content-type: text/plain; charset=utf-8" in formatted
    assert "Set-Cookie" not in formatted
    assert "X-Internal" not in formatted
    assert "--- BEGIN UNTRUSTED WEB CONTENT ---" in formatted
    assert "hello world" in formatted
    assert "--- END UNTRUSTED WEB CONTENT ---" in formatted


def test_pinned_adapter_connects_to_pinned_ip_while_preserving_host():
    requests_mod = pytest.importorskip("requests")
    import urllib3.util.connection as urllib3_conn

    adapter = web._build_pinned_adapter(requests_mod, "93.184.216.34")
    pool_cls = adapter.poolmanager.pool_classes_by_scheme["https"]
    conn_cls = pool_cls.ConnectionCls
    conn = conn_cls("example.com", port=443)

    captured_addr = []

    def fake_create_connection(address, *args, **kwargs):
        captured_addr.append(address)
        return MagicMock()

    with patch.object(
        urllib3_conn, "create_connection", side_effect=fake_create_connection
    ):
        sock = conn._new_conn()
        assert sock is not None

    # TCP connection targeted the pinned IP, NOT example.com
    assert captured_addr == [("93.184.216.34", 443)]
    # Hostname is preserved for HTTP Host header, TLS SNI, and cert verification
    assert conn.host == "example.com"


def test_fetch_url_follows_valid_redirect_and_revalidates():
    requests_mod = pytest.importorskip("requests")

    resp1 = _make_mock_response(
        status_code=302,
        reason="Found",
        headers={"Location": "/v2/guide"},
        chunks=[],
    )
    resp2 = _make_mock_response(
        status_code=200,
        reason="OK",
        headers={"Content-Type": "text/markdown"},
        chunks=[b"# Guide v2"],
    )

    mock_session = MagicMock()
    mock_session.request.side_effect = [resp1, resp2]

    with (
        patch("socket.getaddrinfo", return_value=_fake_addrinfo("93.184.216.34")),
        patch.object(requests_mod, "Session", return_value=mock_session),
    ):
        res = fetch_url("https://docs.example.com/v1/guide")

    assert res.status_code == 200
    assert res.url == "https://docs.example.com/v2/guide"
    assert res.redirects == 1
    assert res.body == "# Guide v2"


def test_fetch_url_blocks_redirect_to_ssrf_and_disallowed_domain():
    requests_mod = pytest.importorskip("requests")

    # 1. Redirect to metadata IP
    resp_ssrf = _make_mock_response(
        status_code=302,
        headers={"Location": "https://169.254.169.254/latest/meta-data/"},
    )
    mock_session = MagicMock()
    mock_session.request.return_value = resp_ssrf

    with (
        patch("socket.getaddrinfo", return_value=_fake_addrinfo("93.184.216.34")),
        patch.object(requests_mod, "Session", return_value=mock_session),
    ):
        with pytest.raises(WebFetchError, match="Blocked non-public IP"):
            fetch_url("https://docs.example.com/start")

    # 2. Redirect to non-allowed domain
    resp_other = _make_mock_response(
        status_code=301,
        headers={"Location": "https://evil.example.net/steal"},
    )
    mock_session.request.return_value = resp_other
    with (
        patch("socket.getaddrinfo", return_value=_fake_addrinfo("93.184.216.34")),
        patch.object(requests_mod, "Session", return_value=mock_session),
    ):
        with pytest.raises(WebFetchError, match="not permitted"):
            fetch_url(
                "https://docs.example.com/start",
                allowed_domains=["docs.example.com"],
            )

    # 3. Redirect to HTTP when allow_http=False
    resp_http = _make_mock_response(
        status_code=302,
        headers={"Location": "http://docs.example.com/insecure"},
    )
    mock_session.request.return_value = resp_http
    with (
        patch("socket.getaddrinfo", return_value=_fake_addrinfo("93.184.216.34")),
        patch.object(requests_mod, "Session", return_value=mock_session),
    ):
        with pytest.raises(WebFetchError, match="HTTP URLs are disabled"):
            fetch_url("https://docs.example.com/start", allow_http=False)


def test_fetch_url_enforces_max_redirects():
    requests_mod = pytest.importorskip("requests")

    loop_resp = _make_mock_response(
        status_code=302,
        headers={"Location": "https://docs.example.com/loop"},
    )
    mock_session = MagicMock()
    mock_session.request.return_value = loop_resp

    with (
        patch("socket.getaddrinfo", return_value=_fake_addrinfo("93.184.216.34")),
        patch.object(requests_mod, "Session", return_value=mock_session),
    ):
        with pytest.raises(WebFetchError, match="Exceeded maximum number of redirects"):
            fetch_url("https://docs.example.com/loop", max_redirects=2)


def test_fetch_url_truncates_at_max_bytes():
    requests_mod = pytest.importorskip("requests")

    chunks = [b"A" * 600, b"B" * 600, b"C" * 600]
    fake_resp = _make_mock_response(
        status_code=200,
        headers={"Content-Type": "text/plain"},
        chunks=chunks,
    )
    mock_session = MagicMock()
    mock_session.request.return_value = fake_resp

    with (
        patch("socket.getaddrinfo", return_value=_fake_addrinfo("93.184.216.34")),
        patch.object(requests_mod, "Session", return_value=mock_session),
    ):
        res = fetch_url("https://example.com/large", max_bytes=1024)

    assert res.truncated is True
    assert res.bytes_read == 1024
    assert len(res.body) == 1024
    formatted = format_web_fetch_result(res)
    assert "Response truncated at 1024 bytes limit" in formatted


def test_fetch_url_rejects_binary_content_type_without_reading_body():
    requests_mod = pytest.importorskip("requests")

    fake_resp = _make_mock_response(
        status_code=200,
        headers={"Content-Type": "application/pdf", "Content-Length": "9999999"},
        chunks=[b"%PDF-1.7..."],
    )
    mock_session = MagicMock()
    mock_session.request.return_value = fake_resp

    with (
        patch("socket.getaddrinfo", return_value=_fake_addrinfo("93.184.216.34")),
        patch.object(requests_mod, "Session", return_value=mock_session),
    ):
        res = fetch_url("https://example.com/spec.pdf")

    assert res.is_binary is True
    assert res.body == ""
    assert res.bytes_read == 0
    fake_resp.iter_content.assert_not_called()
    formatted = format_web_fetch_result(res)
    assert "Binary payload omitted" in formatted


def test_fetch_url_detects_binary_bytes_when_content_type_missing():
    requests_mod = pytest.importorskip("requests")

    fake_resp = _make_mock_response(
        status_code=200,
        headers={},
        chunks=[b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"],
    )
    mock_session = MagicMock()
    mock_session.request.return_value = fake_resp

    with (
        patch("socket.getaddrinfo", return_value=_fake_addrinfo("93.184.216.34")),
        patch.object(requests_mod, "Session", return_value=mock_session),
    ):
        res = fetch_url("https://example.com/unknown")

    assert res.is_binary is True
    assert res.body == ""


def test_fetch_url_head_method_and_timeout_and_missing_requests():
    requests_mod = pytest.importorskip("requests")

    head_resp = _make_mock_response(
        status_code=200,
        reason="OK",
        headers={"Content-Type": "application/json", "Content-Length": "42"},
    )
    mock_session = MagicMock()
    mock_session.request.return_value = head_resp

    with (
        patch("socket.getaddrinfo", return_value=_fake_addrinfo("93.184.216.34")),
        patch.object(requests_mod, "Session", return_value=mock_session),
    ):
        res = fetch_url("https://api.example.com/v1", method="HEAD")

    assert res.method == "HEAD"
    assert res.bytes_read == 0
    head_resp.iter_content.assert_not_called()
    formatted = format_web_fetch_result(res)
    assert "content-type: application/json" in formatted
    assert "--- BEGIN UNTRUSTED WEB CONTENT ---" not in formatted

    # Timeout exception mapped cleanly to WebFetchError
    mock_session.request.side_effect = requests_mod.exceptions.ReadTimeout("timed out")
    with (
        patch("socket.getaddrinfo", return_value=_fake_addrinfo("93.184.216.34")),
        patch.object(requests_mod, "Session", return_value=mock_session),
    ):
        with pytest.raises(WebFetchError, match="Request timed out"):
            fetch_url("https://api.example.com/slow", timeout=5)

    # Missing requests module error
    with patch(
        "vimini.common.web._import_requests",
        side_effect=WebFetchError("The Python 'requests' module is required"),
    ):
        with pytest.raises(WebFetchError, match="requests"):
            fetch_url("https://api.example.com/v1")


def test_binary_helpers():
    assert is_binary_content_type("text/html; charset=utf-8") is False
    assert is_binary_content_type("application/json") is False
    assert is_binary_content_type("application/vnd.api+json") is False
    assert is_binary_content_type("image/png") is True
    assert is_binary_content_type("application/octet-stream") is True
    assert looks_like_binary_bytes(b"hello\nworld\t!") is False
    assert looks_like_binary_bytes(b"abc\x00def") is True


# ---------------------------------------------------------------------------
# 5. Project & Global Configuration + UI
# ---------------------------------------------------------------------------


def test_project_web_fetch_config_schema_defaults_to_disabled(tmp_path):
    from vimini.common import util as common_util
    from vimini.common.util import (
        PROJECT_CONFIG_SCHEMA,
        create_default_project_data,
        get_web_fetch_permission,
    )

    assert "web-fetch-permission" in PROJECT_CONFIG_SCHEMA
    perm_schema = PROJECT_CONFIG_SCHEMA["web-fetch-permission"]
    assert perm_schema["type"] == "choice"
    assert perm_schema["default"] == "Disabled"
    assert perm_schema["choices"] == ["Disabled", "Ask", "Allow"]

    assert "web-fetch-allowed-domains" in PROJECT_CONFIG_SCHEMA
    assert PROJECT_CONFIG_SCHEMA["web-fetch-allowed-domains"]["default"] is None

    default_data = create_default_project_data()
    assert default_data["configuration"]["web-fetch-permission"] == "Disabled"

    # Unconfigured project fails closed to 'disabled'
    proj_dir = tmp_path / "newproj"
    proj_dir.mkdir()
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    common_util.invalidate_project_data_cache()
    try:
        with (
            patch.object(common_util, "PROJECTS_DIR", str(projects_dir)),
            patch("vimini.common.util.get_git_repo_root", return_value=str(proj_dir)),
        ):
            assert get_web_fetch_permission(start_dir=str(proj_dir)) == "disabled"
            common_util.set_project_config(
                "web-fetch-permission", "Ask", start_dir=str(proj_dir)
            )
            assert get_web_fetch_permission(start_dir=str(proj_dir)) == "ask"
            common_util.set_project_config(
                "web-fetch-permission", "Allow", start_dir=str(proj_dir)
            )
            assert get_web_fetch_permission(start_dir=str(proj_dir)) == "allow"
            # Invalid value falls back safely to 'disabled'
            common_util.set_project_config(
                "web-fetch-permission", "bogus", start_dir=str(proj_dir)
            )
            assert get_web_fetch_permission(start_dir=str(proj_dir)) == "disabled"
    finally:
        common_util.invalidate_project_data_cache()


def test_global_web_fetch_config_validation_and_getters():
    from vimini.common.config import (
        DEFAULT_WEB_FETCH_ALLOW_HTTP,
        DEFAULT_WEB_FETCH_MAX_BYTES,
        DEFAULT_WEB_FETCH_TIMEOUT,
        get_global_web_fetch_allow_http,
        get_global_web_fetch_allowed_domains,
        get_global_web_fetch_blocked_domains,
        get_global_web_fetch_max_bytes,
        get_global_web_fetch_timeout,
        validate_global_config,
    )

    base = {
        "default_backend": "Gemini",
        "backends": {"Gemini": {"api": "genai", "api_key_file": "~/.token"}},
    }

    assert get_global_web_fetch_timeout(base) == DEFAULT_WEB_FETCH_TIMEOUT
    assert get_global_web_fetch_max_bytes(base) == DEFAULT_WEB_FETCH_MAX_BYTES
    assert get_global_web_fetch_allow_http(base) is DEFAULT_WEB_FETCH_ALLOW_HTTP
    assert get_global_web_fetch_allowed_domains(base) == []
    assert get_global_web_fetch_blocked_domains(base) == []

    cfg = dict(
        base,
        web_fetch_timeout="45",
        web_fetch_max_bytes="65536",
        web_fetch_allow_http="on",
        web_fetch_allowed_domains="docs.python.org, *.readthedocs.io",
        web_fetch_blocked_domains=["internal.corp"],
    )
    validate_global_config(cfg)
    assert cfg["web_fetch_timeout"] == 45
    assert cfg["web_fetch_max_bytes"] == 65536
    assert cfg["web_fetch_allow_http"] is True
    assert cfg["web_fetch_allowed_domains"] == ["docs.python.org", "*.readthedocs.io"]
    assert cfg["web_fetch_blocked_domains"] == ["internal.corp"]

    with pytest.raises(ValueError, match="web_fetch_timeout"):
        validate_global_config(dict(base, web_fetch_timeout=999))
    with pytest.raises(ValueError, match="web_fetch_max_bytes"):
        validate_global_config(dict(base, web_fetch_max_bytes=100))
    with pytest.raises(ValueError, match="web_fetch_allow_http"):
        validate_global_config(dict(base, web_fetch_allow_http="maybe"))


def test_global_config_ui_lists_and_edits_web_fetch_options():
    import vim
    from vimini import config

    cfg = {
        "default_backend": "Gemini",
        "backends": {
            "Gemini": {
                "api": "genai",
                "api_key_file": "~/.config/gemini.token",
                "default_model": "gemini-3.8-flash",
            }
        },
    }
    lines, line_map = config._draw_global_config_listing(cfg, "/tmp/config.json")
    text = "\n".join(lines)
    assert "web_fetch_timeout = 30 (default)" in text
    assert "web_fetch_max_bytes = 262144 (default)" in text
    assert "web_fetch_allow_http = Off (default)" in text
    assert "web_fetch_allowed_domains = (any)" in text
    assert "web_fetch_blocked_domains = (none)" in text
    assert ("global", "web_fetch_timeout") in line_map.values()
    assert ("global", "web_fetch_allow_http") in line_map.values()

    config._VIMINI_PENDING_GLOBAL_CONFIG = copy.deepcopy(cfg)
    mock_win = MagicMock()
    mock_win.cursor = (1, 0)
    mock_win.buffer = MockBuffer()

    with (
        patch.object(vim.current, "window", mock_win),
        patch("vimini.config._refresh_global_config_buffer"),
        patch("vimini.util.display_message"),
    ):
        with (
            patch(
                "vimini.config._get_global_target_at_cursor",
                return_value=("global", "web_fetch_allow_http"),
            ),
        ):
            config.edit_global_config_option()
            assert config._VIMINI_PENDING_GLOBAL_CONFIG["web_fetch_allow_http"] is True
            config.delete_or_clear_global_config_option()
            assert config._VIMINI_PENDING_GLOBAL_CONFIG["web_fetch_allow_http"] is False

        with (
            patch(
                "vimini.config._get_global_target_at_cursor",
                return_value=("global", "web_fetch_allowed_domains"),
            ),
            patch.object(vim, "eval", return_value="docs.python.org, *.readthedocs.io"),
        ):
            config.edit_global_config_option()
            assert config._VIMINI_PENDING_GLOBAL_CONFIG[
                "web_fetch_allowed_domains"
            ] == ["docs.python.org", "*.readthedocs.io"]
            config.delete_or_clear_global_config_option()
            assert (
                "web_fetch_allowed_domains" not in config._VIMINI_PENDING_GLOBAL_CONFIG
            )


# ---------------------------------------------------------------------------
# 6. Agent Tool Registration, Execution, and Vim Client Permission Flows
# ---------------------------------------------------------------------------


def test_agent_tools_conditionally_registers_fetch_url():
    from vimini.agent.chat import get_agent_tools
    from vimini.common.backends.anthropic_backend import convert_tools_to_anthropic
    from vimini.common.backends.proxy_backend import convert_tools_to_openai_responses

    with patch("vimini.agent.chat.get_web_fetch_permission", return_value="disabled"):
        tools_disabled = get_agent_tools("/proj")
        names_disabled = [f.name for f in tools_disabled[0].function_declarations]
        assert "fetch_url" not in names_disabled

    for mode in ("ask", "allow"):
        with patch("vimini.agent.chat.get_web_fetch_permission", return_value=mode):
            tools_enabled = get_agent_tools("/proj")
            names_enabled = [f.name for f in tools_enabled[0].function_declarations]
            assert "fetch_url" in names_enabled

    # Ensure tool schema converts cleanly for OpenAI and Anthropic backends
    with patch("vimini.agent.chat.get_web_fetch_permission", return_value="allow"):
        tools_enabled = get_agent_tools("/proj")
        openai_tools = convert_tools_to_openai_responses(tools_enabled)
        assert any(t.get("name") == "fetch_url" for t in openai_tools)
        anthropic_tools = convert_tools_to_anthropic(tools_enabled)
        assert any(t.get("name") == "fetch_url" for t in anthropic_tools)


def test_chat_session_system_prompt_includes_untrusted_web_guideline_only_when_enabled():
    from vimini.agent.chat import ChatSession

    # Disabled -> no untrusted web content guideline
    session1 = ChatSession(req_id="wf_disabled", result_queue=MagicMock())
    session1.send_response = MagicMock()
    with (
        patch("vimini.agent.chat.get_web_fetch_permission", return_value="disabled"),
        patch("vimini.agent.chat.get_client") as mock_get_client,
        patch("vimini.agent.chat.create_generation_config") as mock_gen_cfg,
    ):
        mock_chat = MagicMock()
        mock_chat.send_message_stream.return_value = []
        mock_get_client.return_value.create_chat.return_value = mock_chat
        session1._process_command("wf_disabled", {"prompt": "hi"}, None)
        sys_instr = mock_gen_cfg.call_args.kwargs["system_instruction"]
        assert "Untrusted Web Content" not in sys_instr

    # Ask -> includes untrusted web content guideline
    session2 = ChatSession(req_id="wf_ask", result_queue=MagicMock())
    session2.send_response = MagicMock()
    with (
        patch("vimini.agent.chat.get_web_fetch_permission", return_value="ask"),
        patch("vimini.agent.chat.get_client") as mock_get_client,
        patch("vimini.agent.chat.create_generation_config") as mock_gen_cfg,
    ):
        mock_chat = MagicMock()
        mock_chat.send_message_stream.return_value = []
        mock_get_client.return_value.create_chat.return_value = mock_chat
        session2._process_command("wf_ask", {"prompt": "hi"}, None)
        sys_instr = mock_gen_cfg.call_args.kwargs["system_instruction"]
        assert "Untrusted Web Content" in sys_instr
        assert "fetch_url" in sys_instr


def test_chat_session_fetch_url_disabled_denies_without_prompting():
    from vimini.agent.chat import ChatSession
    from vimini.common.backends import StreamChunk, ToolCall

    session = ChatSession(req_id="wf_deny", result_queue=MagicMock())
    session.send_response = MagicMock()
    session.cmd_queue = MagicMock()

    tc = ToolCall(name="fetch_url", args={"url": "https://example.com"}, call_id="c1")
    mock_chat = MagicMock()
    mock_chat.send_message_stream.side_effect = [
        [StreamChunk(tool_calls=[tc])],
        [StreamChunk(text="Okay, web fetch is disabled.")],
    ]

    with (
        patch("vimini.agent.chat.get_web_fetch_permission", return_value="disabled"),
        patch("vimini.agent.chat.get_client") as mock_get_client,
    ):
        mock_get_client.return_value.create_chat.return_value = mock_chat
        session._process_command("wf_deny", {"prompt": "fetch example.com"}, None)

    session.cmd_queue.get.assert_not_called()
    second_call_arg = mock_chat.send_message_stream.call_args_list[1].args[0]
    assert "disabled" in second_call_arg[0].response["result"].lower()


def test_chat_session_fetch_url_prevalidation_rejects_bad_url_without_prompting():
    from vimini.agent.chat import ChatSession
    from vimini.common.backends import StreamChunk, ToolCall

    session = ChatSession(req_id="wf_bad", result_queue=MagicMock())
    session.send_response = MagicMock()
    session.cmd_queue = MagicMock()

    tc = ToolCall(name="fetch_url", args={"url": "file:///etc/passwd"}, call_id="c1")
    mock_chat = MagicMock()
    mock_chat.send_message_stream.side_effect = [
        [StreamChunk(tool_calls=[tc])],
        [StreamChunk(text="Cannot fetch local files.")],
    ]

    with (
        patch("vimini.agent.chat.get_web_fetch_permission", return_value="ask"),
        patch("vimini.agent.chat.get_client") as mock_get_client,
    ):
        mock_get_client.return_value.create_chat.return_value = mock_chat
        session._process_command("wf_bad", {"prompt": "read /etc/passwd"}, None)

    session.cmd_queue.get.assert_not_called()
    second_call_arg = mock_chat.send_message_stream.call_args_list[1].args[0]
    assert "Web fetch rejected" in second_call_arg[0].response["result"]


def test_chat_session_fetch_url_approved_executes_and_returns_untrusted_content():
    from vimini.agent.chat import ChatSession
    from vimini.common.backends import StreamChunk, ToolCall

    session = ChatSession(req_id="wf_ok", result_queue=MagicMock())
    session.send_response = MagicMock()
    session.cmd_queue = MagicMock()
    session.cmd_queue.get.return_value = ("wf_ok", {"approved": True}, None)

    tc = ToolCall(
        name="fetch_url",
        args={"url": "https://docs.python.org/3/", "method": "GET"},
        call_id="c1",
    )
    mock_chat = MagicMock()
    mock_chat.send_message_stream.side_effect = [
        [StreamChunk(tool_calls=[tc])],
        [StreamChunk(text="Here is the documentation summary.")],
    ]

    fake_result = WebFetchResult(
        url="https://docs.python.org/3/",
        method="GET",
        status_code=200,
        reason="OK",
        content_type="text/html",
        headers={"content-type": "text/html"},
        body="Python 3 Docs",
        bytes_read=13,
    )

    with (
        patch("vimini.agent.chat.get_web_fetch_permission", return_value="allow"),
        patch("vimini.agent.chat.get_client") as mock_get_client,
        patch("vimini.agent.chat.fetch_url", return_value=fake_result) as mock_fetch,
    ):
        mock_get_client.return_value.create_chat.return_value = mock_chat
        session._process_command("wf_ok", {"prompt": "check python docs"}, None)

    mock_fetch.assert_called_once()
    # Verify IPC tool_use_requested payload
    sent_results = [c.kwargs["result"] for c in session.send_response.call_args_list]
    req_events = [r for r in sent_results if r.get("status") == "tool_use_requested"]
    assert len(req_events) == 1
    assert req_events[0]["tool"] == "fetch_url"
    assert req_events[0]["url"] == "https://docs.python.org/3/"
    assert req_events[0]["method"] == "GET"

    # Verify untrusted content reached the model
    tool_resp_list = mock_chat.send_message_stream.call_args_list[1].args[0]
    resp_text = tool_resp_list[0].response["result"]
    assert "--- BEGIN UNTRUSTED WEB CONTENT ---" in resp_text
    assert "Python 3 Docs" in resp_text


def test_vim_chat_handler_fetch_url_permissions_and_inline_prompt():
    import vim
    from vimini import chat

    chat_buf = MockBuffer(["< check docs", "---"], number=50, name="[50] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "50"
    chat_buf.vars["vimini_project_root"] = "/proj"
    h = chat.ChatChannelHandler("50", buffer=chat_buf)
    chat.register_handler("50", h)

    payload = {
        "status": "tool_use_requested",
        "tool": "fetch_url",
        "method": "GET",
        "url": "https://docs.python.org/3/",
    }

    try:
        # 1. Disabled -> auto-denied, no notification
        with (
            patch.object(vim, "buffers", [chat_buf]),
            patch("vimini.chat.get_web_fetch_permission", return_value="disabled"),
            patch("vimini.chat.notify_chat_user") as mock_notify,
            patch("vimini.chat.send_agent_approval") as mock_send,
        ):
            h.handle_response(payload)
            mock_notify.assert_not_called()
            mock_send.assert_called_once_with(False, "50")

        # 2. Allow -> auto-approved, no notification
        with (
            patch.object(vim, "buffers", [chat_buf]),
            patch("vimini.chat.get_web_fetch_permission", return_value="allow"),
            patch("vimini.chat.notify_chat_user") as mock_notify,
            patch("vimini.chat.send_agent_approval") as mock_send,
        ):
            h.handle_response(payload)
            mock_notify.assert_not_called()
            mock_send.assert_called_once_with(True, "50")

        # 3. Ask + inline -> prompts inline, waits for 'y'/'n'
        with (
            patch.object(vim, "buffers", [chat_buf]),
            patch.object(vim.current, "buffer", chat_buf),
            patch.object(vim, "command"),
            patch("vimini.chat.get_web_fetch_permission", return_value="ask"),
            patch("vimini.chat.get_chat_interaction_mode", return_value="inline"),
            patch(
                "vimini.chat.get_chat_notification_mode", return_value="Terminal Bell"
            ),
            patch("vimini.chat.notify_chat_user") as mock_notify,
            patch("vimini.chat.send_agent_approval") as mock_send,
        ):
            h.handle_response(payload)
            mock_notify.assert_called_once_with("Terminal Bell")
            mock_send.assert_not_called()
            assert h.pending_request is not None
            assert any(
                line.startswith("Agent Request: ")
                and "GET https://docs.python.org/3/" in line
                for line in chat_buf
            )

            chat._handle_inline_response(50, "y")
            mock_send.assert_called_once_with(True, "50")
            assert any("Allowed (Web Fetch)." in line for line in chat_buf)

        # 4. Ask + Pop-up -> opens popup and sanitizes URL
        def fake_eval_popup(expr):
            if "popup_create" in expr:
                assert "Fetch Web URL?" in expr
                assert "GET https://docs.python.org/3/" in expr
                return 77
            if "getchar" in expr:
                return ord("n")
            return 0

        with (
            patch.object(vim, "buffers", [chat_buf]),
            patch.object(vim, "eval", side_effect=fake_eval_popup),
            patch.object(vim, "command"),
            patch("vimini.chat.get_web_fetch_permission", return_value="ask"),
            patch("vimini.chat.get_chat_interaction_mode", return_value="Pop-up"),
            patch("vimini.chat.get_chat_notification_mode", return_value="aplay"),
            patch("vimini.chat.notify_chat_user") as mock_notify,
            patch("vimini.chat.send_agent_approval") as mock_send,
        ):
            h.handle_response(payload)
            mock_notify.assert_called_once_with("aplay")
            mock_send.assert_called_once_with(False, "50")
    finally:
        chat.unregister_handler("50")
