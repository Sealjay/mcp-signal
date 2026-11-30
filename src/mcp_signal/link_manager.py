from __future__ import annotations

import logging
import re
import subprocess
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .config import SignalConfig

_log = logging.getLogger(__name__)

# The pairing URI signal-cli prints on stdout while `link` waits for a scan.
# signal-cli has emitted two URI schemes across versions: the current
# `sgnl://linkdevice?...` and the older `tsdevice:/?...`. Match either so a
# version bump does not silently break QR capture.
_LINK_URI_RE = re.compile(r"((?:sgnl://linkdevice|tsdevice:/)\?[^\s]+)")
# Plain-text listAccounts lines and phone numbers in pairing diagnostics.
_PHONE_RE = re.compile(r"\+[1-9][0-9]{6,14}")
_ACCOUNT_RE = re.compile(r"Number:\s*(\+[1-9][0-9]{6,14})")

_DEVICE_NAME = "Den"
# Bound the initial account probe. Active QR polls use the worker snapshot.
_LIST_ACCOUNTS_TIMEOUT_SECONDS = 5

_GENERATING_DETAIL = "Generating pairing link…"
_AWAITING_DETAIL = "Scan in Signal → Settings → Linked devices → Link new device"

Runner = Callable[..., subprocess.CompletedProcess[str]]
Popen = Callable[..., subprocess.Popen[str]]


def _redact_pairing_diagnostics(text: str) -> str:
    text = _LINK_URI_RE.sub("[pairing link redacted]", text)
    return _PHONE_RE.sub("[phone redacted]", text)


def _error_state(detail: str) -> dict[str, Any]:
    return {"type": "setup_state", "state": "error", "detail": detail}


@dataclass(frozen=True)
class _LinkSnapshot:
    """Immutable view of the device-linking state, shared across threads."""

    state: str
    detail: str
    qr_payload: str | None = None

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "type": "setup_state",
            "state": self.state,
            "detail": self.detail,
        }
        if self.qr_payload is not None:
            result["qr_payload"] = self.qr_payload
        return result


class LinkManager:
    """Non-blocking state machine for the signal-cli device-linking flow.

    ``signal-cli link`` blocks until the phone scans the QR (which can take
    minutes), so the handler must never call it inline. The first
    ``pairing_status`` on an unlinked device spawns ``signal-cli link`` on a
    daemon thread, captures the ``sgnl://linkdevice`` URI from its stdout into a
    lock-protected snapshot, and leaves the process running. Subsequent calls
    return the cached snapshot while the link is active. After a successful
    link, the worker checks the account before reporting ``ready``.
    """

    def __init__(
        self,
        config: SignalConfig,
        runner: Runner | None = None,
        popen: Popen | None = None,
    ) -> None:
        self._config = config
        self._runner = runner or subprocess.run
        self._popen = popen or subprocess.Popen
        self._lock = threading.Lock()
        self._link_in_progress = False
        self._snapshot = _LinkSnapshot(state="awaiting_qr", detail=_GENERATING_DETAIL)

    def pairing_status(self) -> dict[str, Any]:
        """Return the current setup state and start linking when no account exists."""
        if not self._config.signal_cli_available:
            return _error_state("signal-cli is not available")

        with self._lock:
            if self._link_in_progress:
                return self._snapshot.to_dict()
            if self._snapshot.state == "error":
                # Report a completed failure to the client before another poll can retry.
                failure = self._snapshot
                self._snapshot = _LinkSnapshot(state="awaiting_qr", detail=_GENERATING_DETAIL)
                return failure.to_dict()
            self._link_in_progress = True

        try:
            account = self._check_already_linked()
            if account is not None:
                ready = _LinkSnapshot(state="ready", detail=f"Linked to {account}")
                self._complete_attempt(ready)
                return ready.to_dict()
            with self._lock:
                snapshot = _LinkSnapshot(state="awaiting_qr", detail=_GENERATING_DETAIL)
                self._snapshot = snapshot
            self._start_link_thread()
        except Exception as exc:
            detail = _redact_pairing_diagnostics(str(exc)) or "Could not check Signal pairing"
            _log.debug("pairing_status failed: %s", detail)
            ready_to_retry = _LinkSnapshot(state="awaiting_qr", detail=_GENERATING_DETAIL)
            self._complete_attempt(ready_to_retry)
            return _error_state(detail)
        return snapshot.to_dict()

    def _check_already_linked(self) -> str | None:
        """Return the configured account or the first linked account if unset."""
        try:
            proc = self._runner(
                [self._config.signal_cli_path, "listAccounts"],
                capture_output=True,
                text=True,
                timeout=_LIST_ACCOUNTS_TIMEOUT_SECONDS,
                check=False,
            )
        except (subprocess.SubprocessError, OSError, UnicodeError):
            raise RuntimeError(
                "Could not check linked accounts with signal-cli listAccounts"
            ) from None

        if proc.returncode != 0:
            raise RuntimeError("Could not check linked accounts with signal-cli listAccounts")

        lines = (proc.stdout or "").strip().splitlines()
        if not lines:
            return None
        accounts = [
            match.group(1)
            for line in lines
            if (match := _ACCOUNT_RE.fullmatch(line.strip())) is not None
        ]
        if not accounts:
            raise RuntimeError("signal-cli listAccounts returned an unexpected account list")

        configured = self._config.signal_account
        if configured is not None and configured not in accounts:
            raise RuntimeError(
                "SIGNAL_ACCOUNT is absent from signal-cli listAccounts. Check the account setting."
            )
        return configured or accounts[0]

    def _complete_attempt(self, snapshot: _LinkSnapshot) -> None:
        with self._lock:
            self._snapshot = snapshot
            self._link_in_progress = False

    def _start_link_thread(self) -> None:
        _log.info("starting Signal device link")
        thread = threading.Thread(
            target=self._run_link_background, name="signal-link", daemon=True
        )
        thread.start()

    def _run_link_background(self) -> None:
        """Thread target: run ``signal-cli link`` and track its progress."""
        try:
            # Merge stderr into stdout so signal-cli's diagnostics ride the same
            # stream we already drain (avoids a pipe-buffer deadlock) and so a
            # failure surfaces a real reason rather than a bare exit code — e.g.
            # an UnsatisfiedLinkError when libsignal cannot load on a non-glibc
            # base, which previously vanished into DEVNULL.
            proc = self._popen(
                [self._config.signal_cli_path, "link", "-n", _DEVICE_NAME],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
        except Exception as exc:
            detail = _redact_pairing_diagnostics(str(exc)) or "could not start Signal device link"
            _log.warning("failed to start Signal device link: %s", detail)
            self._complete_attempt(_LinkSnapshot(state="error", detail=detail))
            return

        recent_lines = deque(maxlen=8)
        try:
            if proc.stdout is not None:
                for raw_line in proc.stdout:
                    stripped = raw_line.strip()
                    if stripped:
                        recent_lines.append(_redact_pairing_diagnostics(stripped))
                    uri = self._read_link_uri(raw_line)
                    if uri is None:
                        continue
                    _log.info("captured Signal pairing URI")
                    with self._lock:
                        self._snapshot = _LinkSnapshot(
                            state="awaiting_qr",
                            detail=_AWAITING_DETAIL,
                            qr_payload=uri,
                        )
            returncode = proc.wait()
        except Exception as exc:
            detail = _redact_pairing_diagnostics(str(exc)) or "Signal device link failed"
            _log.warning("Signal device link reading failed: %s", detail)
            self._complete_attempt(_LinkSnapshot(state="error", detail=detail))
            return

        if returncode == 0:
            try:
                account = self._check_already_linked()
            except RuntimeError as exc:
                self._complete_attempt(_LinkSnapshot(state="error", detail=str(exc)))
                return
            if account is None:
                self._complete_attempt(_LinkSnapshot(
                    state="error",
                    detail="No account appeared in signal-cli listAccounts after linking",
                ))
                return
            _log.info("Signal device link completed")
            self._complete_attempt(_LinkSnapshot(state="ready", detail=f"Linked to {account}"))
        else:
            tail = " | ".join(recent_lines)[:200]
            _log.warning("Signal device link exited with status %s: %s", returncode, tail)
            detail = f"Signal device link did not complete: {tail}" if tail else (
                "Signal device link did not complete"
            )
            self._complete_attempt(_LinkSnapshot(state="error", detail=detail))

    def _read_link_uri(self, line: str) -> str | None:
        match = _LINK_URI_RE.search(line)
        return match.group(1) if match else None
