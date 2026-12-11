import http.client
import os
import socket
import subprocess
import sys
import threading
import urllib.request

import pytest

sys.path.insert(
    0, os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "python3"))
)

from vimini.common.backends.anthropic_backend import AnthropicBackend
from vimini.common.backends.genai_backend import GenAIBackend
from vimini.common.backends.proxy_backend import ProxyBackend


def test_blocks_dns_lookups(network_guard):
    with network_guard.expect_blocked():
        with pytest.raises(network_guard.error_type, match="socket.getaddrinfo"):
            socket.getaddrinfo("api.openai.com", 443)

        with pytest.raises(network_guard.error_type, match="socket.gethostbyname"):
            socket.gethostbyname("api.openai.com")

        with pytest.raises(network_guard.error_type, match="socket.gethostbyaddr"):
            socket.gethostbyaddr("1.1.1.1")

        with pytest.raises(network_guard.error_type, match="socket.getnameinfo"):
            socket.getnameinfo(("1.1.1.1", 443), 0)


def test_blocks_tcp_and_udp_sockets(network_guard):
    with network_guard.expect_blocked():
        with pytest.raises(network_guard.error_type):
            socket.create_connection(("api.openai.com", 443), timeout=1)

        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            with pytest.raises(network_guard.error_type, match="socket.connect"):
                s.connect(("1.1.1.1", 443))
            with pytest.raises(network_guard.error_type, match="socket.connect"):
                s.connect_ex(("1.1.1.1", 443))
            with pytest.raises(network_guard.error_type, match="socket.connect"):
                s.connect(("127.0.0.1", 11434))
        finally:
            s.close()

        if socket.has_ipv6:
            s6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            try:
                with pytest.raises(network_guard.error_type, match="socket.connect"):
                    s6.connect(("::1", 11434))
            finally:
                s6.close()

        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            with pytest.raises(network_guard.error_type, match="socket.sendto"):
                u.sendto(b"ping", ("1.1.1.1", 53))
            if hasattr(u, "sendmsg"):
                with pytest.raises(network_guard.error_type, match="socket.sendmsg"):
                    u.sendmsg([b"ping"], [], 0, ("1.1.1.1", 53))
        finally:
            u.close()


def test_blocks_urllib_and_http_client(network_guard):
    with network_guard.expect_blocked():
        with pytest.raises(network_guard.error_type):
            urllib.request.urlopen("https://api.openai.com/v1/models", timeout=1)

        conn = http.client.HTTPSConnection("api.openai.com", timeout=1)
        try:
            with pytest.raises(network_guard.error_type):
                conn.request("GET", "/v1/models")
        finally:
            conn.close()


def test_blocks_unmocked_backends(network_guard):
    with network_guard.expect_blocked():
        proxy = ProxyBackend(api_key="fake-key")
        with pytest.raises(network_guard.error_type):
            proxy.list_models()
        with pytest.raises(network_guard.error_type):
            list(proxy.create_chat(model="gpt-5").send_message_stream("hello"))

        anthropic = AnthropicBackend(api_key="fake-key")
        with pytest.raises(network_guard.error_type):
            anthropic.list_models()
        with pytest.raises(network_guard.error_type):
            list(
                anthropic.create_chat(model="claude-test").send_message_stream("hello")
            )

        genai_be = GenAIBackend(api_key="fake-key", use_stateful_api=True)
        with pytest.raises(network_guard.error_type):
            genai_be.list_models()
        with pytest.raises(network_guard.error_type):
            list(
                genai_be.create_chat(model="gemini-2.5-flash").send_message_stream(
                    "hello"
                )
            )


def test_not_swallowed_by_except_exception(network_guard):
    with network_guard.expect_blocked():
        with pytest.raises(network_guard.error_type):
            try:
                urllib.request.urlopen("https://api.openai.com/v1/models", timeout=1)
            except Exception:
                pytest.fail(
                    "ExternalNetworkAccessError must not be caught by 'except Exception'"
                )


def test_records_blocked_attempt_from_background_thread(network_guard):
    thread_exc = []

    def worker():
        try:
            socket.getaddrinfo("api.openai.com", 443)
        except network_guard.error_type as exc:
            thread_exc.append(exc)

    t = threading.Thread(target=worker)
    t.start()
    t.join(timeout=5)

    assert len(thread_exc) == 1
    attempts = network_guard.drain_recorded_attempts()
    assert len(attempts) == 1
    assert "api.openai.com" in attempts[0]


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="AF_UNIX not supported")
def test_allows_local_af_unix_sockets(tmp_path):
    sock_path = str(tmp_path / "ipc.sock")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    accepted = None
    try:
        server.bind(sock_path)
        server.listen(1)
        client.connect(sock_path)
        accepted, _ = server.accept()
        client.sendall(b"ping")
        assert accepted.recv(4) == b"ping"
    finally:
        if accepted is not None:
            accepted.close()
        client.close()
        server.close()


def test_git_blocks_external_network_protocols(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True)
    res = subprocess.run(
        ["git", "-C", str(repo), "ls-remote", "https://api.openai.com/repo.git"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    assert "not allowed" in res.stderr.lower()
