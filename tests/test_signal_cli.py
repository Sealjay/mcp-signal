from __future__ import annotations

import json
import subprocess

import pytest
from conftest import make_config

from mcp_signal.signal_cli import SignalCLIClient, SignalCLIError, _redact_stderr


def runner_success(command, *, input, capture_output, text, timeout, check):
    del capture_output, text, timeout, check
    assert command == ["/bin/echo", "-a", "+44123", "jsonRpc", "--receive-mode=manual"]
    request = json.loads(input.strip())
    if request["method"] == "listGroups":
        payload = {
            "jsonrpc": "2.0",
            "id": request["id"],
            "result": [{"id": "group-1", "name": "Weekend Plans", "members": ["+44111"]}],
        }
    else:
        payload = {"jsonrpc": "2.0", "id": request["id"], "result": {"timestamp": 12345}}
    return subprocess.CompletedProcess([], 0, stdout=json.dumps(payload) + "\n", stderr="")


def test_list_groups_filters_by_query():
    client = SignalCLIClient(make_config(), runner=runner_success)
    groups = client.list_groups(query="weekend")
    assert groups == [
        {
            "group_id": "group-1",
            "name": "Weekend Plans",
            "description": "",
            "members": ["+44111"],
            "admins": [],
            "is_member": True,
            "is_blocked": False,
            "_content_type": "untrusted_user_content",
            "_untrusted_fields": ["name", "description"],
        }
    ]


def test_send_direct_message_returns_timestamp():
    client = SignalCLIClient(make_config(), runner=runner_success)
    result = client.send_direct_message("+441234567890", "Hello")
    assert result["target_type"] == "direct"
    assert result["timestamp"] == 12345


def runner_error(command, *, input, capture_output, text, timeout, check):
    del command, input, capture_output, text, timeout, check
    return subprocess.CompletedProcess([], 1, stdout="", stderr="boom")


def test_rpc_raises_on_non_zero_exit():
    client = SignalCLIClient(make_config(), runner=runner_error)
    with pytest.raises(SignalCLIError, match="signal-cli exited with a non-zero status"):
        client.list_groups()


def test_rpc_preserves_success_before_shutdown_crash(caplog):
    def runner(command, **kwargs):
        request = json.loads(kwargs["input"])
        return subprocess.CompletedProcess(
            command, -6,
            stdout=json.dumps({"id": request["id"], "result": {"timestamp": 12345}}),
            stderr="Fatal error: java.lang.InterruptedException",
        )

    client = SignalCLIClient(make_config(), runner=runner)
    result = client.send_direct_message("+441234567890", "Hello")
    assert result["timestamp"] == 12345
    assert "exited with status -6 after returning a successful response" in caplog.text


def test_rpc_error_is_not_success_when_process_also_crashes():
    def runner(command, **kwargs):
        request = json.loads(kwargs["input"])
        return subprocess.CompletedProcess(
            command, -6,
            stdout=json.dumps({"id": request["id"], "error": {"message": "failed"}}),
            stderr="shutdown failed",
        )

    client = SignalCLIClient(make_config(), runner=runner)
    with pytest.raises(SignalCLIError, match="signal-cli operation failed"):
        client.list_groups()


def test_rpc_unrelated_response_does_not_hide_process_failure():
    def runner(command, **kwargs):
        return subprocess.CompletedProcess(
            command, -6,
            stdout=json.dumps({"id": "unrelated", "result": {"timestamp": 12345}}),
            stderr="shutdown failed",
        )

    client = SignalCLIClient(make_config(), runner=runner)
    with pytest.raises(SignalCLIError, match="signal-cli exited with a non-zero status"):
        client.list_groups()


def test_rpc_missing_result_does_not_hide_process_failure():
    def runner(command, **kwargs):
        request = json.loads(kwargs["input"])
        return subprocess.CompletedProcess(
            command, -6, stdout=json.dumps({"id": request["id"]}), stderr="shutdown failed",
        )

    client = SignalCLIClient(make_config(), runner=runner)
    with pytest.raises(SignalCLIError, match="signal-cli exited with a non-zero status"):
        client.list_groups()


def test_send_preserves_acknowledgement_and_limits_partial_result_details_after_timeout(caplog):
    def runner(command, **kwargs):
        request = json.loads(kwargs["input"])
        payload = {
            "id": request["id"],
            "result": {
                "timestamp": 12345,
                "results": [
                    {"type": "SUCCESS", "recipientAddress": "dummy-recipient"},
                    {"type": "RATE_LIMIT_FAILURE", "token": "dummy-challenge"},
                ],
            },
        }
        raise subprocess.TimeoutExpired(command, 1, output=json.dumps(payload).encode())

    cli = SignalCLIClient(make_config(), runner=runner)
    assert cli.send_group_message("local-fixture-group", "Hello") == {
        "target_type": "group",
        "target": "local-fixture-group",
        "timestamp": 12345,
        "send_status": "partial",
        "submitted_recipient_count": 1,
        "failed_recipient_count": 1,
    }
    assert "timed out after returning a successful response" in caplog.text
    assert "dummy-challenge" not in caplog.text


def test_timeout_without_complete_acknowledgement_warns_before_retry():
    def runner(command, **kwargs):
        request = json.loads(kwargs["input"])
        incomplete = json.dumps({"id": request["id"], "result": {"timestamp": 12345}})[:-1]
        raise subprocess.TimeoutExpired(command, 1, output=incomplete.encode())

    cli = SignalCLIClient(make_config(), runner=runner)
    with pytest.raises(SignalCLIError, match="Send outcome unknown. Check Signal before retrying"):
        cli.send_direct_message("+441234567890", "Hello")
    with pytest.raises(SignalCLIError, match="timed out during listGroups"):
        cli.list_groups()


def test_unreadable_send_response_warns_before_retry():
    def runner(command, **kwargs):
        raise UnicodeDecodeError("utf-8", bytes([255]), 0, 1, "invalid start byte")

    cli = SignalCLIClient(make_config(), runner=runner)
    with pytest.raises(SignalCLIError, match="Send outcome unknown. Check Signal before retrying"):
        cli.send_direct_message("+441234567890", "Hello")
    with pytest.raises(SignalCLIError, match="unreadable output for listGroups"):
        cli.list_groups()


# --- stderr redaction ---

def test_redact_stderr_removes_phone_numbers():
    raw = "Error sending to +441234567890: connection refused"
    result = _redact_stderr(raw)
    assert "+441234567890" not in result
    assert "<phone_redacted>" in result


def test_redact_stderr_truncates_long_output():
    long = "x" * 500
    result = _redact_stderr(long)
    assert len(result) <= 220  # 200 chars + "[truncated]"
    assert "[truncated]" in result


def test_redact_stderr_preserves_short_benign_output():
    msg = "timeout waiting for response"
    assert _redact_stderr(msg) == msg


def runner_error_with_phone(command, *, input, capture_output, text, timeout, check):
    del command, input, capture_output, text, timeout, check
    return subprocess.CompletedProcess(
        [], 1, stdout="", stderr="Failed for account +441234567890 bad token"
    )


def test_rpc_stderr_is_redacted_in_log(caplog):
    import logging
    client = SignalCLIClient(make_config(), runner=runner_error_with_phone)
    with caplog.at_level(logging.DEBUG, logger="mcp_signal.signal_cli"):
        with pytest.raises(SignalCLIError):
            client.list_groups()
    log_text = " ".join(caplog.messages)
    assert "+441234567890" not in log_text
    assert "<phone_redacted>" in log_text
