"""
Class for sending an SMS using Free Mobile API.
"""

import logging
import re
import urllib.parse

import requests

logger = logging.getLogger(__name__)

DEFAULT_MAX_SMS_LENGTH = 999
DEFAULT_MAX_ENCODED_LENGTH = 2000

# Strip 4-byte UTF-8 supplementary-plane chars (most emojis), common BMP emoji/symbol
# ranges (Miscellaneous Symbols & Dingbats U+2600-U+27BF), zero-width joiners,
# combining keycaps, and variation selectors.
# Preserves Latin/French accents, Thai (U+0E00-U+0E7F), digits, and standard punctuation.
_UNSUPPORTED_CHARS_RE = re.compile(r"[\U00010000-\U0010FFFF\u2600-\u27BF\u200D\u20E3\uFE0E\uFE0F]")
_HORIZONTAL_SPACES_RE = re.compile(r"[ \t]{2,}")


def _truncate_to_encoded_length(text: str, max_encoded_length: int) -> str:
    """Truncate text so its percent-encoded UTF-8 representation fits in max_encoded_length."""
    if len(urllib.parse.quote(text)) <= max_encoded_length:
        return text

    suffix = "..." if max_encoded_length > 3 else ""
    budget = max_encoded_length - len(suffix)

    lo, hi = 0, len(text)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = text[:mid].rstrip()
        if len(urllib.parse.quote(candidate)) <= budget:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1

    if best == 0:
        return ""
    return text[:best].rstrip() + suffix


def sanitize_for_free_mobile_sms(
    message: str,
    max_length: int = DEFAULT_MAX_SMS_LENGTH,
    max_encoded_length: int = DEFAULT_MAX_ENCODED_LENGTH,
) -> str:
    """Sanitize text for Free Mobile SMS API stability.

    - Normalizes line endings and drops empty lines (collapsing repeated newlines).
    - Removes 4-byte unicode characters / emojis (U+10000-U+10FFFF), Miscellaneous Symbols
      & Dingbats (U+2600-U+27BF), zero-width joiners, combining keycaps, and variation
      selectors while preserving French accents and Thai characters.
    - Collapses repeated horizontal spaces left by stripped characters.
    - Truncates messages exceeding ``max_length`` characters or ``max_encoded_length``
      percent-encoded UTF-8 characters (important for multibyte scripts like Thai).
    """
    if not message:
        return ""

    cleaned = message.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _UNSUPPORTED_CHARS_RE.sub("", cleaned)

    lines = [_HORIZONTAL_SPACES_RE.sub(" ", line).strip() for line in cleaned.split("\n")]
    cleaned = "\n".join(line for line in lines if line)

    if max_length > 0 and len(cleaned) > max_length:
        if max_length <= 3:
            cleaned = cleaned[:max_length]
        else:
            cleaned = cleaned[: max_length - 3].rstrip() + "..."

    if max_encoded_length > 0:
        cleaned = _truncate_to_encoded_length(cleaned, max_encoded_length)

    return cleaned


class FreeMobileTxtMe:
    """Object for sending a message via Free Mobile."""

    def __init__(self, free_mobile_user: str, free_mobile_pass: str, timeout: int = 10):
        """
        Initialize the FreeMobileTxtMe object.

        Args:
            free_mobile_user: Free mobile service user ID.
            free_mobile_pass: Free mobile service password.
            timeout: Request timeout in seconds. Defaults to 10.
        """
        self._user = free_mobile_user
        self._pass = free_mobile_pass
        self._url = "https://smsapi.free-mobile.fr/sendmsg"
        self._timeout = timeout

    def send_message(self, message: str, sanitize: bool = True) -> bool:
        """
        Send a text message to mobile.

        Args:
            message: Text message to send.
            sanitize: When True (default), sanitize message via
                ``sanitize_for_free_mobile_sms`` before sending.

        Returns:
            bool: True if the message was successfully sent, False otherwise.
        """
        payload = sanitize_for_free_mobile_sms(message) if sanitize else message
        if not payload:
            logger.warning("Refusing to send empty SMS message")
            return False

        # Free Mobile API is very strict and expects %20 instead of + for spaces.
        # requests uses + by default for query params, so we build the URL manually.
        encoded_user = urllib.parse.quote(self._user, safe="")
        encoded_pass = urllib.parse.quote(self._pass, safe="")
        encoded_msg = urllib.parse.quote(payload)
        url = f"{self._url}?user={encoded_user}&pass={encoded_pass}&msg={encoded_msg}"

        try:
            response = requests.get(url, timeout=self._timeout)
            response.raise_for_status()
            logger.debug("Message sent successfully")
            return True
        except requests.exceptions.HTTPError as e:
            if e.response is not None:
                logger.error(
                    f"Failed to send message: HTTP {e.response.status_code} {e.response.reason}"
                )
            else:
                logger.error("Failed to send message: HTTP error")
            return False
        except requests.exceptions.RequestException as e:
            # Never log raw exception text — it can include the full request URL with credentials.
            logger.error(f"Failed to send message: {type(e).__name__}")
            return False
