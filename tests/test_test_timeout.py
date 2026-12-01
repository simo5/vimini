import os
import sys
import time
import json
from unittest.mock import MagicMock, patch
import pytest

# Ensure python3 root is in sys.path
sys.path.insert(
    0, os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "python3"))
)

from vimini.common.util import (
    DEFAULT_TEST_TIMEOUT,
    PROJECT_CONFIG_SCHEMA,
    create_default_project_data,
    upgrade_project_data,
    get_project_config,
)
from vimini.agent.chat import ChatSession
from vimini import config as vimini_config


class MockBuffer(list):
    def __init__(self, initial=None, number=1, name=""):
        super().__init__(initial or [])
        self.number = number
        self.name = name
        self.options = {}
        self.vars = {}


def assert_process_terminated(pid, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


class DummyIntegerSchema:
    """Temporarily registers an integer option with custom bounds."""

    def __init__(self, key, bounds):
        self.key = key
        self.bounds = bounds

    def __enter__(self):
        PROJECT_CONFIG_SCHEMA[self.key] = {
            "label": "Dummy Integer",
            "description": "Integer option for schema bound tests",
            "default": 5,
            "type": "integer",
            **self.bounds,
        }
        return self.key

    def __exit__(self, exc_type, exc, tb):
        PROJECT_CONFIG_SCHEMA.pop(self.key, None)
        return False


def test_test_timeout_schema_and_defaults():
    assert DEFAULT_TEST_TIMEOUT == 60
    assert "test-timeout" in PROJECT_CONFIG_SCHEMA
    schema = PROJECT_CONFIG_SCHEMA["test-timeout"]
    assert schema["type"] == "integer"
    assert schema["default"] == 60
    assert schema["min"] == 1
    assert schema["max"] == 3600
    assert "60" in schema["description"]

    default_data = create_default_project_data()
    assert default_data["configuration"]["test-timeout"] == 60

    upgraded = upgrade_project_data({"version": "0.1", "configuration": {}})
    assert upgraded["configuration"]["test-timeout"] == 60


def test_get_project_config_test_timeout(tmp_path):
    with patch("vimini.common.util.PROJECTS_DIR", str(tmp_path / "projects")):
        # Default when no project file exists
        assert get_project_config("test-timeout", project_name="proj1") == 60

        projects_dir = tmp_path / "projects"
        projects_dir.mkdir(exist_ok=True)
        cfg_file = projects_dir / "proj1"

        # Valid positive int
        cfg_file.write_text(
            json.dumps({"version": "0.1", "configuration": {"test-timeout": 120}}),
            encoding="utf-8",
        )
        assert get_project_config("test-timeout", project_name="proj1") == 120

        # Valid numeric string
        cfg_file.write_text(
            json.dumps({"version": "0.1", "configuration": {"test-timeout": "90"}}),
            encoding="utf-8",
        )
        assert get_project_config("test-timeout", project_name="proj1") == 90

        # Explicit None falls back to schema default
        cfg_file.write_text(
            json.dumps({"version": "0.1", "configuration": {"test-timeout": None}}),
            encoding="utf-8",
        )
        assert get_project_config("test-timeout", project_name="proj1") == 60

        # Sub-second positive float is clamped to the schema minimum of 1s
        cfg_file.write_text(
            json.dumps({"version": "0.1", "configuration": {"test-timeout": 0.5}}),
            encoding="utf-8",
        )
        assert get_project_config("test-timeout", project_name="proj1") == 1

        # Values exceeding the schema maximum are clamped to 3600s
        cfg_file.write_text(
            json.dumps({"version": "0.1", "configuration": {"test-timeout": 600000}}),
            encoding="utf-8",
        )
        assert get_project_config("test-timeout", project_name="proj1") == 3600

        # Values below the schema minimum are clamped to 1s, exactly like
        # values above the maximum are clamped to the maximum.
        for low_val in (0, -10, "0.4"):
            cfg_file.write_text(
                json.dumps(
                    {"version": "0.1", "configuration": {"test-timeout": low_val}}
                ),
                encoding="utf-8",
            )
            assert get_project_config("test-timeout", project_name="proj1") == 1

        # Unparseable values fall back to the schema default
        for bad_val in ("invalid", True):
            cfg_file.write_text(
                json.dumps(
                    {"version": "0.1", "configuration": {"test-timeout": bad_val}}
                ),
                encoding="utf-8",
            )
            assert get_project_config("test-timeout", project_name="proj1") == 60


def test_integer_bounds_come_from_schema(tmp_path):
    """Integer options must use their own schema bounds, not test-timeout's."""
    with (
        patch("vimini.common.util.PROJECTS_DIR", str(tmp_path / "projects")),
        DummyIntegerSchema("dummy-integer", {"min": 10, "max": 20}),
    ):
        projects_dir = tmp_path / "projects"
        projects_dir.mkdir(exist_ok=True)
        cfg_file = projects_dir / "proj2"

        def configured(value):
            cfg_file.write_text(
                json.dumps(
                    {"version": "0.1", "configuration": {"dummy-integer": value}}
                ),
                encoding="utf-8",
            )
            return get_project_config("dummy-integer", project_name="proj2")

        assert configured(15) == 15
        assert configured(5) == 10
        assert configured(100) == 20

    with (
        patch("vimini.common.util.PROJECTS_DIR", str(tmp_path / "projects")),
        DummyIntegerSchema("unbounded-integer", {}),
    ):
        projects_dir = tmp_path / "projects"
        projects_dir.mkdir(exist_ok=True)
        cfg_file = projects_dir / "proj3"

        def unbounded(value):
            cfg_file.write_text(
                json.dumps(
                    {"version": "0.1", "configuration": {"unbounded-integer": value}}
                ),
                encoding="utf-8",
            )
            return get_project_config("unbounded-integer", project_name="proj3")

        # No schema bounds means no timeout-specific clamping is applied
        assert unbounded(0) == 0
        assert unbounded(1000000) == 1000000


def test_vimini_config_edit_test_timeout():
    import vim

    lines = vimini_config._draw_config_listing(
        "proj", "/tmp/proj", {"test-timeout": 60}, {"version": "0.1", "files": []}
    )
    timeout_line_idx = next(
        idx for idx, line in enumerate(lines, start=1) if "test-timeout =" in line
    )
    assert "  test-timeout = 60" in lines[timeout_line_idx - 1]

    mock_buf = MockBuffer(lines, number=1, name="ViminiProjectConfig")
    mock_win = MagicMock()
    mock_win.buffer = mock_buf
    mock_win.cursor = (timeout_line_idx, 2)

    vimini_config._VIMINI_PENDING_PROJECT_CONFIG = {"test-timeout": 60}

    with (
        patch.object(vim.current, "buffer", mock_buf),
        patch.object(vim.current, "window", mock_win),
        patch("vimini.config._refresh_config_buffer") as mock_refresh,
        patch("vimini.util.display_message") as mock_display,
    ):
        # Valid positive integer update
        vim.eval.return_value = "120"
        vimini_config.edit_config_option()
        assert vimini_config._VIMINI_PENDING_PROJECT_CONFIG["test-timeout"] == 120
        assert isinstance(
            vimini_config._VIMINI_PENDING_PROJECT_CONFIG["test-timeout"], int
        )
        mock_refresh.assert_called_once()

        # Invalid values should fail validation and preserve previous value
        for bad_input in ("0", "-5", "4000", "notanumber"):
            mock_refresh.reset_mock()
            mock_display.reset_mock()
            vim.eval.return_value = bad_input
            vimini_config.edit_config_option()
            assert vimini_config._VIMINI_PENDING_PROJECT_CONFIG["test-timeout"] == 120
            mock_refresh.assert_not_called()
            assert any(
                "must be a positive integer between 1 and 3600" in str(call)
                for call in mock_display.call_args_list
            )

        # Empty input cancels edit and preserves current value
        mock_refresh.reset_mock()
        vim.eval.return_value = ""
        vimini_config.edit_config_option()
        assert vimini_config._VIMINI_PENDING_PROJECT_CONFIG["test-timeout"] == 120
        mock_refresh.assert_not_called()

        # 'd' clears to None
        mock_refresh.reset_mock()
        vimini_config.clear_config_option()
        assert vimini_config._VIMINI_PENDING_PROJECT_CONFIG["test-timeout"] is None
        mock_refresh.assert_called_once()


def test_vimini_config_edit_integer_uses_schema_bounds():
    """Editing an integer option validates against that option's own bounds."""
    import vim

    with DummyIntegerSchema("dummy-integer", {"min": 10, "max": 20}):
        lines = vimini_config._draw_config_listing(
            "proj", "/tmp/proj", {"dummy-integer": 12}, {"version": "0.1", "files": []}
        )
        line_idx = next(
            idx for idx, line in enumerate(lines, start=1) if "dummy-integer =" in line
        )

        mock_buf = MockBuffer(lines, number=1, name="ViminiProjectConfig")
        mock_win = MagicMock()
        mock_win.buffer = mock_buf
        mock_win.cursor = (line_idx, 2)

        vimini_config._VIMINI_PENDING_PROJECT_CONFIG = {"dummy-integer": 12}

        with (
            patch.object(vim.current, "buffer", mock_buf),
            patch.object(vim.current, "window", mock_win),
            patch("vimini.config._refresh_config_buffer"),
            patch("vimini.util.display_message") as mock_display,
        ):
            # Inside the schema range: accepted
            vim.eval.return_value = "15"
            vimini_config.edit_config_option()
            assert vimini_config._VIMINI_PENDING_PROJECT_CONFIG["dummy-integer"] == 15

            # Outside the schema range: rejected with the schema bounds in the message
            for bad_input in ("5", "500"):
                mock_display.reset_mock()
                vim.eval.return_value = bad_input
                vimini_config.edit_config_option()
                assert (
                    vimini_config._VIMINI_PENDING_PROJECT_CONFIG["dummy-integer"] == 15
                )
                assert any(
                    "must be a positive integer between 10 and 20" in str(call)
                    for call in mock_display.call_args_list
                )


def test_execute_test_code_completes_before_timeout(tmp_path):
    session = ChatSession(req_id="t1", result_queue=MagicMock())
    session.project_root = str(tmp_path)
    session.send_response = MagicMock()

    cmd = f'"{sys.executable}" -c "print(\'all tests passed\')"'
    output = session.execute_project_tool(
        "test_code", cmd, "t1", MagicMock(), timeout=5
    )

    assert "executed successfully" in output
    assert "all tests passed" in output
    sent_texts = [
        call.kwargs["result"]["text"]
        for call in session.send_response.call_args_list
        if "result" in call.kwargs and "text" in call.kwargs["result"]
    ]
    assert any("timeout: 5s" in t for t in sent_texts)
    assert any("succeeded" in t for t in sent_texts)


def test_execute_test_code_uses_configured_timeout(tmp_path):
    session = ChatSession(req_id="t2", result_queue=MagicMock())
    session.project_root = str(tmp_path)
    session.send_response = MagicMock()

    cmd = f'"{sys.executable}" -c "print(\'ok\')"'
    with patch("vimini.agent.chat.get_project_config", return_value=42) as mock_cfg:
        output = session.execute_project_tool("test_code", cmd, "t2", MagicMock())

    mock_cfg.assert_called_once_with(
        "test-timeout", start_dir=str(tmp_path), default=DEFAULT_TEST_TIMEOUT
    )
    assert "executed successfully" in output
    sent_texts = [
        call.kwargs["result"]["text"]
        for call in session.send_response.call_args_list
        if "result" in call.kwargs and "text" in call.kwargs["result"]
    ]
    assert any("timeout: 42s" in t for t in sent_texts)


def test_execute_test_code_times_out_and_terminates_child_process(tmp_path):
    session = ChatSession(req_id="t3", result_queue=MagicMock())
    session.project_root = str(tmp_path)
    session.send_response = MagicMock()

    pid_file = tmp_path / "child.pid"
    # Spawn a script that prints partial output, records its own PID, and hangs
    script = (
        f"import os, sys, time; "
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid())); "
        f"print('starting hanging test', flush=True); "
        f"time.sleep(30)"
    )
    cmd = f'"{sys.executable}" -c "{script}"'

    start = time.monotonic()
    output = session.execute_project_tool(
        "test_code", cmd, "t3", MagicMock(), timeout=0.8
    )
    elapsed = time.monotonic() - start

    assert elapsed < 6.0
    assert "timed out after 0.8 seconds" in output
    assert "terminated" in output
    assert "starting hanging test" in output

    # Verify chat UI was notified of the timeout
    sent_texts = [
        call.kwargs["result"]["text"]
        for call in session.send_response.call_args_list
        if "result" in call.kwargs and "text" in call.kwargs["result"]
    ]
    assert any("timed out" in t and "terminated" in t for t in sent_texts)

    # Verify child process is actually gone
    assert pid_file.exists()
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    if os.name == "posix":
        assert_process_terminated(child_pid)


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal handling test")
def test_execute_test_code_sigkill_fallback_for_stubborn_child(tmp_path):
    session = ChatSession(req_id="t4", result_queue=MagicMock())
    session.project_root = str(tmp_path)
    session.send_response = MagicMock()

    pid_file = tmp_path / "stubborn.pid"
    script = (
        f"import os, signal, time; "
        f"signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid())); "
        f"print('ignoring sigterm', flush=True); "
        f"time.sleep(30)"
    )
    cmd = f'"{sys.executable}" -c "{script}"'

    from vimini.agent import chat as agent_chat

    orig_terminate = agent_chat._terminate_process_tree

    def fast_terminate(proc, use_process_group=True, grace_period=2.0):
        return orig_terminate(
            proc, use_process_group=use_process_group, grace_period=0.2
        )

    with patch("vimini.agent.chat._terminate_process_tree", side_effect=fast_terminate):
        start = time.monotonic()
        output = session.execute_project_tool(
            "test_code", cmd, "t4", MagicMock(), timeout=0.8
        )
        elapsed = time.monotonic() - start

    assert elapsed < 5.0
    assert "timed out after 0.8 seconds" in output
    assert "terminated" in output
    assert "ignoring sigterm" in output

    assert pid_file.exists()
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    assert_process_terminated(child_pid)
