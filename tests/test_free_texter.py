import logging
import urllib.parse
from unittest.mock import Mock, patch

import pytest
import requests

from freeMobileSMS.client import FreeMobileTxtMe, sanitize_for_free_mobile_sms


@pytest.fixture
def free_texter():
    return FreeMobileTxtMe("test_user", "test_pass")


@patch("freeMobileSMS.client.requests.get")
def test_send_message_success(mock_get, free_texter):
    mock_response = Mock()
    mock_response.raise_for_status.return_value = None
    mock_get.return_value = mock_response

    result = free_texter.send_message("Hello, World!")

    assert result is True
    mock_get.assert_called_once_with(
        "https://smsapi.free-mobile.fr/sendmsg?user=test_user&pass=test_pass&msg=Hello%2C%20World%21",
        timeout=10,
    )


@patch("freeMobileSMS.client.requests.get")
def test_send_message_failure(mock_get, free_texter):
    mock_get.side_effect = requests.exceptions.Timeout("Timeout occurred")

    result = free_texter.send_message("Hello, World!")

    assert result is False
    mock_get.assert_called_once()


@patch("freeMobileSMS.client.requests.get")
def test_send_message_does_not_leak_credentials_in_logs(mock_get, caplog):
    texter = FreeMobileTxtMe("12345678", "super-secret-pass")
    mock_get.side_effect = requests.exceptions.ConnectionError(
        "Failed URL: https://smsapi.free-mobile.fr/sendmsg?user=12345678&pass=super-secret-pass&msg=Hi"
    )

    with caplog.at_level(logging.ERROR, logger="freeMobileSMS.client"):
        result = texter.send_message("Hi")

    assert result is False
    assert "ConnectionError" in caplog.text
    assert "super-secret-pass" not in caplog.text
    assert "pass=" not in caplog.text


@patch("freeMobileSMS.client.requests.get")
def test_send_message_url_encodes_user_and_pass(mock_get):
    texter = FreeMobileTxtMe("user&1#x", "p@ss&w#rd")
    mock_response = Mock()
    mock_response.raise_for_status.return_value = None
    mock_get.return_value = mock_response

    result = texter.send_message("Hello")

    assert result is True
    mock_get.assert_called_once_with(
        "https://smsapi.free-mobile.fr/sendmsg?user=user%261%23x&pass=p%40ss%26w%23rd&msg=Hello",
        timeout=10,
    )


@patch("freeMobileSMS.client.requests.get")
def test_send_message_custom_timeout(mock_get):
    free_texter = FreeMobileTxtMe("test_user", "test_pass", timeout=30)
    mock_response = Mock()
    mock_response.raise_for_status.return_value = None
    mock_get.return_value = mock_response

    free_texter.send_message("Hello, World!")

    mock_get.assert_called_once_with(
        "https://smsapi.free-mobile.fr/sendmsg?user=test_user&pass=test_pass&msg=Hello%2C%20World%21",
        timeout=30,
    )


@patch("freeMobileSMS.client.requests.get")
def test_send_message_empty_after_sanitization_returns_false(mock_get, free_texter):
    assert free_texter.send_message("🔥🚀") is False
    mock_get.assert_not_called()


@patch("freeMobileSMS.client.requests.get")
def test_send_message_sanitize_false_preserves_raw_message(mock_get, free_texter):
    mock_response = Mock()
    mock_response.raise_for_status.return_value = None
    mock_get.return_value = mock_response

    assert free_texter.send_message("Line 1\n\nLine 2", sanitize=False) is True
    mock_get.assert_called_once_with(
        "https://smsapi.free-mobile.fr/sendmsg?user=test_user&pass=test_pass&msg=Line%201%0A%0ALine%202",
        timeout=10,
    )


class TestSanitization:
    def test_strips_4byte_emojis_and_preserves_french_and_thai(self):
        raw = "Alerte serveur 🚀🔥\n\nÉtat: prêt à l'emploi ✅\nสวัสดีครับ 🙏"
        cleaned = sanitize_for_free_mobile_sms(raw)
        assert "🚀" not in cleaned
        assert "🔥" not in cleaned
        assert "✅" not in cleaned
        assert "🙏" not in cleaned
        assert "Alerte serveur" in cleaned
        assert "État: prêt à l'emploi" in cleaned
        assert "สวัสดีครับ" in cleaned
        assert "\n\n" not in cleaned

    def test_normalizes_double_newlines_and_crlf(self):
        raw = "Line 1\r\n\r\n\r\nLine 2\n\nLine 3"
        assert sanitize_for_free_mobile_sms(raw) == "Line 1\nLine 2\nLine 3"

    def test_truncates_long_message_safely(self):
        raw = "a" * 1050
        cleaned = sanitize_for_free_mobile_sms(raw, max_length=100)
        assert len(cleaned) == 100
        assert cleaned.endswith("...")

    def test_truncates_multibyte_thai_by_encoded_url_length(self):
        # Each Thai glyph encodes to 9 chars (%XX%XX%XX) in UTF-8 percent-encoding.
        raw = "ก" * 300
        cleaned = sanitize_for_free_mobile_sms(raw, max_length=999, max_encoded_length=200)
        encoded = urllib.parse.quote(cleaned)
        assert len(encoded) <= 200
        assert cleaned.endswith("...")
        assert cleaned.startswith("ก")

    def test_empty_and_emoji_only_messages(self):
        assert sanitize_for_free_mobile_sms("") == ""
        assert sanitize_for_free_mobile_sms("🔥🚀✅") == ""
