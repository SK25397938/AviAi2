import json
import logging
from unittest.mock import patch

import requests

from app.intelligence.mistral import client as groq
from app.simulation.atc_orchestrator import GeminiProvider
from app.simulation.atc_operations import AtcOperations


def test_gemini_reports_skipped_when_key_is_empty(caplog):
    provider = GeminiProvider()
    provider.api_key = ""
    with caplog.at_level(logging.INFO):
        result, diagnostic = provider.decide_with_diagnostics({"event": "test"})
    assert result is None
    assert diagnostic["outcome"] == "skipped"
    assert "outcome=skipped" in caplog.text


def test_gemini_reports_timeout_without_logging_key(caplog):
    provider = GeminiProvider()
    provider.api_key = "gemini-secret-test-value"
    provider.max_retries = 0
    with (patch("requests.post", side_effect=requests.Timeout("request timed out")),
          caplog.at_level(logging.INFO)):
        result, diagnostic = provider.decide_with_diagnostics({"event": "test"})
    assert result is None
    assert diagnostic["outcome"] == "timed_out"
    assert "outcome=called" in caplog.text
    assert "outcome=timed_out" in caplog.text
    assert "gemini-secret-test-value" not in caplog.text


def test_gemini_reports_invalid_json_response():
    class Response:
        status_code = 200

        @staticmethod
        def raise_for_status():
            return None

        @staticmethod
        def json():
            return {"choices": [{"message": {"content": "not-json"}}]}

    provider = GeminiProvider()
    provider.api_key = "configured"
    provider.max_retries = 0
    with patch("requests.post", return_value=Response()):
        result, diagnostic = provider.decide_with_diagnostics({"event": "test"})
    assert result is None
    assert diagnostic["outcome"] == "invalid_response"


def test_groq_reports_skipped_when_key_is_empty():
    with patch.multiple(groq, API_KEY="", client=None):
        result, attempts = groq.generate_atc_decision_with_diagnostics("prompt")
    assert result is None
    assert attempts[0]["outcome"] == "skipped"


def test_groq_reports_network_error_and_redacts_key(caplog):
    secret = "groq-secret-test-value"
    with (patch.multiple(groq, API_KEY=secret, client=object(), MAX_RETRIES=0,
                         FALLBACK_MODEL=""),
          patch.object(groq.requests, "post",
                       side_effect=requests.ConnectionError(f"Bearer {secret} unavailable")),
          caplog.at_level(logging.WARNING)):
        result, attempts = groq.generate_atc_decision_with_diagnostics("prompt")
    assert result is None
    assert attempts[0]["outcome"] == "errored"
    assert secret not in caplog.text
    assert "[REDACTED]" in caplog.text


def test_groq_reports_success_for_accepted_structured_response():
    answer = {
        "callsign": "AC1", "instruction": "AC1 runway 27",
        "parameters": {"runway": "27"}, "reason": "clear",
        "confidence": 0.9, "expected_outcome": "takeoff clearance",
        "assumptions": [], "context": {},
    }

    class Response:
        status_code = 200

        @staticmethod
        def raise_for_status():
            return None

        @staticmethod
        def json():
            return {"choices": [{"message": {"content": json.dumps(answer)}}]}

    with (patch.multiple(groq, API_KEY="configured", client=object(), MAX_RETRIES=0,
                         FALLBACK_MODEL=""),
          patch.object(groq.requests, "post", return_value=Response())):
        result, attempts = groq.generate_atc_decision_with_diagnostics("prompt")
    assert json.loads(result) == answer
    assert attempts[0]["outcome"] == "successful"


def test_provider_configuration_snapshot_reports_presence_without_secrets():
    from app.simulation.atc_operations import atc_orchestrator

    provider = GeminiProvider()
    provider.api_key = "gemini-secret-test-value"
    with (patch.object(atc_orchestrator, "provider", provider),
          patch.multiple(groq, API_KEY="groq-secret-test-value", client=object())):
        snapshot = AtcOperations().snapshot(None)
    assert snapshot["ai_provider"] == "Gemini"
    assert snapshot["provider_configuration"]["gemini"]["configured"]
    assert snapshot["provider_configuration"]["groq"]["configured"]
    rendered = repr(snapshot)
    assert "gemini-secret-test-value" not in rendered
    assert "groq-secret-test-value" not in rendered
