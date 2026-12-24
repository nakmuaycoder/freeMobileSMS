from __future__ import annotations

import json
from unittest.mock import Mock, patch

import pytest

from freeMobileSMS.mcp_server import (
    RATE_LIMIT_DELAY_SECONDS,
    list_recipients,
    load_recipients,
    mask_user_id,
    sanitize_for_free_mobile_sms,
    send_multilang_sms,
    send_sms,
)

ENV_KEYS = (
    "FREE_MOBILE_RECIPIENTS",
    "FREE_MOBILE_USER",
    "FREE_MOBILE_PASS",
    "FREE_MOBILE_KEY",
    "SMS_LANG",
    "SMS_DISABLED",
    "SMS_TIMEOUT",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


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

    def test_empty_message(self):
        assert sanitize_for_free_mobile_sms("") == ""


class TestRecipientParsing:
    def test_parse_json_recipients(self, monkeypatch):
        payload = [
            {"user": "11112222", "pass": "secret-fr", "lang": "FR"},
            {"user": "33334444", "pass": "secret-th", "lang": "th"},
        ]
        monkeypatch.setenv("FREE_MOBILE_RECIPIENTS", json.dumps(payload))

        recipients = load_recipients()
        assert len(recipients) == 2
        assert recipients[0].user == "11112222"
        assert recipients[0].password == "secret-fr"
        assert recipients[0].lang == "fr"
        assert recipients[1].user == "33334444"
        assert recipients[1].lang == "th"
        assert "secret-fr" not in repr(recipients[0])

    def test_parse_csv_recipients_with_default_lang(self, monkeypatch):
        monkeypatch.setenv(
            "FREE_MOBILE_RECIPIENTS",
            "11112222:pass-one, 33334444:pass-two:TH",
        )

        recipients = load_recipients()
        assert len(recipients) == 2
        assert recipients[0].user == "11112222"
        assert recipients[0].password == "pass-one"
        assert recipients[0].lang == "fr"
        assert recipients[1].user == "33334444"
        assert recipients[1].password == "pass-two"
        assert recipients[1].lang == "th"

    def test_single_user_fallback_with_pass(self, monkeypatch):
        monkeypatch.setenv("FREE_MOBILE_USER", "99998888")
        monkeypatch.setenv("FREE_MOBILE_PASS", "fallback-pass")
        monkeypatch.setenv("SMS_LANG", "en")

        recipients = load_recipients()
        assert len(recipients) == 1
        assert recipients[0].user == "99998888"
        assert recipients[0].password == "fallback-pass"
        assert recipients[0].lang == "en"

    def test_single_user_fallback_with_key(self, monkeypatch):
        monkeypatch.setenv("FREE_MOBILE_USER", "99998888")
        monkeypatch.setenv("FREE_MOBILE_KEY", "fallback-key")

        recipients = load_recipients()
        assert len(recipients) == 1
        assert recipients[0].password == "fallback-key"
        assert recipients[0].lang == "fr"

    def test_invalid_json_raises(self, monkeypatch):
        monkeypatch.setenv("FREE_MOBILE_RECIPIENTS", '[{"user": "123"}]')
        with pytest.raises(ValueError):
            load_recipients()


class TestListRecipients:
    def test_masks_user_id_and_hides_secrets(self, monkeypatch):
        monkeypatch.setenv(
            "FREE_MOBILE_RECIPIENTS",
            json.dumps(
                [
                    {"user": "12345678", "pass": "super-secret-1", "lang": "fr"},
                    {"user": "9999", "pass": "super-secret-2", "lang": "th"},
                ]
            ),
        )

        result = list_recipients()
        assert result == [
            {"index": 0, "lang": "fr", "user_id": "****5678"},
            {"index": 1, "lang": "th", "user_id": "****"},
        ]
        serialized = json.dumps(result)
        assert "super-secret-1" not in serialized
        assert "super-secret-2" not in serialized
        assert "12345678" not in serialized
        assert "pass" not in serialized

    def test_mask_user_id_helper(self):
        assert mask_user_id("") == ""
        assert mask_user_id("12") == "**"
        assert mask_user_id("12345678") == "****5678"


class TestSendSms:
    @patch("freeMobileSMS.mcp_server.time.sleep")
    @patch("freeMobileSMS.client.requests.get")
    def test_send_sms_to_all(self, mock_get, mock_sleep, monkeypatch):
        monkeypatch.setenv(
            "FREE_MOBILE_RECIPIENTS",
            "11112222:pass-one:fr,33334444:pass-two:th",
        )
        mock_response = Mock()
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        result = send_sms("Hello 🚀\n\nWorld!")

        assert result["status"] == "sent"
        assert result["sent"] == 2
        assert result["failed"] == 0
        assert result["message"] == "Hello\nWorld!"
        assert mock_get.call_count == 2
        mock_sleep.assert_called_once_with(RATE_LIMIT_DELAY_SECONDS)
        serialized = json.dumps(result)
        assert "pass-one" not in serialized
        assert "pass-two" not in serialized
        assert "11112222" not in serialized

    @patch("freeMobileSMS.mcp_server.time.sleep")
    @patch("freeMobileSMS.client.requests.get")
    def test_send_sms_filter_by_lang_and_user_id_and_index(
        self,
        mock_get,
        mock_sleep,
        monkeypatch,
    ):
        monkeypatch.setenv(
            "FREE_MOBILE_RECIPIENTS",
            "11112222:pass-one:fr,33334444:pass-two:th",
        )
        mock_response = Mock()
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        res_lang = send_sms("Bonjour", recipient="fr")
        assert res_lang["sent"] == 1
        assert res_lang["results"][0]["user_id"] == "****2222"

        res_user = send_sms("Sawasdee", recipient="33334444")
        assert res_user["sent"] == 1
        assert res_user["results"][0]["user_id"] == "****4444"

        res_idx = send_sms("Index test", recipient="0")
        assert res_idx["sent"] == 1
        assert res_idx["results"][0]["index"] == 0

        res_all = send_sms("All test", recipient="all")
        assert res_all["sent"] == 2

        res_missing = send_sms("Missing", recipient="de")
        assert res_missing["status"] == "recipient_not_found"
        assert res_missing["sent"] == 0

    @patch("freeMobileSMS.client.requests.get")
    def test_send_sms_dry_run_skips_http(self, mock_get, monkeypatch):
        monkeypatch.setenv("FREE_MOBILE_RECIPIENTS", "11112222:pass-one:fr")

        result = send_sms("Test 🚀", dry_run=True)

        assert result["status"] == "dry_run"
        assert result["dry_run"] is True
        assert result["message"] == "Test"
        assert result["sent"] == 0
        mock_get.assert_not_called()

    @patch("freeMobileSMS.client.requests.get")
    def test_send_sms_disabled_skips_http(self, mock_get, monkeypatch):
        monkeypatch.setenv("FREE_MOBILE_RECIPIENTS", "11112222:pass-one:fr")
        monkeypatch.setenv("SMS_DISABLED", "true")

        result = send_sms("Test message")

        assert result["status"] == "disabled"
        assert result["disabled"] is True
        assert result["sent"] == 0
        assert result["results"][0]["status"] == "disabled"
        mock_get.assert_not_called()


class TestSendMultilangSms:
    @patch("freeMobileSMS.mcp_server.time.sleep")
    @patch("freeMobileSMS.client.requests.get")
    def test_localized_dispatch_with_fallbacks_and_rate_limit(
        self,
        mock_get,
        mock_sleep,
        monkeypatch,
    ):
        monkeypatch.setenv(
            "FREE_MOBILE_RECIPIENTS",
            "11112222:pass-fr:fr,33334444:pass-th:th,55556666:pass-de:de",
        )
        mock_response = Mock()
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        result = send_multilang_sms(
            {
                "fr": "Bonjour 🚀\n\nTout va bien",
                "th": "สวัสดีครับ 🙏",
            }
        )

        assert result["status"] == "sent"
        assert result["sent"] == 3
        assert result["failed"] == 0
        assert [r["message_lang"] for r in result["results"]] == ["fr", "th", "fr"]
        assert result["results"][0]["message"] == "Bonjour\nTout va bien"
        assert result["results"][1]["message"] == "สวัสดีครับ"
        assert result["results"][2]["message"] == "Bonjour\nTout va bien"
        assert mock_get.call_count == 3
        assert mock_sleep.call_count == 2
        mock_sleep.assert_called_with(RATE_LIMIT_DELAY_SECONDS)

    @patch("freeMobileSMS.mcp_server.time.sleep")
    @patch("freeMobileSMS.client.requests.get")
    def test_fallback_to_first_available_language_when_fr_missing(
        self,
        mock_get,
        mock_sleep,
        monkeypatch,
    ):
        monkeypatch.setenv("FREE_MOBILE_RECIPIENTS", "11112222:pass-de:de")
        mock_response = Mock()
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        result = send_multilang_sms({"en": "Hello!", "es": "Hola!"})

        assert result["status"] == "sent"
        assert result["results"][0]["message_lang"] == "en"
        assert result["results"][0]["message"] == "Hello!"
        mock_sleep.assert_not_called()

    @patch("freeMobileSMS.client.requests.get")
    def test_multilang_disabled_and_dry_run(self, mock_get, monkeypatch):
        monkeypatch.setenv("FREE_MOBILE_RECIPIENTS", "11112222:pass-fr:fr")

        dry = send_multilang_sms({"fr": "Salut"}, dry_run=True)
        assert dry["status"] == "dry_run"
        assert dry["dry_run"] is True

        monkeypatch.setenv("SMS_DISABLED", "true")
        disabled = send_multilang_sms({"fr": "Salut"})
        assert disabled["status"] == "disabled"
        assert disabled["disabled"] is True
        mock_get.assert_not_called()
