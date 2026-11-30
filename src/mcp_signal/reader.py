from __future__ import annotations

from collections.abc import Iterator
from dataclasses import asdict
from datetime import datetime
from heapq import nlargest
from html import escape
from pathlib import Path
from typing import Any

import sigexport.data
from fastmcp.exceptions import ToolError
from sigexport.models import Contact, RawMessage

from .config import SignalConfig

# XML-like delimiters make untrusted text clearly distinct from system/tool context,
# which is the standard defence-in-depth approach against prompt injection.
_UNTRUSTED_OPEN = "<signal_user_content>"
_UNTRUSTED_CLOSE = "</signal_user_content>"


def _wrap_untrusted(text: str) -> str:
    """Label user text and escape markup inside the delimiters."""
    if not text:
        return text
    return f"{_UNTRUSTED_OPEN}{escape(text, quote=False)}{_UNTRUSTED_CLOSE}"


def _chat_name(contact: Contact) -> str:
    return contact.name or contact.number or "Unknown"


def _resolve_chat_id(
    contacts: dict[str, Contact], chat_name: str | None, chat_id: str | None
) -> str | None:
    if chat_name is not None and chat_id is not None:
        raise ToolError("Provide chat_name or chat_id, one at a time.")
    if chat_id is not None:
        return chat_id
    matches = [key for key, contact in contacts.items() if _chat_name(contact) == chat_name]
    if len(matches) > 1:
        raise ToolError("Multiple chats have that name. Use chat_id from list_chats.")
    return matches[0] if matches else None


def _parse_ts(raw: dict[str, Any]) -> datetime | None:
    ts = raw.get("sent_at") or raw.get("timestamp")
    if isinstance(ts, int | float):
        return datetime.fromtimestamp(ts / 1000)
    if isinstance(ts, str):
        return datetime.fromisoformat(ts)
    return None


def _is_outgoing(raw: dict[str, Any], self_id: str | None) -> bool:
    return raw.get("type") == "outgoing" or (self_id is not None and raw.get("source") == self_id)


def _build_sid_lookup(contacts: Any) -> dict[str, Any]:
    return {contact.serviceId: contact for contact in contacts.values() if contact.serviceId}


def _sender_name(
    raw: dict[str, Any],
    self_id: str | None,
    contact: Any,
    sid_lookup: dict[str, Any] | None = None,
) -> str:
    if _is_outgoing(raw, self_id):
        return "Me"
    source = raw.get("source")
    if contact.is_group and source and sid_lookup:
        sender = sid_lookup.get(source)
        if sender:
            return sender.name or sender.profile_name or sender.number or source
        return source
    return contact.name or contact.number or "Unknown"


def _format_message(
    chat_name: str,
    raw: dict[str, Any],
    self_id: str | None,
    contact: Any,
    sid_lookup: dict[str, Any] | None = None,
    source_dir: Path | None = None,
    *,
    chat_id: str | None = None,
) -> dict[str, Any]:
    dt = _parse_ts(raw)
    body = raw.get("body", "") or ""
    quote = raw.get("quote")
    attachments: list[dict[str, Any]] = [
        {
            "file_name": _wrap_untrusted(a.get("fileName") or ""),
            "content_type": a.get("contentType") or "",
            "size": str(a["size"]) if a.get("size") is not None else "",
            "encrypted_path": str(
                source_dir / "attachments.noindex" / str(a.get("path", "")).replace("\\", "/")
            ) if a.get("path") and source_dir else "",
            "local_key": a.get("localKey") or "",
            # Signal Desktop sets AttachmentFlags.VOICE_MESSAGE (1) on voice notes.
            "is_voice_note": bool(int(a.get("flags") or 0) & 1),
        }
        for a in (raw.get("attachments") or [])
    ] if raw.get("attachments") else []
    return {
        "chat_id": chat_id,
        "chat_name": chat_name,
        "date": dt.isoformat() if dt else "",
        "sender": _sender_name(raw, self_id, contact, sid_lookup),
        "body": _wrap_untrusted(body),
        "quote": (
            {**quote, "text": _wrap_untrusted(quote["text"])}
            if isinstance(quote, dict) and quote.get("text")
            else quote or ""
        ),
        "sticker": raw.get("sticker", "") or "",
        "reactions": raw.get("reactions", []) or [],
        "attachments": attachments,
        "_content_type": "untrusted_user_content",
        "_untrusted_fields": [
            "chat_name", "sender", "body", "quote", "sticker", "reactions", "attachments",
        ],
    }


class DesktopReader:
    def __init__(self, config: SignalConfig) -> None:
        self._config = config

    @property
    def database_available(self) -> bool:
        return (self._config.source_dir / "sql" / "db.sqlite").is_file()

    def _fetch_data(
        self,
        *,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> tuple[Any, Any, Any]:
        if not self.database_available:
            raise ToolError(
                "Signal Desktop database (sql/db.sqlite) was not found. "
                "Open Signal Desktop or set SIGNAL_DATA_DIR to its data directory."
            )
        cursor = sigexport.data.get_signal_database(
            self._config.source_dir,
            password=self._config.signal_db_password,
            key=self._config.signal_db_key,
        )
        try:
            return sigexport.data.fetch_data(
                source_dir=self._config.source_dir,
                c=cursor,
                chats="",
                include_empty=False,
                include_disappearing=True,
                start_date=start_date,
                end_date=end_date,
            )
        finally:
            cursor.close()
            cursor.connection.close()

    def _prepare_fetch_data(
        self, **kwargs: Any
    ) -> tuple[Any, Any, str | None, dict[str, Any]]:
        convos, contacts, self_contact = self._fetch_data(**kwargs)
        self_id = self_contact.serviceId if self_contact else None
        return convos, contacts, self_id, _build_sid_lookup(contacts)

    def list_chats(self, query: str = "", limit: int = 50) -> list[dict[str, Any]]:
        convos, contacts, self_id, sid_lookup = self._prepare_fetch_data()
        query_lower = query.strip().lower()
        rows: list[dict[str, Any]] = []
        for chat_id, messages in convos.items():
            contact = contacts.get(chat_id)
            if not contact:
                continue
            name = _chat_name(contact)
            number = contact.number or ""
            if (
                query_lower
                and query_lower not in name.lower()
                and query_lower not in number.lower()
            ):
                continue
            row: dict[str, Any] = {
                "chat_id": chat_id,
                "name": name,
                "number": number,
                "service_id": contact.serviceId,
                "is_group": contact.is_group,
                "total_messages": len(messages),
                "last_message_date": "",
                "last_message_sender": "",
                "last_message_body": "",
                "_content_type": "untrusted_user_content",
                "_untrusted_fields": ["name", "last_message_sender", "last_message_body"],
            }
            if messages:
                latest = max(messages, key=lambda message: message.get_ts())
                raw = asdict(latest)
                dt = _parse_ts(raw)
                row["last_message_date"] = dt.isoformat() if dt else ""
                row["last_message_sender"] = _sender_name(raw, self_id, contact, sid_lookup)
                row["last_message_body"] = _wrap_untrusted(raw.get("body", "") or "")
            rows.append(row)
        rows.sort(key=lambda item: item["last_message_date"], reverse=True)
        return rows[:limit]

    def list_local_groups(self, query: str = "", limit: int = 50) -> list[dict[str, Any]]:
        groups = [chat for chat in self.list_chats(query=query, limit=10_000) if chat["is_group"]]
        for group in groups:
            group["group_id"] = None
        return groups[:limit]

    def chat_activity(self, limit: int = 50) -> list[dict[str, Any]]:
        convos, contacts, self_id, sid_lookup = self._prepare_fetch_data()
        rows: list[dict[str, Any]] = []
        for chat_id, messages in convos.items():
            contact = contacts.get(chat_id)
            if not contact or not messages:
                continue

            sorted_messages = sorted(messages, key=lambda message: message.get_ts(), reverse=True)
            latest_raw = asdict(sorted_messages[0])
            last_dt = _parse_ts(latest_raw)

            last_reply_dt: datetime | None = None
            unanswered = 0
            for message in sorted_messages:
                raw = asdict(message)
                if _is_outgoing(raw, self_id):
                    last_reply_dt = _parse_ts(raw)
                    break
                unanswered += 1

            rows.append(
                {
                    "chat_id": chat_id,
                    "name": contact.name,
                    "number": contact.number,
                    "is_group": contact.is_group,
                    "total_messages": len(messages),
                    "last_message_date": last_dt.isoformat() if last_dt else "",
                    "last_message_sender": _sender_name(
                        latest_raw,
                        self_id,
                        contact,
                        sid_lookup,
                    ),
                    "last_reply_date": last_reply_dt.isoformat() if last_reply_dt else "",
                    "unanswered_count": unanswered,
                    "_content_type": "untrusted_user_content",
                    "_untrusted_fields": ["name", "last_message_sender"],
                }
            )
        rows.sort(key=lambda item: item["last_message_date"], reverse=True)
        return rows[:limit]

    def read_messages(
        self,
        chat_name: str | None = None,
        *,
        chat_id: str | None = None,
        limit: int = 20,
        offset: int = 0,
        after: str | None = None,
        before: str | None = None,
    ) -> list[dict[str, Any]]:
        if chat_name is None and chat_id is None:
            raise ToolError("Provide chat_name or chat_id from list_chats.")
        try:
            start_date = datetime.fromisoformat(after) if after else None
            end_date = datetime.fromisoformat(before) if before else None
        except ValueError as exc:
            raise ToolError("Use ISO 8601 dates for after and before.") from exc
        convos, contacts, self_id, sid_lookup = self._prepare_fetch_data(
            start_date=start_date, end_date=end_date
        )
        selected = _resolve_chat_id(contacts, chat_name, chat_id)
        if selected is None or selected not in contacts:
            return []
        contact = contacts[selected]
        messages = sorted(
            convos.get(selected, ()), key=lambda message: message.get_ts(), reverse=True
        )
        end = offset + limit if limit else len(messages)
        return [
            _format_message(
                _chat_name(contact), asdict(message), self_id, contact, sid_lookup,
                source_dir=self._config.source_dir, chat_id=selected,
            )
            for message in messages[offset:end]
        ]

    def search_messages(
        self,
        query: str,
        *,
        chat_name: str | None = None,
        chat_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        convos, contacts, self_id, sid_lookup = self._prepare_fetch_data()
        query_lower = query.lower()
        if chat_name is not None or chat_id is not None:
            selected = _resolve_chat_id(contacts, chat_name, chat_id)
            if selected is None:
                return []
            chat_ids = [selected]
        else:
            chat_ids = convos.keys()

        def matches() -> Iterator[tuple[str, Contact, RawMessage]]:
            for key in chat_ids:
                contact = contacts.get(key)
                if not contact:
                    continue
                for message in convos.get(key, ()):
                    if query_lower in (message.body or "").lower():
                        yield key, contact, message

        newest = nlargest(limit, matches(), key=lambda match: match[2].get_ts())
        return [
            _format_message(
                _chat_name(contact), asdict(message), self_id, contact, sid_lookup,
                source_dir=self._config.source_dir, chat_id=key,
            )
            for key, contact, message in newest
        ]

    def find_direct_chat_matches(self, chat_name: str) -> list[dict[str, Any]]:
        target = chat_name.strip().casefold()
        convos, contacts, _ = self._fetch_data()
        matches = []
        for chat_id in convos:
            contact = contacts.get(chat_id)
            if not contact or contact.is_group:
                continue
            name = _chat_name(contact)
            if name.strip().casefold() == target:
                matches.append(
                    {"name": name, "number": contact.number, "service_id": contact.serviceId}
                )
        return matches
