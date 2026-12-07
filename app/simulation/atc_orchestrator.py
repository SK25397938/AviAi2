"""Single-owner ATC handoff registry and bounded decision-model abstraction."""
from concurrent.futures import ThreadPoolExecutor
from threading import RLock
from time import monotonic
import json
import logging
import os
import re
from dotenv import load_dotenv

load_dotenv()


def _safe_provider_error(error, secret=None):
    message = str(error)
    if secret:
        message = message.replace(secret, "[REDACTED]")
    message = re.sub(r"(?i)bearer\s+\S+", "Bearer [REDACTED]", message)
    message = re.sub(r"(?i)(api[_-]?key|key)=([^\s&]+)", r"\1=[REDACTED]", message)
    return message[:300]


class GeminiProvider:
    """Optional OpenAI-compatible Gemini endpoint, configured only on the server."""

    def __init__(self):
        self.api_key = os.getenv("GEMINI_API_KEY", "").strip()
        self.base_url = os.getenv("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai").rstrip("/")
        self.model = os.getenv("GEMINI_MODEL", "gemini-3.8-flash").strip()
        self.timeout = max(0.2, float(os.getenv("GEMINI_TIMEOUT_SECONDS", "3")))
        self.max_retries = max(0, int(os.getenv("GEMINI_MAX_RETRIES", "2")))

    def decide(self, payload):
        result, _diagnostic = self.decide_with_diagnostics(payload)
        return result

    def decide_with_diagnostics(self, payload):
        """Return a recommendation and sanitized outcome for Tower diagnostics."""
        if not self.api_key:
            diagnostic = {"provider": "Gemini", "model": self.model,
                          "outcome": "skipped", "reason": "API key is not configured"}
            logging.getLogger(__name__).info(
                "Tower provider outcome provider=Gemini model=%s outcome=skipped reason=API key is not configured",
                self.model)
            return None, diagnostic
        import requests
        from app.intelligence.mistral.client import (
            MAX_RETRY_DELAY_SECONDS, _retry_delay,
        )
        body = {"model": self.model,
                "messages": [{"role": "system", "content": "Return a JSON object with a recommendation only. Never issue clearances or control aircraft."},
                             {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
                "temperature": 0.1, "response_format": {"type": "json_object"}}
        for attempt in range(self.max_retries + 1):
            response = None
            try:
                logging.getLogger(__name__).info(
                    "Tower provider outcome provider=Gemini model=%s outcome=called attempt=%s",
                    self.model, attempt + 1)
                response = requests.post(
                    f"{self.base_url}/chat/completions", json=body,
                    headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                    timeout=self.timeout,
                )
                if response.status_code == 429 and attempt < self.max_retries:
                    from time import sleep
                    sleep(min(MAX_RETRY_DELAY_SECONDS, _retry_delay(response, attempt)))
                    continue
                response.raise_for_status()
                content = response.json()["choices"][0]["message"]["content"]
                result = json.loads(content)
                if not isinstance(result, dict):
                    diagnostic = {"provider": "Gemini", "model": self.model,
                                  "outcome": "invalid_response",
                                  "reason": "Response content was not a JSON object"}
                    break
                diagnostic = {"provider": "Gemini", "model": self.model,
                              "outcome": "successful"}
                logging.getLogger(__name__).info(
                    "Tower provider outcome provider=Gemini model=%s outcome=successful",
                    self.model)
                return result, diagnostic
            except requests.Timeout as error:
                outcome = "timed_out"
                diagnostic = {"provider": "Gemini", "model": self.model,
                              "outcome": outcome, "error_type": type(error).__name__,
                              "error": _safe_provider_error(error, self.api_key)}
            except json.JSONDecodeError as error:
                outcome = "invalid_response"
                diagnostic = {"provider": "Gemini", "model": self.model,
                              "outcome": outcome, "error_type": type(error).__name__,
                              "error": _safe_provider_error(error, self.api_key),
                              "retryable": True}
            except requests.RequestException as error:
                outcome = "errored"
                diagnostic = {"provider": "Gemini", "model": self.model,
                              "outcome": outcome, "status_code": getattr(response, "status_code", None),
                              "error_type": type(error).__name__,
                              "error": _safe_provider_error(error, self.api_key)}
            except (KeyError, IndexError, TypeError, ValueError) as error:
                outcome = "invalid_response"
                diagnostic = {"provider": "Gemini", "model": self.model,
                              "outcome": outcome, "error_type": type(error).__name__,
                              "error": _safe_provider_error(error, self.api_key),
                              "retryable": True}
            logging.getLogger(__name__).warning(
                "Tower provider outcome provider=Gemini model=%s outcome=%s status_code=%s error_type=%s error=%s",
                self.model, diagnostic["outcome"], diagnostic.get("status_code"),
                diagnostic.get("error_type"), diagnostic.get("error", diagnostic.get("reason")))
            if diagnostic["outcome"] == "invalid_response" and not diagnostic.get("retryable"):
                break
            if diagnostic.get("status_code") in {400, 401, 403, 404}:
                break
            if attempt < self.max_retries:
                from time import sleep
                sleep(min(MAX_RETRY_DELAY_SECONDS, 0.2 * (2 ** attempt)))
        return None, diagnostic


class ATCOrchestrator:
    TRANSITIONS = {"ARRIVAL": {"TOWER"}, "TOWER": {"DEPARTURE"}}

    def __init__(self, provider=None):
        self._lock = RLock()
        self._owners = {}
        self._handoffs = []
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, int(os.getenv("GEMINI_MAX_CONCURRENCY", "2"))),
            thread_name_prefix="aviai-gemini",
        )
        self._max_queue = max(0, int(os.getenv("GEMINI_MAX_QUEUE", "8")))
        self._pending = set()
        self._cache = {}
        self._backoff_until = 0.0
        self.provider = provider if provider is not None else GeminiProvider()

    @staticmethod
    def _aircraft_payload(aircraft):
        clearance = getattr(aircraft, "clearance", None)
        return {"callsign": str(aircraft.callsign), "position": [aircraft.lat, aircraft.lon],
                "phase": getattr(aircraft, "phase", None), "state": getattr(aircraft, "state", None),
                "route": list(getattr(aircraft, "route", []) or []),
                "route_index": getattr(aircraft, "route_index", 0),
                "clearance": vars(clearance) if hasattr(clearance, "__dict__") else {},
                "restrictions": {"runway": getattr(clearance, "runway", None),
                                 "target_node": getattr(aircraft, "target_node", None)}}

    def ensure_owner(self, aircraft, controller=None):
        callsign = str(aircraft.callsign).upper()
        proposed = str(controller or getattr(aircraft, "controller", "Arrival") or "Arrival").upper()
        with self._lock:
            current = self._owners.setdefault(callsign, proposed)
            aircraft.controller = current.title()
            aircraft.atc_owner = current
            return current

    def handoff(self, aircraft, next_controller, reason, traffic_context=None):
        next_owner = str(next_controller).upper()
        callsign = str(aircraft.callsign).upper()
        with self._lock:
            previous = self._owners.setdefault(
                callsign, str(getattr(aircraft, "controller", "Arrival") or "Arrival").upper())
            if previous == next_owner:
                return {"accepted": False, "duplicate": True, "reason": "aircraft already owned by target controller"}
            if next_owner not in self.TRANSITIONS.get(previous, set()):
                return {"accepted": False, "reason": f"unsupported handoff {previous} to {next_owner}"}
            state = self._aircraft_payload(aircraft)
            context = {"aircraft": state, "traffic": traffic_context or []}
            entry = {"callsign": callsign, "previous_controller": previous,
                     "next_controller": next_owner, "reason": str(reason),
                     "timestamp": __import__("datetime").datetime.now().astimezone().isoformat(timespec="seconds"),
                     "aircraft_state": state, "traffic_context": context["traffic"],
                     "clearance": state["clearance"], "route": state["route"]}
            self._owners[callsign] = next_owner
            aircraft.controller = next_owner.title()
            aircraft.atc_owner = next_owner
            aircraft.atc_handoff_state = f"{previous}->{next_owner}"
            self._handoffs.insert(0, entry)
            del self._handoffs[100:]
            return {"accepted": True, **entry}

    def owner(self, aircraft):
        return self.ensure_owner(aircraft)

    def release(self, aircraft):
        with self._lock:
            callsign = str(aircraft.callsign).upper()
            self._owners.pop(callsign, None)

    def snapshot(self, aircraft_list):
        with self._lock:
            aircraft = list(aircraft_list)
            for item in aircraft:
                self.ensure_owner(item)
            return {"owners": {str(item.callsign): self._owners[str(item.callsign).upper()]
                               for item in aircraft}, "handoffs": list(self._handoffs)}

    def recommend(self, event_key, payload, fallback):
        """Event-keyed optional asynchronous advice. Deterministic fallback is immediate."""
        now = monotonic()
        with self._lock:
            cached = self._cache.get(event_key)
            if cached and now - cached[0] < 30:
                return cached[1]
            if now < self._backoff_until or len(self._pending) >= self._max_queue:
                return fallback
            self._pending.add(event_key)

        def run():
            try:
                result = self.provider.decide(payload)
                if isinstance(result, dict):
                    with self._lock:
                        self._cache[event_key] = (monotonic(), result)
                else:
                    self._backoff_until = monotonic() + 1.0
            except Exception:
                logging.getLogger(__name__).exception("Gemini recommendation failed")
                with self._lock:
                    self._backoff_until = monotonic() + 1.0
            finally:
                with self._lock:
                    self._pending.discard(event_key)
        try:
            self._executor.submit(run)
        except RuntimeError:
            with self._lock:
                self._pending.discard(event_key)
        return fallback


atc_orchestrator = ATCOrchestrator()
