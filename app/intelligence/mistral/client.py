"""Groq chat completions client using Groq's OpenAI-compatible endpoint."""
import json
import logging
import os
import random
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests
from dotenv import load_dotenv

from app.intelligence.mistral.prompt import SYSTEM_PROMPT

load_dotenv()

API_KEY = os.getenv("GROQ_API_KEY", "").strip()
BASE_URL = os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")
MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
FALLBACK_MODEL = os.getenv("GROQ_FALLBACK_MODEL", "openai/gpt-oss-20b")
REQUEST_TIMEOUT_SECONDS = float(os.getenv("GROQ_TIMEOUT_SECONDS", "2.5"))
MAX_RETRIES = max(0, int(os.getenv("GROQ_MAX_RETRIES", "2")))
MAX_RETRY_DELAY_SECONDS = 1.0
MAX_CONCURRENCY = max(1, int(os.getenv("GROQ_MAX_CONCURRENCY", "2")))
MAX_QUEUE = max(0, int(os.getenv("GROQ_MAX_QUEUE", "8")))
# Keep the historical client sentinel for controller integrations and tests.
client = object() if API_KEY else None


def _clean_response(content):
    if not isinstance(content, str):
        return None
    content = content.strip()
    if content.startswith("```"):
        lines = content.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        content = "\n".join(lines).strip()
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    required_fields = {
        "controller", "decision", "callsign", "instruction", "holding_route_id",
        "holding_fix", "altitude", "speed", "hold_circuits", "rejoin_node", "reason",
    }
    operations_fields = {
        "callsign", "instruction", "parameters", "reason", "confidence",
        "expected_outcome", "assumptions", "context",
    }
    valid = (set(data) == {"choice", "reason"} or required_fields.issubset(data)
             or set(data) == operations_fields)
    if not valid:
        return None
    return json.dumps(data)


def _retry_delay(response, attempt):
    """Use server retry guidance when provided, otherwise bounded exponential backoff."""
    if response is not None:
        value = response.headers.get("Retry-After") or response.headers.get("x-ratelimit-reset-requests")
        if value:
            try:
                normalized = str(value).strip().lower()
                if normalized.endswith("s"):
                    normalized = normalized[:-1]
                return min(MAX_RETRY_DELAY_SECONDS, max(0.0, float(normalized)))
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(value)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=timezone.utc)
                    return min(MAX_RETRY_DELAY_SECONDS, max(
                        0.0, (retry_at - datetime.now(timezone.utc)).total_seconds()))
                except (TypeError, ValueError, OverflowError):
                    pass
    return min(MAX_RETRY_DELAY_SECONDS,
               min(2.0, 0.25 * (2 ** attempt)) + random.uniform(0, 0.05))


def _safe_provider_error(error, secret=None):
    message = str(error)
    if secret:
        message = message.replace(secret, "[REDACTED]")
    message = re.sub(r"(?i)bearer\s+\S+", "Bearer [REDACTED]", message)
    message = re.sub(r"(?i)(api[_-]?key|key)=([^\s&]+)", r"\1=[REDACTED]", message)
    return message[:300]


def _request_model_with_diagnostics(model, prompt, system_prompt=SYSTEM_PROMPT):
    if not API_KEY:
        return None, {"provider": "Groq", "model": model, "outcome": "skipped",
                      "reason": "API key is not configured"}
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system_prompt},
                     {"role": "user", "content": prompt}],
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
    }
    for attempt in range(MAX_RETRIES + 1):
        response = None
        try:
            logging.getLogger(__name__).info(
                "AI provider outcome provider=Groq model=%s outcome=called attempt=%s",
                model, attempt + 1)
            response = requests.post(
                f"{BASE_URL}/chat/completions", json=payload,
                headers={"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            if response.status_code == 429:
                if attempt < MAX_RETRIES:
                    time.sleep(_retry_delay(response, attempt))
                    continue
                diagnostic = {"provider": "Groq", "model": model,
                              "outcome": "errored", "status_code": response.status_code,
                              "error_type": "HTTPError", "error": "HTTP 429 rate limited"}
                break
            response.raise_for_status()
            body = response.json()
            content = body["choices"][0]["message"]["content"]
            cleaned = _clean_response(content)
            if cleaned is None:
                diagnostic = {"provider": "Groq", "model": model,
                              "outcome": "invalid_response",
                              "reason": "Response did not match the accepted JSON schemas"}
                break
            diagnostic = {"provider": "Groq", "model": model, "outcome": "successful"}
            logging.getLogger(__name__).info(
                "AI provider outcome provider=Groq model=%s outcome=successful", model)
            return cleaned, diagnostic
        except requests.Timeout as error:
            diagnostic = {"provider": "Groq", "model": model,
                          "outcome": "timed_out", "error_type": type(error).__name__,
                          "error": _safe_provider_error(error, API_KEY)}
        except json.JSONDecodeError as error:
            diagnostic = {"provider": "Groq", "model": model,
                          "outcome": "invalid_response", "error_type": type(error).__name__,
                          "error": _safe_provider_error(error, API_KEY), "retryable": True}
        except requests.RequestException as error:
            diagnostic = {"provider": "Groq", "model": model, "outcome": "errored",
                          "status_code": getattr(response, "status_code", None),
                          "error_type": type(error).__name__,
                          "error": _safe_provider_error(error, API_KEY)}
        except (KeyError, IndexError, TypeError, ValueError) as error:
            diagnostic = {"provider": "Groq", "model": model,
                          "outcome": "invalid_response", "error_type": type(error).__name__,
                          "error": _safe_provider_error(error, API_KEY), "retryable": True}
        logging.getLogger(__name__).warning(
            "AI provider outcome provider=Groq model=%s outcome=%s status_code=%s error_type=%s error=%s",
            model, diagnostic["outcome"], diagnostic.get("status_code"),
            diagnostic.get("error_type"), diagnostic.get("error", diagnostic.get("reason")))
        if (diagnostic["outcome"] == "invalid_response" and not diagnostic.get("retryable")) or (
                response is not None and (response.status_code == 429 or response.status_code in {400, 401, 403, 404})):
            break
        if attempt < MAX_RETRIES:
            time.sleep(_retry_delay(response, attempt))
    return None, diagnostic


def _request_model(model, prompt, system_prompt=SYSTEM_PROMPT):
    result, _diagnostic = _request_model_with_diagnostics(model, prompt, system_prompt)
    return result


def generate(prompt):
    """Get a structured recommendation, trying the configured fallback model as needed."""
    if client is None:
        return None
    result = _request_model(MODEL, prompt)
    if result is None and FALLBACK_MODEL and FALLBACK_MODEL != MODEL:
        result = _request_model(FALLBACK_MODEL, prompt)
    return result


def generate_atc_decision(prompt):
    """Use the configured Groq models with a dedicated structured ATC prompt."""
    result, _diagnostic = generate_atc_decision_with_diagnostics(prompt)
    return result


def generate_atc_decision_with_diagnostics(prompt):
    """Tower-only Groq fallback that also reports sanitized provider outcomes."""
    if client is None:
        return None, [{"provider": "Groq", "model": MODEL, "outcome": "skipped",
                       "reason": "API key is not configured"}]
    system_prompt = (
        "You are AviAi's ATC decision coordinator. Respect the supplied operational context "
        "and hard constraints. Return only JSON with exactly the keys callsign, instruction, "
        "parameters, reason, confidence, expected_outcome, assumptions, context. Do not invent "
        "routes, procedures, clearances, or operational facts."
    )
    result, diagnostic = _request_model_with_diagnostics(MODEL, prompt, system_prompt)
    attempts = [diagnostic]
    if result is None and FALLBACK_MODEL and FALLBACK_MODEL != MODEL:
        result, diagnostic = _request_model_with_diagnostics(FALLBACK_MODEL, prompt, system_prompt)
        attempts.append(diagnostic)
    return result, attempts
