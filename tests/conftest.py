import os
import socket
import sys
import threading
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest

if "vim" not in sys.modules:
    sys.modules["vim"] = MagicMock()


class ExternalNetworkAccessError(BaseException):
    """Raised when test code attempts any external network or DNS operation.

    Inherits from BaseException so broad ``except Exception:`` handlers in
    production code cannot accidentally swallow a blocked network attempt.
    """


_AF_UNIX = getattr(socket, "AF_UNIX", None)
_NETWORK_LOCK = threading.Lock()
_BLOCKED_ATTEMPTS: list[str] = []
_RECORDING_ENABLED = True
_HOOK_INSTALLED = False


def _record_and_block(event: str, detail: str) -> None:
    msg = f"External network access is disabled in tests ({event}: {detail})"
    with _NETWORK_LOCK:
        if _RECORDING_ENABLED:
            _BLOCKED_ATTEMPTS.append(msg)
    raise ExternalNetworkAccessError(msg)


def _network_audit_hook(event: str, args: tuple) -> None:
    if event in ("socket.connect", "socket.sendto", "socket.sendmsg"):
        sock = args[0] if args else None
        address = args[1] if len(args) > 1 else None
        if _AF_UNIX is not None and getattr(sock, "family", None) == _AF_UNIX:
            return
        _record_and_block(event, repr(address))
    elif event == "socket.getaddrinfo":
        host = args[0] if args else None
        port = args[1] if len(args) > 1 else None
        _record_and_block(event, f"host={host!r}, port={port!r}")
    elif event in (
        "socket.gethostbyname",
        "socket.gethostbyaddr",
        "socket.getnameinfo",
    ):
        target = args[0] if args else None
        _record_and_block(event, repr(target))


def _install_network_guard() -> None:
    global _HOOK_INSTALLED
    if not _HOOK_INSTALLED:
        sys.addaudithook(_network_audit_hook)
        _HOOK_INSTALLED = True


_install_network_guard()


@pytest.fixture(scope="session", autouse=True)
def _block_git_network_protocols():
    """Ensure git subprocesses in tests can only use local 'file' transport."""
    previous = os.environ.get("GIT_ALLOW_PROTOCOL")
    os.environ["GIT_ALLOW_PROTOCOL"] = "file"
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("GIT_ALLOW_PROTOCOL", None)
        else:
            os.environ["GIT_ALLOW_PROTOCOL"] = previous


@pytest.fixture(autouse=True)
def _fail_on_blocked_network_access():
    with _NETWORK_LOCK:
        _BLOCKED_ATTEMPTS.clear()
    yield
    with _NETWORK_LOCK:
        attempts = list(_BLOCKED_ATTEMPTS)
        _BLOCKED_ATTEMPTS.clear()
    if attempts:
        pytest.fail("Test attempted external network access:\n" + "\n".join(attempts))


@pytest.fixture
def network_guard():
    """Fixture for tests that intentionally verify the network guard itself."""

    class _GuardController:
        error_type = ExternalNetworkAccessError

        @contextmanager
        def expect_blocked(self):
            global _RECORDING_ENABLED
            with _NETWORK_LOCK:
                prev = _RECORDING_ENABLED
                _RECORDING_ENABLED = False
            try:
                yield
            finally:
                with _NETWORK_LOCK:
                    _RECORDING_ENABLED = prev

        def drain_recorded_attempts(self) -> list[str]:
            with _NETWORK_LOCK:
                attempts = list(_BLOCKED_ATTEMPTS)
                _BLOCKED_ATTEMPTS.clear()
            return attempts

    return _GuardController()
