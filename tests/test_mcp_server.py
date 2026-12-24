from __future__ import annotations

import asyncio
import json
from unittest.mock import Mock, patch

import pytest

from freeMobileSMS import mcp_server
from freeMobileSMS.mcp_server import (
    DEFAULT_TIMEOUT,
    RATE_LIMIT_DELAY_SECONDS,
    _get_timeout,
    list_recipients,
    load_recipients,
    mask_user_id,
    mcp,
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
def clean_state(monkeypatch):
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    mcp_server._last_sent_at.clear()


def test_mcp_registers_expected_tools_only():
    tools = asyncio.run(mcp.list_tools())
    assert sorted(t.name for t in tools) == ["list_recipients", "send_sms"]


class TestTimeoutParsing:
    def test_valid_timeout(self, monkeypatch):
        monkeypatch.setenv("SMS_TIMEOUT", "25")
        assert _get_timeout() == 25

    def test_non_numeric_timeout_falls_back(self, monkeypatch):
        monkeypatch.setenv("SMS_TIMEOUT", "abc")
        assert _get_timeout() == DEFAULT_TIMEOUT

    @pytest.mark.parametrize("value", ["0", "-5"])
    def test_non_positive_timeout_falls_back(self, monkeypatch, value):
        monkeypatch.setenv("SMS_TIMEOUT", value)
        assert _get_timeout() == DEFAULT_TIMEOUT


class TestRecipientParsing:
    def test_parse_json_recipients_with_name(self, monkeypatch):
        payload = [
            {"user": "11112222", "pass": "secret-fr", "lang": "FR", "name": "Alice"},
            {"user": "33334444", "pass": "secret-th", "lang": "th"},
        ]
        monkeypatch.setenv("FREE_MOBILE_RECIPIENTS", json.dumps(payload))

        recipients = load_recipients()
        assert len(recipients) == 2
        assert recipients[0].user == "11112222"
        assert recipients[0].password == "secret-fr"
        assert recipients[0].lang == "fr"
        assert recipients[0].name == "Alice"
        assert recipients[1].user == "33334444"
        assert recipients[1].lang == "th"
        assert recipients[1].name is None
        assert "secret-fr" not in repr(recipients[0])

    def test_parse_csv_recipients_with_default_lang_and_optional_name(self, monkeypatch):
        monkeypatch.setenv(
            "FREE_MOBILE_RECIPIENTS",
            "11112222:pass-one, 33334444:pass-two:TH:Bob, 55556666:pass-three::Carol",
        )

        recipients = load_recipients()
        assert len(recipients) == 3
        assert (recipients[0].user, recipients[0].lang, recipients[0].name) == (
            "11112222",
            "fr",
            None,
        )
        assert (recipients[1].user, recipients[1].lang, recipients[1].name) == (
            "33334444",
            "th",
            "Bob",
        )
        assert (recipients[2].user, recipients[2].lang, recipients[2].name) == (
            "55556666",
            "fr",
            "Carol",
        )

    def test_single_user_fallback_with_pass(self, monkeypatch):
        monkeypatch.setenv("FREE_MOBILE_USER", "99998888")
        monkeypatch.setenv("FREE_MOBILE_PASS", "fallback-pass")
        monkeypatch.setenv("SMS_LANG", "en")

        recipients = load_recipients()
        assert len(recipients) == 1
        assert recipients[0].user == "99998888"
        assert recipients[0].password == "fallback-pass"
        assert recipients[0].lang == "en"
        assert recipients[0].name is None

    def test_single_user_fallback_with_key(self, monkeypatch):
        monkeypatch.setenv("FREE_MOBILE_USER", "99998888")
        monkeypatch.setenv("FREE_MOBILE_KEY", "fallback-key")

        recipients = load_recipients()
        assert len(recipients) == 1
        assert recipients[0].password == "fallback-key"
        assert recipients[0].lang == "fr"

    def test_invalid_json_syntax_raises_value_error(self, monkeypatch):
        monkeypatch.setenv("FREE_MOBILE_RECIPIENTS", "[not-valid-json")
        with pytest.raises(ValueError, match="Invalid FREE_MOBILE_RECIPIENTS JSON"):
            load_recipients()

    @pytest.mark.parametrize(
        "payload",
        [
            '[{"user": null, "pass": "secret"}]',
            '[{"user": "123", "pass": null}]',
            '[{"user": "123", "pass": "secret", "lang": 123}]',
            '[{"user": "123", "pass": "secret", "name": 456}]',
            '[{"user": 123, "pass": "secret"}]',
            '[{"user": "123"}]',
        ],
    )
    def test_invalid_json_field_types_raise_value_error(self, monkeypatch, payload):
        monkeypatch.setenv("FREE_MOBILE_RECIPIENTS", payload)
        with pytest.raises(ValueError):
            load_recipients()

    @pytest.mark.parametrize("csv_value", ["onlyuser", ":onlypass", "user:"])
    def test_malformed_csv_raises_value_error(self, monkeypatch, csv_value):
        monkeypatch.setenv("FREE_MOBILE_RECIPIENTS", csv_value)
        with pytest.raises(ValueError):
            load_recipients()


class TestListRecipients:
    def test_masks_user_id_includes_name_and_hides_secrets(self, monkeypatch):
        monkeypatch.setenv(
            "FREE_MOBILE_RECIPIENTS",
            json.dumps(
                [
                    {"user": "12345678", "pass": "super-secret-1", "lang": "fr", "name": "Alice"},
                    {"user": "9999", "pass": "super-secret-2", "lang": "th"},
                ]
            ),
        )

        result = list_recipients()
        assert result == {
            "status": "ok",
            "recipients": [
                {"index": 0, "name": "Alice", "lang": "fr", "user_id": "****5678"},
                {"index": 1, "name": None, "lang": "th", "user_id": "****"},
            ],
        }
        serialized = json.dumps(result)
        assert "super-secret-1" not in serialized
        assert "super-secret-2" not in serialized
        assert "12345678" not in serialized
        assert "pass" not in serialized

    def test_malformed_config_returns_structured_error(self, monkeypatch):
        monkeypatch.setenv("FREE_MOBILE_RECIPIENTS", "[broken-json")
        result = list_recipients()
        assert result["status"] == "error"
        assert "Invalid recipient configuration" in result["error"]
        assert result["recipients"] == []

    def test_mask_user_id_helper(self):
        assert mask_user_id("") == ""
        assert mask_user_id("12") == "**"
        assert mask_user_id("12345678") == "****5678"


class TestSendSms:
    @patch("freeMobileSMS.mcp_server.time.sleep")
    @patch("freeMobileSMS.client.requests.get")
    def test_send_sms_to_distinct_accounts_does_not_sleep(
        self,
        mock_get,
        mock_sleep,
        monkeypatch,
    ):
        monkeypatch.setenv(
            "FREE_MOBILE_RECIPIENTS",
            "11112222:pass-one:fr:Alice,33334444:pass-two:th:Bob",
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
        mock_sleep.assert_not_called()
        serialized = json.dumps(result)
        assert "pass-one" not in serialized
        assert "pass-two" not in serialized
        assert "11112222" not in serialized

    @patch("freeMobileSMS.mcp_server.time.monotonic", return_value=10.0)
    @patch("freeMobileSMS.mcp_server.time.sleep")
    @patch("freeMobileSMS.client.requests.get")
    def test_send_sms_rate_limits_same_account_across_calls(
        self,
        mock_get,
        mock_sleep,
        _mock_monotonic,
        monkeypatch,
    ):
        monkeypatch.setenv("FREE_MOBILE_RECIPIENTS", "11112222:pass-one:fr:Alice")
        mock_response = Mock()
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        first = send_sms("First")
        second = send_sms("Second")

        assert first["status"] == "sent"
        assert second["status"] == "sent"
        mock_sleep.assert_called_once_with(RATE_LIMIT_DELAY_SECONDS)

    @patch("freeMobileSMS.client.requests.get")
    def test_send_sms_filter_by_name_index_lang_and_rejects_raw_user_id(
        self,
        mock_get,
        monkeypatch,
    ):
        monkeypatch.setenv(
            "FREE_MOBILE_RECIPIENTS",
            "11112222:pass-one:fr:Alice,33334444:pass-two:th:Bob",
        )
        mock_response = Mock()
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        res_name = send_sms("Hi Alice", recipient="alice")
        assert res_name["sent"] == 1
        assert res_name["results"][0]["name"] == "Alice"
        assert res_name["results"][0]["user_id"] == "****2222"

        res_lang = send_sms("Sawasdee", recipient="TH")
        assert res_lang["sent"] == 1
        assert res_lang["results"][0]["name"] == "Bob"

        res_idx = send_sms("Index test", recipient="0")
        assert res_idx["sent"] == 1
        assert res_idx["results"][0]["index"] == 0

        res_all = send_sms("All test", recipient="all")
        assert res_all["sent"] == 2

        # Exact user ID matching is intentionally disallowed.
        res_raw_id = send_sms("Should not match", recipient="33334444")
        assert res_raw_id["status"] == "recipient_not_found"

        # Out-of-bounds index and Unicode digit must not crash.
        assert send_sms("OOB", recipient="99")["status"] == "recipient_not_found"
        assert send_sms("Unicode digit", recipient="²")["status"] == "recipient_not_found"

        res_missing = send_sms("Missing", recipient="de")
        assert res_missing["status"] == "recipient_not_found"
        assert res_missing["sent"] == 0

    @patch("freeMobileSMS.client.requests.get")
    def test_send_sms_duplicate_name_aliases_matches_all(self, mock_get, monkeypatch):
        monkeypatch.setenv(
            "FREE_MOBILE_RECIPIENTS",
            "11112222:pass-one:fr:Team,33334444:pass-two:th:team",
        )
        mock_response = Mock()
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        result = send_sms("Group ping", recipient="Team")
        assert result["status"] == "sent"
        assert result["sent"] == 2

    def test_send_sms_no_recipients(self):
        result = send_sms("Hello")
        assert result["status"] == "no_recipients"
        assert result["sent"] == 0
        assert result["results"] == []

    @patch("freeMobileSMS.client.requests.get")
    def test_send_sms_rejects_empty_message_after_sanitization(self, mock_get, monkeypatch):
        monkeypatch.setenv("FREE_MOBILE_RECIPIENTS", "11112222:pass-one:fr:Alice")

        res_empty = send_sms("")
        assert res_empty["status"] == "error"
        assert "empty after sanitization" in res_empty["error"]
        assert res_empty["sent"] == 0

        res_emoji = send_sms("🔥🚀")
        assert res_emoji["status"] == "error"
        assert "empty after sanitization" in res_emoji["error"]
        mock_get.assert_not_called()

    @patch("freeMobileSMS.client.requests.get")
    def test_send_sms_malformed_config_returns_structured_error(self, mock_get, monkeypatch):
        monkeypatch.setenv("FREE_MOBILE_RECIPIENTS", "[bad-json")

        result = send_sms("Hello")
        assert result["status"] == "error"
        assert "Invalid recipient configuration" in result["error"]
        assert result["sent"] == 0
        mock_get.assert_not_called()

    @patch("freeMobileSMS.mcp_server.FreeMobileTxtMe")
    def test_send_sms_partial_status_when_client_returns_false(
        self,
        mock_client_cls,
        monkeypatch,
    ):
        monkeypatch.setenv(
            "FREE_MOBILE_RECIPIENTS",
            "11112222:secret-one:fr:Alice,33334444:secret-two:th:Bob",
        )
        ok_client = Mock()
        ok_client.send_message.return_value = True
        fail_client = Mock()
        fail_client.send_message.return_value = False
        mock_client_cls.side_effect = [ok_client, fail_client]

        result = send_sms("Alert")

        assert result["status"] == "partial"
        assert result["sent"] == 1
        assert result["failed"] == 1
        assert result["results"][0]["status"] == "sent"
        assert result["results"][1]["status"] == "failed"

    @patch("freeMobileSMS.mcp_server.FreeMobileTxtMe")
    def test_send_sms_catches_unexpected_exception_and_continues(
        self,
        mock_client_cls,
        monkeypatch,
    ):
        monkeypatch.setenv(
            "FREE_MOBILE_RECIPIENTS",
            "11112222:secret-one:fr:Alice,33334444:secret-two:th:Bob",
        )
        failing_client = Mock()
        failing_client.send_message.side_effect = RuntimeError("boom secret-one")
        ok_client = Mock()
        ok_client.send_message.return_value = True
        mock_client_cls.side_effect = [failing_client, ok_client]

        result = send_sms("Alert")

        assert result["status"] == "partial"
        assert result["sent"] == 1
        assert result["failed"] == 1
        assert result["results"][0]["status"] == "failed"
        assert result["results"][0]["error"] == "Unexpected error: RuntimeError"
        assert result["results"][1]["status"] == "sent"
        assert "secret-one" not in json.dumps(result)

    @patch("freeMobileSMS.client.requests.get")
    def test_send_sms_dry_run_skips_http(self, mock_get, monkeypatch):
        monkeypatch.setenv("FREE_MOBILE_RECIPIENTS", "11112222:pass-one:fr:Alice")

        result = send_sms("Test 🚀", dry_run=True)

        assert result["status"] == "dry_run"
        assert result["dry_run"] is True
        assert result["message"] == "Test"
        assert result["sent"] == 0
        assert result["results"][0]["name"] == "Alice"
        mock_get.assert_not_called()

    @patch("freeMobileSMS.client.requests.get")
    def test_send_sms_disabled_skips_http(self, mock_get, monkeypatch):
        monkeypatch.setenv("FREE_MOBILE_RECIPIENTS", "11112222:pass-one:fr:Alice")
        monkeypatch.setenv("SMS_DISABLED", "true")

        result = send_sms("Test message")

        assert result["status"] == "disabled"
        assert result["disabled"] is True
        assert result["sent"] == 0
        assert result["results"][0]["status"] == "disabled"
        mock_get.assert_not_called()
