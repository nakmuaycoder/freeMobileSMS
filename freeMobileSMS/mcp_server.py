"""MCP server exposing Free Mobile SMS sending tools via FastMCP."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any

from mcp.server.fastmcp import FastMCP

from .client import FreeMobileTxtMe

DEFAULT_LANG = "fr"
DEFAULT_MAX_SMS_LENGTH = 999
DEFAULT_TIMEOUT = 10
RATE_LIMIT_DELAY_SECONDS = 0.5

# Strip 4-byte UTF-8 supplementary-plane chars (most emojis), common BMP emoji/symbol
# ranges, zero-width joiners, combining keycaps, and variation selectors.
# Preserves Latin/French accents, Thai (U+0E00-U+0E7F), digits, and standard punctuation.
_UNSUPPORTED_CHARS_RE = re.compile(r"[\U00010000-\U0010FFFF\u2600-\u27BF\u200D\u20E3\uFE0E\uFE0F]")
_MULTIPLE_NEWLINES_RE = re.compile(r"\n{2,}")
_HORIZONTAL_SPACES_RE = re.compile(r"[ \t]{2,}")

_TRUTHY_VALUES = {"1", "true", "yes", "on"}

mcp = FastMCP("freeMobileSMS")


@dataclass(frozen=True)
class Recipient:
    """A configured Free Mobile SMS recipient."""

    user: str
    password: str = field(repr=False)
    lang: str = DEFAULT_LANG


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


def sanitize_for_free_mobile_sms(
    message: str,
    max_length: int = DEFAULT_MAX_SMS_LENGTH,
) -> str:
    """Sanitize text for Free Mobile SMS API stability.

    - Normalizes line endings and collapses consecutive newlines to a single newline.
    - Removes 4-byte unicode characters / emojis and variation selectors / ZWJs.
    - Collapses repeated horizontal spaces left by stripped characters.
    - Safely truncates messages exceeding ``max_length``.
    """
    if not message:
        return ""

    cleaned = message.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _UNSUPPORTED_CHARS_RE.sub("", cleaned)

    lines = [_HORIZONTAL_SPACES_RE.sub(" ", line).strip() for line in cleaned.split("\n")]
    cleaned = "\n".join(line for line in lines if line)
    cleaned = _MULTIPLE_NEWLINES_RE.sub("\n", cleaned).strip()

    if max_length > 0 and len(cleaned) > max_length:
        if max_length <= 3:
            return cleaned[:max_length]
        return cleaned[: max_length - 3].rstrip() + "..."

    return cleaned


def _normalize_lang(lang: str | None) -> str:
    if not lang:
        return DEFAULT_LANG
    return lang.strip().lower() or DEFAULT_LANG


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
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ValueError("FREE_MOBILE_RECIPIENTS JSON must be an array of objects")

    recipients: list[Recipient] = []
    for idx, entry in enumerate(data):
        if not isinstance(entry, dict):
            raise ValueError(f"Recipient entry at index {idx} must be an object")
        user = str(entry.get("user", "")).strip()
        password = str(entry.get("pass", "")).strip()
        if not user or not password:
            raise ValueError(f"Recipient entry at index {idx} requires non-empty 'user' and 'pass'")
        lang = _normalize_lang(entry.get("lang"))
        recipients.append(Recipient(user=user, password=password, lang=lang))
    return recipients


def _parse_recipients_csv(raw: str) -> list[Recipient]:
    recipients: list[Recipient] = []
    for idx, item in enumerate(raw.split(",")):
        entry = item.strip()
        if not entry:
            continue
        parts = [part.strip() for part in entry.split(":", 2)]
        if len(parts) < 2 or not parts[0] or not parts[1]:
            raise ValueError(
                f"Recipient entry at index {idx} must be formatted as USER:PASS or USER:PASS:LANG"
            )
        lang = _normalize_lang(parts[2] if len(parts) == 3 else None)
        recipients.append(Recipient(user=parts[0], password=parts[1], lang=lang))
    return recipients


def load_recipients() -> list[Recipient]:
    """Load recipients from environment variables.

    Precedence:
    1. ``FREE_MOBILE_RECIPIENTS`` as JSON array ``[{"user": ..., "pass": ..., "lang": ...}]``
       or comma-separated ``USER:PASS:LANG`` (``:LANG`` defaults to ``fr``).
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

    # Prefer exact user ID match before numeric index so numeric Free Mobile user IDs resolve.
    exact_user_matches = [(i, r) for i, r in indexed if r.user == target]
    if exact_user_matches:
        return exact_user_matches

    if target.isdigit():
        idx = int(target)
        if 0 <= idx < len(recipients):
            return [(idx, recipients[idx])]
        return []

    target_lang = target.lower()
    return [(i, r) for i, r in indexed if r.lang.lower() == target_lang]


def _resolve_status(sent: int, failed: int) -> str:
    if sent > 0 and failed == 0:
        return "sent"
    if sent > 0 and failed > 0:
        return "partial"
    return "failed"


@mcp.tool()
def list_recipients() -> list[dict[str, Any]]:
    """List configured SMS recipients with masked user IDs only (never exposes secrets)."""
    recipients = load_recipients()
    return [
        {
            "index": idx,
            "lang": recipient.lang,
            "user_id": mask_user_id(recipient.user),
        }
        for idx, recipient in enumerate(recipients)
    ]


@mcp.tool()
def send_sms(
    message: str,
    recipient: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Send a sanitized SMS to all configured recipients or a filtered subset.

    Args:
        message: Text message to sanitize and send.
        recipient: Optional filter — ``"all"``, language code (e.g. ``"fr"``, ``"th"``),
            0-based recipient index, or exact user ID.
        dry_run: When True, sanitize and resolve recipients without making HTTP calls.
    """
    sanitized = sanitize_for_free_mobile_sms(message)
    recipients = load_recipients()
    if not recipients:
        return {
            "status": "no_recipients",
            "dry_run": dry_run,
            "disabled": is_sms_disabled(),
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
            "disabled": is_sms_disabled(),
            "message": sanitized,
            "sent": 0,
            "failed": 0,
            "results": [],
        }

    disabled = is_sms_disabled()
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

    for pos, (idx, r) in enumerate(selected):
        if pos > 0:
            time.sleep(RATE_LIMIT_DELAY_SECONDS)
        client = FreeMobileTxtMe(
            free_mobile_user=r.user,
            free_mobile_pass=r.password,
            timeout=timeout,
        )
        ok = client.send_message(sanitized)
        if ok:
            sent += 1
        else:
            failed += 1
        results.append(
            {
                "index": idx,
                "lang": r.lang,
                "user_id": mask_user_id(r.user),
                "status": "sent" if ok else "failed",
                "ok": ok,
            }
        )

    return {
        "status": _resolve_status(sent, failed),
        "dry_run": False,
        "disabled": False,
        "message": sanitized,
        "sent": sent,
        "failed": failed,
        "results": results,
    }


@mcp.tool()
def send_multilang_sms(
    messages_by_lang: dict[str, str],
    dry_run: bool = False,
) -> dict[str, Any]:
    """Send localized SMS messages matching each recipient's configured language.

    Falls back to ``"fr"`` if a recipient's language is absent, or to the first
    available language in ``messages_by_lang``.
    """
    normalized_messages = {
        _normalize_lang(lang): sanitize_for_free_mobile_sms(msg)
        for lang, msg in messages_by_lang.items()
    }
    if not normalized_messages:
        return {
            "status": "error",
            "error": "messages_by_lang must not be empty",
            "dry_run": dry_run,
            "disabled": is_sms_disabled(),
            "sent": 0,
            "failed": 0,
            "results": [],
        }

    recipients = load_recipients()
    if not recipients:
        return {
            "status": "no_recipients",
            "dry_run": dry_run,
            "disabled": is_sms_disabled(),
            "sent": 0,
            "failed": 0,
            "results": [],
        }

    first_lang = next(iter(normalized_messages))
    disabled = is_sms_disabled()

    def _pick_message(recipient_lang: str) -> tuple[str, str]:
        if recipient_lang in normalized_messages:
            return recipient_lang, normalized_messages[recipient_lang]
        if DEFAULT_LANG in normalized_messages:
            return DEFAULT_LANG, normalized_messages[DEFAULT_LANG]
        return first_lang, normalized_messages[first_lang]

    if disabled or dry_run:
        skip_status = "disabled" if disabled else "dry_run"
        results = []
        for idx, r in enumerate(recipients):
            msg_lang, msg_text = _pick_message(r.lang)
            results.append(
                {
                    "index": idx,
                    "lang": r.lang,
                    "message_lang": msg_lang,
                    "user_id": mask_user_id(r.user),
                    "message": msg_text,
                    "status": skip_status,
                    "ok": True,
                }
            )
        return {
            "status": skip_status,
            "dry_run": dry_run,
            "disabled": disabled,
            "sent": 0,
            "failed": 0,
            "results": results,
        }

    timeout = _get_timeout()
    results = []
    sent = 0
    failed = 0

    for idx, r in enumerate(recipients):
        if idx > 0:
            time.sleep(RATE_LIMIT_DELAY_SECONDS)
        msg_lang, msg_text = _pick_message(r.lang)
        client = FreeMobileTxtMe(
            free_mobile_user=r.user,
            free_mobile_pass=r.password,
            timeout=timeout,
        )
        ok = client.send_message(msg_text)
        if ok:
            sent += 1
        else:
            failed += 1
        results.append(
            {
                "index": idx,
                "lang": r.lang,
                "message_lang": msg_lang,
                "user_id": mask_user_id(r.user),
                "message": msg_text,
                "status": "sent" if ok else "failed",
                "ok": ok,
            }
        )

    return {
        "status": _resolve_status(sent, failed),
        "dry_run": False,
        "disabled": False,
        "sent": sent,
        "failed": failed,
        "results": results,
    }


def main() -> None:
    """Run the Free Mobile SMS MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
