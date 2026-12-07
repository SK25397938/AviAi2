import logging
import redis
from fastapi import APIRouter, HTTPException
from app.core.config import redis_client
import json
from collections import Counter

router = APIRouter()
logger = logging.getLogger(__name__)

@router.get("/snapshot")
def airspace_snapshot():
    behaviors = Counter()
    events = []
    aircraft = []
    try:
        for key in redis_client.scan_iter("aircraft:*", count=200):
            raw = redis_client.get(key)
            if not raw:
                continue
            try:
                ac = json.loads(raw)
            except (json.JSONDecodeError, TypeError) as error:
                logger.warning("Skipping invalid Redis aircraft record %r: %s", key, error)
                continue
            if not isinstance(ac, dict):
                logger.warning("Skipping non-object Redis aircraft record %r", key)
                continue

            behavior = ac.get("behavior", "UNKNOWN")
            event = ac.get("event", "UNKNOWN")
            behaviors[behavior] += 1
            aircraft.append(ac)

            if event not in ["NORMAL_CRUISE", "NORMAL_OPERATION", "UNKNOWN"]:
                route = ac.get("route") or {}
                events.append({
                    "callsign": ac.get("callsign") or ac.get("icao24"),
                    "event": event,
                    "from": route.get("from") if isinstance(route, dict) else None,
                    "to": route.get("to") if isinstance(route, dict) else None
                })
    except redis.RedisError as error:
        logger.error("Redis aircraft snapshot unavailable: %s", error)
        raise HTTPException(status_code=503, detail="Aircraft snapshot service is unavailable") from error

    return {
        "total": len(aircraft),
        "behaviors": dict(behaviors),
        "events": events,
        "aircraft": aircraft
    }
