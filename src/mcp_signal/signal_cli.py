from __future__ import annotations

import json
import logging
import re
import subprocess
import uuid
from collections.abc import Callable
from typing import Any

from fastmcp.exceptions import ToolError

from .config import _E164_RE, SignalConfig

_log = logging.getLogger(__name__)

_PHONE_RE = re.compile(r"\+[1-9]\d{6,14}")
_STDERR_MAX_CHARS = 200
# ACI service ID, as stored in Signal Desktop for contacts whose phone number is hidden.
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")


def _redact_stderr(raw: str) -> str:
    """Truncate and redact phone numbers from signal-cli stderr before logging."""
    truncated = raw[:_STDERR_MAX_CHARS]
    if len(raw) > _STDERR_MAX_CHARS:
        truncated += " [truncated]"
    return _PHONE_RE.sub("<phone_redacted>", truncated)


def validate_recipient(recipient: str) -> None:
    if not (_E164_RE.fullmatch(recipient) or _UUID_RE.fullmatch(recipient)):
        raise SignalCLIError(
            "Invalid recipient; expected E.164 (e.g. +441234567890) or a Signal service ID UUID"
        )


_UNKNOWN_SEND = "Send outcome unknown. Check Signal before retrying to avoid duplicate messages."


class SignalCLIError(ToolError):
    """A ToolError so its (already redacted) message survives mask_error_details."""


Runner = Callable[..., subprocess.CompletedProcess[str]]


class SignalCLIClient:
    def __init__(self, config: SignalConfig, runner: Runner | None = None) -> None:
        self._config = config
        self._runner = runner or subprocess.run

    def _ensure_send_ready(self) -> None:
        if not self._config.signal_cli_available:
            raise SignalCLIError(
                "signal-cli is not available; install it or set SIGNAL_CLI_PATH explicitly"
            )
        if not self._config.signal_account:
            raise SignalCLIError("SIGNAL_ACCOUNT is required for Signal send operations")

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> Any:
        self._ensure_send_ready()
        request_id = uuid.uuid4().hex
        request = {
            "jsonrpc": "2.0",
            "method": method,
            "id": request_id,
        }
        if params:
            request["params"] = params
        try:
            proc = self._runner(
                [
                    self._config.signal_cli_path,
                    "-a",
                    self._config.signal_account,
                    "jsonRpc",
                    "--receive-mode=manual",
                ],
                input=json.dumps(request) + "\n",
                capture_output=True,
                text=True,
                timeout=self._config.jsonrpc_timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            stdout, failure = exc.stdout, "timed out"
        except UnicodeDecodeError:
            if method == "send":
                raise SignalCLIError(_UNKNOWN_SEND) from None
            raise SignalCLIError(f"signal-cli returned unreadable output for {method}") from None
        except OSError as exc:
            raise SignalCLIError("Could not start signal-cli") from exc
        else:
            stdout = proc.stdout
            failure = f"exited with status {proc.returncode}" if proc.returncode else None

        for line in (stdout or "").splitlines():
            try:
                payload = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(payload, dict) or payload.get("id") != request_id:
                continue
            if "error" in payload:
                raise SignalCLIError("signal-cli operation failed")
            if "result" in payload:
                if failure:
                    _log.warning(
                        "signal-cli %s after returning a successful response for %s",
                        failure,
                        method,
                    )
                return payload["result"]

        if method == "send":
            raise SignalCLIError(_UNKNOWN_SEND)
        if failure == "timed out":
            raise SignalCLIError(f"signal-cli timed out during {method}")
        if failure:
            _log.debug("signal-cli stderr: %s", _redact_stderr(proc.stderr.strip()))
            raise SignalCLIError("signal-cli exited with a non-zero status")
        raise SignalCLIError(f"signal-cli returned no response for method {method}")

    def _get_groups(self) -> list[dict[str, Any]]:
        groups = self._rpc("listGroups")
        if not isinstance(groups, list) or any(
            not isinstance(group, dict)
            or (group.get("name") is not None and not isinstance(group["name"], str))
            for group in groups
        ):
            raise SignalCLIError("signal-cli returned invalid group data")
        return groups

    def list_groups(self, *, query: str = "", limit: int = 50) -> list[dict[str, Any]]:
        groups = self._get_groups()
        query_lower = query.strip().lower()
        rows = []
        for group in groups:
            name = group.get("name") or ""
            if query_lower and query_lower not in name.lower():
                continue
            rows.append(
                {
                    "group_id": group.get("id"),
                    "name": name,
                    "description": group.get("description") or "",
                    "members": group.get("members") or [],
                    "admins": group.get("admins") or [],
                    "is_member": group.get("isMember", True),
                    "is_blocked": group.get("isBlocked", False),
                    "_content_type": "untrusted_user_content",
                    "_untrusted_fields": ["name", "description"],
                }
            )
        rows.sort(key=lambda item: item["name"].lower())
        return rows[:limit]

    def find_group_matches(self, chat_name: str) -> list[dict[str, Any]]:
        target = chat_name.strip().casefold()
        return [
            {"group_id": group.get("id")}
            for group in self._get_groups()
            if (group.get("name") or "").strip().casefold() == target
        ]

    def send_direct_message(self, recipient: str, message: str) -> dict[str, Any]:
        """Send to an E.164 number or an ACI UUID (signal-cli accepts both as recipient)."""
        validate_recipient(recipient)
        result = self._rpc("send", {"recipient": [recipient], "message": message})
        return _send_result("direct", recipient, result)

    def send_group_message(self, group_id: str, message: str) -> dict[str, Any]:
        result = self._rpc("send", {"groupId": group_id, "message": message})
        return _send_result("group", group_id, result)


def _send_result(target_type: str, target: str, result: Any) -> dict[str, Any]:
    if not isinstance(result, dict) or type(result.get("timestamp")) is not int:
        raise SignalCLIError(_UNKNOWN_SEND)

    outcomes = result.get("results", [])
    if not isinstance(outcomes, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("type"), str) for row in outcomes
    ):
        raise SignalCLIError(_UNKNOWN_SEND)

    submitted = sum(row["type"] == "SUCCESS" for row in outcomes)
    failed = len(outcomes) - submitted
    send_status = "submitted"
    if failed:
        send_status = "partial" if submitted else "failed"
    response = {
        "target_type": target_type,
        "target": target,
        "timestamp": result["timestamp"],
        "send_status": send_status,
    }
    if outcomes:
        response["submitted_recipient_count"] = submitted
        response["failed_recipient_count"] = failed
    return response
