"""Live Tower departure/arrival time separation estimates."""
import math
import os

APPROACH_DECISION_ALTITUDE_FT = 900.0
DEFAULT_SAFETY_MARGIN_SECONDS = 20.0
APPROACH_CAPTURE_NM = 0.35 / 1.852


def _setting(name, default):
    try:
        value = float(os.getenv(name, default))
        return value if math.isfinite(value) and value >= 0 else default
    except (TypeError, ValueError):
        return default


def _distance_nm(a, b):
    lat1, lon1 = math.radians(float(a[0])), math.radians(float(a[1]))
    lat2, lon2 = math.radians(float(b[0])), math.radians(float(b[1]))
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 3440.065 * 2 * math.atan2(math.sqrt(h), math.sqrt(max(0.0, 1 - h)))


def departure_occupancy_seconds(engine, aircraft):
    """Fixed runway occupancy interval, separate from takeoff-roll duration."""
    return 30.0


def _app03(engine):
    point = next((item for item in engine.approach_ai.approach_points
                  if str(item.get("id", "")).upper() == "APP03"), None)
    if not point:
        return None
    try:
        return (float(point["latitude"]), float(point["longitude"]))
    except (KeyError, TypeError, ValueError):
        return None


def _arrival_distance_to_app03(engine, aircraft, app03):
    """Distance along known final fixes; returns None for unsupported trajectory."""
    points = engine.approach_ai.approach_points
    cursor = getattr(aircraft, "approach_index", None)
    if aircraft.phase == "FINAL" and isinstance(cursor, int) and 0 <= cursor < len(points):
        app_index = next((i for i, point in enumerate(points)
                          if str(point.get("id", "")).upper() == "APP03"), None)
        if app_index is None:
            return None
        if cursor > app_index:
            return 0.0
        active_fix = points[cursor]
        to_active_fix = _distance_nm((aircraft.lat, aircraft.lon),
                                     (active_fix["latitude"], active_fix["longitude"]))
        # A stale cursor must not create an artificially long (and therefore
        # apparently safe) ETA from a point already crossed on final.
        if to_active_fix > max(0.5, float(getattr(aircraft, "speed_kts", 0) or 0) / 3600 * 90):
            return None
        route = [(float(point["latitude"]), float(point["longitude"]))
                 for point in points[cursor:app_index + 1]]
        distance = _distance_nm((aircraft.lat, aircraft.lon), route[0])
        distance += sum(_distance_nm(a, b) for a, b in zip(route, route[1:]))
        return 0.0 if distance <= APPROACH_CAPTURE_NM else distance

    # En-route arrivals follow named fixes from their loaded STAR. When that
    # route contains APP03, use the remaining route geometry instead of a
    # heading projection (which can reject valid turns toward the final).
    route_id = getattr(aircraft, "arrival_route_id", None)
    route_data = getattr(engine, "arrival_routes", {}).get(route_id, {})
    route_points = route_data.get("waypoints", []) if isinstance(route_data, dict) else []
    route_names = [str(point.get("name", point.get("id", ""))).upper()
                   for point in route_points if isinstance(point, dict)]
    app_index = next((i for i, name in enumerate(route_names) if name == "APP03"), None)
    if app_index is not None:
        cursor = getattr(aircraft, "route_index", None)
        if isinstance(cursor, int) and 0 <= cursor < len(route_names):
            current_name = str(getattr(aircraft, "target_node", "") or "").upper()
            start = cursor + 1 if current_name == route_names[cursor] else cursor
            if start <= app_index:
                try:
                    route = [(float(point["latitude"]), float(point["longitude"]))
                             for point in route_points[start:app_index + 1]]
                    if route:
                        distance = _distance_nm((aircraft.lat, aircraft.lon), route[0])
                        distance += sum(_distance_nm(a, b) for a, b in zip(route, route[1:]))
                        return 0.0 if distance <= APPROACH_CAPTURE_NM else distance
                except (KeyError, TypeError, ValueError):
                    pass

    # For aircraft not yet on the published final, project their current heading
    # toward the actual APP03 fix. Reject trajectories that do not point to it.
    distance = _distance_nm((aircraft.lat, aircraft.lon), app03)
    bearing = math.degrees(math.atan2(
        math.sin(math.radians(app03[1] - aircraft.lon)) * math.cos(math.radians(app03[0])),
        math.cos(math.radians(aircraft.lat)) * math.sin(math.radians(app03[0]))
        - math.sin(math.radians(aircraft.lat)) * math.cos(math.radians(app03[0]))
        * math.cos(math.radians(app03[1] - aircraft.lon)))) % 360
    heading = getattr(aircraft, "heading_deg", getattr(aircraft, "heading", None))
    if heading is None:
        # A route cursor can identify a valid inbound path even when heading is
        # absent. Otherwise there is no reliable trajectory to project.
        return None
    delta = abs((bearing - float(heading) + 180) % 360 - 180)
    if delta > 45:
        return None
    return distance * math.cos(math.radians(delta))


def arrival_app03_prediction(engine, aircraft):
    app03 = _app03(engine)
    if app03 is None:
        return {"callsign": aircraft.callsign, "status": "unavailable",
                "reason": "APP03 geometry unavailable"}
    distance = _arrival_distance_to_app03(engine, aircraft, app03)
    speed = float(getattr(aircraft, "speed_kts", 0) or 0)
    if distance is None or speed <= 0:
        return {"callsign": aircraft.callsign, "status": "unavailable",
                "distance_to_app03_nm": distance, "reason": "trajectory or groundspeed unavailable"}
    at_threshold = distance <= APPROACH_CAPTURE_NM
    eta = 0.0 if at_threshold else distance / speed * 3600.0
    current_altitude = float(getattr(aircraft, "altitude_ft", 0) or 0)
    if at_threshold and current_altitude > APPROACH_DECISION_ALTITUDE_FT:
        at_threshold = False
    return {"callsign": aircraft.callsign,
            "status": "at_or_past_app03" if at_threshold else "behind_app03",
            "distance_to_app03_nm": round(distance, 3), "groundspeed_kts": speed,
            "eta_to_app03_seconds": round(eta, 1),
            "altitude_ft": current_altitude,
            "decision_altitude_ft": APPROACH_DECISION_ALTITUDE_FT}


def departure_availability(engine, departure):
    """Recompute current APP03 and runway gap on every Tower/engine validation."""
    occupancy = departure_occupancy_seconds(engine, departure)
    margin = _setting("TOWER_DEPARTURE_SAFETY_MARGIN_SECONDS", DEFAULT_SAFETY_MARGIN_SECONDS)
    arrivals = []
    for aircraft in engine.manager.all():
        if (aircraft is departure or (getattr(aircraft, "phase", "") not in {"ARRIVAL", "FINAL"}
                                      and not getattr(aircraft, "approach_complete", False))):
            continue
        prediction = arrival_app03_prediction(engine, aircraft)
        arrivals.append(prediction)
    blockers = [item for item in arrivals if item.get("status") != "behind_app03"
                or item.get("eta_to_app03_seconds") is None
                or item["eta_to_app03_seconds"] <= occupancy + margin]
    return {"app03": {"position": _app03(engine),
                       "decision_altitude_ft": APPROACH_DECISION_ALTITUDE_FT},
            "runway_occupancy": {
                "entry_node": "910", "physical_end_node": "0",
                "distance_nm": round(float((engine.tower_operational_graph or {}).get(
                    "runway_length_nm", engine.runway.length_nm)), 3),
                "estimated_seconds": round(occupancy, 1),
                "owner": engine.runway_manager.snapshot().get("owner")},
            "departure_occupancy_seconds": round(occupancy, 1),
            "safety_margin_seconds": margin,
            "prediction_uncertainty_seconds": 0.0,
            "arrivals": arrivals,
            "available": not blockers,
            "blocking_arrivals": [item["callsign"] for item in blockers]}


def arrival_reservation_required(engine, arrival):
    """Protect arrivals at APP03 or earlier when a queued departure lacks gap."""
    if getattr(arrival, "approach_complete", False):
        return True
    prediction = arrival_app03_prediction(engine, arrival)
    if prediction.get("status") != "behind_app03":
        return True
    entry = engine.departure_queue.first()
    departure = entry.get("aircraft") if entry else None
    if departure is None:
        return False
    occupancy = departure_occupancy_seconds(engine, departure)
    margin = _setting("TOWER_DEPARTURE_SAFETY_MARGIN_SECONDS", DEFAULT_SAFETY_MARGIN_SECONDS)
    eta = prediction.get("eta_to_app03_seconds")
    return eta is None or eta <= occupancy + margin
