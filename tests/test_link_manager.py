from __future__ import annotations

import asyncio
import subprocess
import threading
import time

import pytest
from conftest import make_config
from fastmcp import Client

from mcp_signal.link_manager import LinkManager
from mcp_signal.server import build_server

_LINK_URI = "sgnl://linkdevice?uuid=abc123&pub_key=Zm9vYmFy"


def _accounts_runner(stdout: str):
    def runner(command, *, capture_output, text, timeout, check):
        del command, capture_output, text, timeout, check
        return subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")

    return runner


def test_pairing_status_signal_cli_missing_returns_error():
    manager = LinkManager(make_config(signal_cli_path="/no/such/signal-cli"))
    result = manager.pairing_status()
    assert result == {
        "type": "setup_state",
        "state": "error",
        "detail": "signal-cli is not available",
    }


def test_pairing_status_selects_configured_account():
    runner = _accounts_runner("Number: +447700900124\nNumber: +447700900123\n")
    manager = LinkManager(make_config(signal_account="+447700900123"), runner=runner)
    result = manager.pairing_status()
    assert result == {
        "type": "setup_state",
        "state": "ready",
        "detail": "Linked to +447700900123",
    }


def _unexpected_link(*args, **kwargs):
    pytest.fail("signal-cli link should not run")


@pytest.mark.parametrize("failure", ["nonzero", "timeout", "malformed", "different-account"])
def test_pairing_status_does_not_start_link_on_uncertain_probe(failure):
    accounts = _accounts_runner("Number: +447700900124\n")

    def runner(command, **kwargs):
        if failure == "nonzero":
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="probe failed")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, 5)
        if failure == "malformed":
            return subprocess.CompletedProcess(command, 0, stdout="unknown", stderr="")
        return accounts(command, **kwargs)

    manager = LinkManager(
        make_config(signal_account="+447700900123"), runner=runner, popen=_unexpected_link
    )
    result = manager.pairing_status()
    assert result["type"] == "setup_state"
    assert result["state"] == "error"
    assert "listAccounts" in result["detail"]
    assert "+447700900124" not in result["detail"]


class _FakeLinkProc:
    """A signal-cli link stand-in that emits the URI then blocks like a real one."""

    def __init__(self, lines: list[str], release: threading.Event) -> None:
        self._release = release
        self.stdout = self._generate(lines)

    def _generate(self, lines: list[str]):
        yield from lines
        # Mimic `signal-cli link` blocking on the phone scan: hold the stream
        # open so the process does not exit and overwrite awaiting_qr.
        self._release.wait(timeout=5)

    def wait(self) -> int:
        self._release.wait(timeout=5)
        return 0


def test_pairing_status_captures_uri_into_awaiting_qr():
    release = threading.Event()
    fake_proc = _FakeLinkProc([f"{_LINK_URI}\n"], release)

    def popen(command, *, stdout, stderr, text):
        del command, stdout, stderr, text
        return fake_proc

    def check_accounts(command, **kwargs):
        probes.append(command)
        return _accounts_runner("")(command, **kwargs)

    probes = []
    manager = LinkManager(make_config(), runner=check_accounts, popen=popen)

    # First call: no link in progress, so it starts one and reports generating.
    first = manager.pairing_status()
    assert first == {
        "type": "setup_state",
        "state": "awaiting_qr",
        "detail": "Generating pairing link…",
    }

    try:
        # Poll until the background thread captures the URI.
        result: dict | None = None
        for _ in range(100):
            result = manager.pairing_status()
            if result.get("qr_payload"):
                break
            time.sleep(0.02)

        assert result == {
            "type": "setup_state",
            "state": "awaiting_qr",
            "detail": "Scan in Signal → Settings → Linked devices → Link new device",
            "qr_payload": _LINK_URI,
        }
        assert len(probes) == 1
    finally:
        release.set()


def test_failed_link_keeps_pairing_uris_out_of_diagnostics(caplog):
    release = threading.Event()
    release.set()

    class FailedLink(_FakeLinkProc):
        def wait(self) -> int:
            return 1

    old_uri = "tsdevice:/?uuid=legacy"
    phone = "+447700900124"
    proc = FailedLink([f"{_LINK_URI} {old_uri}\n", f"Scan timed out for {phone}\n"], release)
    manager = LinkManager(make_config(), popen=lambda *args, **kwargs: proc)
    manager._run_link_background()

    snapshot = manager._snapshot.to_dict()
    assert snapshot["state"] == "error"
    assert "Scan timed out" in snapshot["detail"]
    assert "qr_payload" not in snapshot
    assert "Scan timed out" in caplog.text
    assert manager.pairing_status() == snapshot
    for value in (_LINK_URI, old_uri, phone):
        assert value not in snapshot["detail"]
        assert value not in caplog.text


def test_pairing_tool_reports_failed_verification_after_link(monkeypatch):
    release = threading.Event()
    release.set()
    process = _FakeLinkProc([f"{_LINK_URI}\n"], release)
    starts = []

    def start_link(command, **kwargs):
        starts.append(command)
        return process

    manager = LinkManager(make_config(), runner=_accounts_runner(""), popen=start_link)
    monkeypatch.setattr("mcp_signal.server.LinkManager", lambda config: manager)
    monkeypatch.setattr(manager, "_start_link_thread", manager._run_link_background)

    async def probe():
        async with Client(build_server(make_config())) as client:
            generating = await client.call_tool("pairing_status")
            assert generating.data["state"] == "awaiting_qr"
            outcome = await client.call_tool("pairing_status")
            assert outcome.data == {
                "type": "setup_state",
                "state": "error",
                "detail": "No account appeared in signal-cli listAccounts after linking",
            }
            assert len(starts) == 1
            retry = await client.call_tool("pairing_status")
            assert retry.data["state"] == "awaiting_qr"
            assert len(starts) == 2

    asyncio.run(probe())
