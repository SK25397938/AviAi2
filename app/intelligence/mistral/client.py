"""Groq chat completions client using Groq's OpenAI-compatible endpoint."""
import json
import os
import random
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
    valid = (set(data) == {"choice", "reason"} or required_fields.issubset(data))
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
                return max(0.0, float(normalized))
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(value)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=timezone.utc)
                    return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
                except (TypeError, ValueError, OverflowError):
                    pass
    return min(2.0, 0.25 * (2 ** attempt)) + random.uniform(0, 0.05)


def _request_model(model, prompt):
    if not API_KEY:
        return None
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                     {"role": "user", "content": prompt}],
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
    }
    for attempt in range(MAX_RETRIES + 1):
        response = None
        try:
            response = requests.post(
                f"{BASE_URL}/chat/completions", json=payload,
                headers={"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            if response.status_code == 429:
                if attempt < MAX_RETRIES:
                    time.sleep(_retry_delay(response, attempt))
                    continue
                return None
            response.raise_for_status()
            body = response.json()
            content = body["choices"][0]["message"]["content"]
            return _clean_response(content)
        except (requests.RequestException, KeyError, IndexError, TypeError, ValueError):
            if response is not None and response.status_code == 429:
                return None
            if attempt < MAX_RETRIES:
                time.sleep(_retry_delay(response, attempt))
    return None


def generate(prompt):
    """Get a structured recommendation, trying the configured fallback model as needed."""
    if client is None:
        return None
    result = _request_model(MODEL, prompt)
    if result is None and FALLBACK_MODEL and FALLBACK_MODEL != MODEL:
        result = _request_model(FALLBACK_MODEL, prompt)
    return result
