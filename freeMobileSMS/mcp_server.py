"""MCP server exposing Free Mobile SMS sending tools via FastMCP."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from mcp.server.fastmcp import FastMCP

from .client import FreeMobileTxtMe, sanitize_for_free_mobile_sms

logger = logging.getLogger(__name__)

DEFAULT_LANG = "fr"
DEFAULT_TIMEOUT = 10
RATE_LIMIT_DELAY_SECONDS = 0.5

_TRUTHY_VALUES = {"1", "true", "yes", "on"}

_last_sent_at: dict[str, float] = {}
_rate_limit_lock = threading.Lock()

mcp = FastMCP("freeMobileSMS")


@dataclass(frozen=True)
class Recipient:
    """A configured Free Mobile SMS recipient."""

    user: str
    password: str = field(repr=False)
    lang: str = DEFAULT_LANG
    name: str | None = None


def is_sms_disabled() -> bool:
    """Return True when SMS sending is globally disabled via SMS_DISABLED."""
    return os.environ.get("SMS_DISABLED", "").strip().lower() in _TRUTHY_VALUES


def mask_user_id(user_id: str) -> str:
    """Mask a Free Mobile user ID so secrets/identifiers are not exposed in full."""
    if not user_id:
        return ""
    if len(user_id) <= 4:
        return "*" * len(user_id)
    return ("*" * (len(user_id) - 4)) + user_id[-4:]


def _wait_for_rate_limit(user: str) -> None:
    """Enforce per-account rate limiting across consecutive and concurrent sends."""
    with _rate_limit_lock:
        prev_sent = _last_sent_at.get(user)
        now = time.monotonic()
        remaining = RATE_LIMIT_DELAY_SECONDS - (now - prev_sent) if prev_sent is not None else 0.0
        _last_sent_at[user] = now + max(remaining, 0.0)
    if remaining > 0:
        time.sleep(remaining)


def _record_sent_time(user: str) -> None:
    """Record completion timestamp without moving a reserved future slot backwards."""
    with _rate_limit_lock:
        _last_sent_at[user] = max(_last_sent_at.get(user, 0.0), time.monotonic())


def _normalize_lang(lang: str | None) -> str:
    if not lang:
        return DEFAULT_LANG
    return lang.strip().lower() or DEFAULT_LANG


def _normalize_name(name: str | None) -> str | None:
    if not name:
        return None
    stripped = name.strip()
    return stripped or None


def _get_timeout() -> int:
    raw = os.environ.get("SMS_TIMEOUT", "").strip()
    if not raw:
        return DEFAULT_TIMEOUT
    try:
        timeout = int(raw)
        return timeout if timeout > 0 else DEFAULT_TIMEOUT
    except ValueError:
        return DEFAULT_TIMEOUT


def _parse_recipients_json(raw: str) -> list[Recipient]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid FREE_MOBILE_RECIPIENTS JSON: {exc.msg}") from exc

    if not isinstance(data, list):
        raise ValueError("FREE_MOBILE_RECIPIENTS JSON must be an array of objects")

    recipients: list[Recipient] = []
    for idx, entry in enumerate(data):
        if not isinstance(entry, dict):
            raise ValueError(f"Recipient entry at index {idx} must be an object")

        raw_user = entry.get("user")
        raw_pass = entry.get("pass")
        if not isinstance(raw_user, str) or not raw_user.strip():
            raise ValueError(f"Recipient entry at index {idx} requires non-empty string 'user'")
        if not isinstance(raw_pass, str) or not raw_pass.strip():
            raise ValueError(f"Recipient entry at index {idx} requires non-empty string 'pass'")

        raw_lang = entry.get("lang")
        if raw_lang is not None and not isinstance(raw_lang, str):
            raise ValueError(f"Recipient entry at index {idx} field 'lang' must be a string")

        raw_name = entry.get("name")
        if raw_name is not None and not isinstance(raw_name, str):
            raise ValueError(f"Recipient entry at index {idx} field 'name' must be a string")

        recipients.append(
            Recipient(
                user=raw_user.strip(),
                password=raw_pass.strip(),
                lang=_normalize_lang(raw_lang),
                name=_normalize_name(raw_name),
            )
        )
    return recipients


def _parse_recipients_csv(raw: str) -> list[Recipient]:
    recipients: list[Recipient] = []
    for idx, item in enumerate(raw.split(",")):
        entry = item.strip()
        if not entry:
            continue
        parts = [part.strip() for part in entry.split(":", 3)]
        if len(parts) < 2 or not parts[0] or not parts[1]:
            raise ValueError(
                f"Recipient entry at index {idx} must be formatted as "
                "USER:PASS, USER:PASS:LANG, or USER:PASS:LANG:NAME"
            )
        lang = _normalize_lang(parts[2] if len(parts) >= 3 else None)
        name = _normalize_name(parts[3] if len(parts) == 4 else None)
        recipients.append(Recipient(user=parts[0], password=parts[1], lang=lang, name=name))
    return recipients


def load_recipients() -> list[Recipient]:
    """Load recipients from environment variables.

    Precedence:
    1. ``FREE_MOBILE_RECIPIENTS`` as JSON array
       ``[{"user": ..., "pass": ..., "lang": ..., "name": ...}]``
       or comma-separated ``USER:PASS:LANG:NAME`` (``:LANG`` defaults to ``fr``,
       ``:NAME`` is optional).
    2. Single-user fallback: ``FREE_MOBILE_USER`` + ``FREE_MOBILE_PASS`` (or ``FREE_MOBILE_KEY``),
       with language from ``SMS_LANG`` (default ``fr``).
    """
    raw_recipients = os.environ.get("FREE_MOBILE_RECIPIENTS", "").strip()
    if raw_recipients:
        if raw_recipients.startswith("["):
            return _parse_recipients_json(raw_recipients)
        return _parse_recipients_csv(raw_recipients)

    user = os.environ.get("FREE_MOBILE_USER", "").strip()
    password = (
        os.environ.get("FREE_MOBILE_PASS", "").strip()
        or os.environ.get("FREE_MOBILE_KEY", "").strip()
    )
    if user and password:
        lang = _normalize_lang(os.environ.get("SMS_LANG"))
        return [Recipient(user=user, password=password, lang=lang)]

    return []


def _select_recipients(
    recipients: list[Recipient],
    recipient_filter: str | None,
) -> list[tuple[int, Recipient]]:
    indexed = list(enumerate(recipients))
    if recipient_filter is None:
        return indexed

    target = recipient_filter.strip()
    if not target or target.lower() == "all":
        return indexed

    target_lower = target.lower()

    # Match by alias/name first (case-insensitive) — exact user ID matching is intentionally
    # disallowed to avoid user ID probing and raw IDs in prompts.
    name_matches = [(i, r) for i, r in indexed if r.name and r.name.lower() == target_lower]
    if name_matches:
        return name_matches

    if target.isascii() and target.isdigit():
        idx = int(target)
        if 0 <= idx < len(recipients):
            return [(idx, recipients[idx])]
        return []

    return [(i, r) for i, r in indexed if r.lang.lower() == target_lower]


def _resolve_status(sent: int, failed: int) -> str:
    if sent > 0 and failed == 0:
        return "sent"
    if sent > 0 and failed > 0:
        return "partial"
    return "failed"


@mcp.tool()
def list_recipients() -> dict[str, Any]:
    """List configured SMS recipients with masked user IDs only (never exposes secrets).

    Returns ``{"status": "ok", "recipients": [...]}`` on success, or
    ``{"status": "error", "error": ..., "recipients": []}`` on malformed configuration.
    """
    try:
        recipients = load_recipients()
    except (json.JSONDecodeError, ValueError) as exc:
        return {
            "status": "error",
            "error": f"Invalid recipient configuration: {exc}",
            "recipients": [],
        }

    return {
        "status": "ok",
        "recipients": [
            {
                "index": idx,
                "name": recipient.name,
                "lang": recipient.lang,
                "user_id": mask_user_id(recipient.user),
            }
            for idx, recipient in enumerate(recipients)
        ],
    }


@mcp.tool()
def send_sms(
    message: str,
    recipient: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Send a sanitized SMS to all configured recipients or a filtered subset.

    Args:
        message: Text message to sanitize and send.
        recipient: Optional filter — ``"all"``, recipient alias/name (case-insensitive),
            0-based recipient index, or language code (e.g. ``"fr"``, ``"th"``).
            Raw user ID matching is intentionally not supported.
        dry_run: When True, sanitize and resolve recipients without making HTTP calls.
    """
    disabled = is_sms_disabled()
    sanitized = sanitize_for_free_mobile_sms(message)
    if not sanitized:
        return {
            "status": "error",
            "error": "Message is empty after sanitization",
            "dry_run": dry_run,
            "disabled": disabled,
            "message": "",
            "sent": 0,
            "failed": 0,
            "results": [],
        }

    try:
        recipients = load_recipients()
    except (json.JSONDecodeError, ValueError) as exc:
        return {
            "status": "error",
            "error": f"Invalid recipient configuration: {exc}",
            "dry_run": dry_run,
            "disabled": disabled,
            "message": sanitized,
            "sent": 0,
            "failed": 0,
            "results": [],
        }

    if not recipients:
        return {
            "status": "no_recipients",
            "dry_run": dry_run,
            "disabled": disabled,
            "message": sanitized,
            "sent": 0,
            "failed": 0,
            "results": [],
        }

    selected = _select_recipients(recipients, recipient)
    if not selected:
        return {
            "status": "recipient_not_found",
            "dry_run": dry_run,
            "disabled": disabled,
            "message": sanitized,
            "sent": 0,
            "failed": 0,
            "results": [],
        }

    if disabled or dry_run:
        skip_status = "disabled" if disabled else "dry_run"
        return {
            "status": skip_status,
            "dry_run": dry_run,
            "disabled": disabled,
            "message": sanitized,
            "sent": 0,
            "failed": 0,
            "results": [
                {
                    "index": idx,
                    "name": r.name,
                    "lang": r.lang,
                    "user_id": mask_user_id(r.user),
                    "status": skip_status,
                    "ok": True,
                }
                for idx, r in selected
            ],
        }

    timeout = _get_timeout()
    results: list[dict[str, Any]] = []
    sent = 0
    failed = 0

    for idx, r in selected:
        _wait_for_rate_limit(r.user)

        error_msg: str | None = None
        try:
            client = FreeMobileTxtMe(
                free_mobile_user=r.user,
                free_mobile_pass=r.password,
                timeout=timeout,
            )
            ok = client.send_message(sanitized, sanitize=True)
        except Exception as exc:
            logger.error(
                "Unexpected error sending SMS to recipient %d (%s): %s",
                idx,
                mask_user_id(r.user),
                type(exc).__name__,
            )
            ok = False
            error_msg = f"Unexpected error: {type(exc).__name__}"
        finally:
            _record_sent_time(r.user)

        if ok:
            sent += 1
        else:
            failed += 1

        entry: dict[str, Any] = {
            "index": idx,
            "name": r.name,
            "lang": r.lang,
            "user_id": mask_user_id(r.user),
            "status": "sent" if ok else "failed",
            "ok": ok,
        }
        if error_msg is not None:
            entry["error"] = error_msg
        results.append(entry)

    return {
        "status": _resolve_status(sent, failed),
        "dry_run": False,
        "disabled": False,
        "message": sanitized,
        "sent": sent,
        "failed": failed,
        "results": results,
    }


def main() -> None:
    """Run the Free Mobile SMS MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
