import json
import csv
import logging
import math
import re
from pathlib import Path


class NavigationLoader:
    """Read an airport's procedure database exported by NavigationWriter."""

    def __init__(self, airport):
        self.directory = Path(__file__).resolve().parents[2] / "data/navigation" / airport.upper()

    def load(self, filename):
        with (self.directory / filename).open(encoding="utf-8") as source:
            return json.load(source)


BASE = Path("data/airports/VABB")

ROUTES_FILE = (
    Path(__file__).resolve().parent
    / "routes"
    / "vabb_routes.json"
)

ARRIVAL_PROFILES_FILE = (
    Path(__file__).resolve().parents[1]
    / "config"
    / "vabb_arrival_profiles.json"
)
STAR_PROFILE_CSV = (
    Path(__file__).resolve().parents[1]
    / "config"
    / "vabb_rwy27_star_profiles.csv"
)
DEPARTURE_PROFILE_CSV = (
    Path(__file__).resolve().parents[1]
    / "config"
    / "rwy27_departure_speed_height_profiles_realistic.csv"
)
DEPARTURE_DESTINATION_MAP_FILE = (
    Path(__file__).resolve().parents[1]
    / "config"
    / "vabb_destination_sids.json"
)

DEPARTURE_ROUTES_FILE = (
    Path(__file__).resolve().parents[2]
    / "vabb_departure.json"
)
logger = logging.getLogger(__name__)


MUMBAI_FIR_AIRWAYS_FILE = (
    Path(__file__).resolve().parents[2] / "mumbai_fir_airways.json"
)


def load_airport():

    with open(
        BASE / "airport.json",
        encoding="utf-8"
    ) as file:

        return json.load(file)


def load_runways():

    with open(
        BASE / "runways.json",
        encoding="utf-8"
    ) as file:

        return json.load(file)


def load_navigation():

    with open(
        BASE / "navigation.json",
        encoding="utf-8"
    ) as file:

        return json.load(file)


def load_mumbai_fir_airways():
    """Load and validate the Mumbai FIR airway reference dataset.

    Waypoints retain their source fields and gain the navigation-standard
    ``name``, ``lat`` and ``lon`` aliases. Unverified airway records remain
    reference data; this loader does not derive legs or connections.
    """
    try:
        with MUMBAI_FIR_AIRWAYS_FILE.open(encoding="utf-8") as file:
            payload = json.load(file)
    except FileNotFoundError as exc:
        raise FileNotFoundError(
            f"Mumbai FIR airway dataset not found: {MUMBAI_FIR_AIRWAYS_FILE}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Malformed Mumbai FIR airway JSON at {MUMBAI_FIR_AIRWAYS_FILE}: {exc}"
        ) from exc

    if not isinstance(payload, dict):
        raise ValueError("Mumbai FIR airway dataset must be a JSON object")
    required_fields = {
        "dataset_name", "source_file", "source_section", "airway_count",
        "coordinate_order", "sequence_warning", "airways",
    }
    missing_fields = sorted(required_fields - payload.keys())
    if missing_fields:
        raise ValueError(
            "Mumbai FIR airway dataset is missing required fields: "
            + ", ".join(missing_fields)
        )
    if not isinstance(payload["airways"], list):
        raise ValueError("Mumbai FIR airway dataset field 'airways' must be a list")
    if isinstance(payload["airway_count"], bool) or not isinstance(payload["airway_count"], int):
        raise ValueError("Mumbai FIR airway dataset field 'airway_count' must be an integer")
    if payload["airway_count"] != len(payload["airways"]):
        raise ValueError(
            f"Mumbai FIR airway_count is {payload['airway_count']}, but "
            f"{len(payload['airways'])} airway records were found"
        )

    normalized_airways = []
    seen_airways = set()
    for airway_index, source_airway in enumerate(payload["airways"]):
        context = f"airways[{airway_index}]"
        if not isinstance(source_airway, dict):
            raise ValueError(f"Invalid {context}: airway record must be an object")
        airway_required = {
            "airway", "waypoint_sequence_ordered", "sequence_status",
            "waypoint_count", "waypoints", "geometry_coordinates_lat_lon",
            "source_note",
        }
        missing = sorted(airway_required - source_airway.keys())
        airway_id = source_airway.get("airway")
        label = f"airway {airway_id!r}" if airway_id else context
        if missing:
            raise ValueError(f"Invalid {label}: missing required fields: {', '.join(missing)}")
        if not isinstance(airway_id, str) or not airway_id.strip():
            raise ValueError(f"Invalid {context}: airway identifier must be a non-empty string")
        airway_id = airway_id.strip()
        if airway_id in seen_airways:
            raise ValueError(f"Duplicate airway identifier {airway_id!r}")
        seen_airways.add(airway_id)

        ordered = source_airway["waypoint_sequence_ordered"]
        status = source_airway["sequence_status"]
        if not isinstance(ordered, bool):
            raise ValueError(f"Invalid airway {airway_id}: waypoint_sequence_ordered must be boolean")
        valid_statuses = ({"ordered_in_source"} if ordered else
                          {"order_unverified", "missing_from_provided_source"})
        if status not in valid_statuses:
            raise ValueError(
                f"Invalid airway {airway_id}: sequence_status {status!r} conflicts "
                f"with waypoint_sequence_ordered={ordered} (expected one of "
                f"{sorted(valid_statuses)!r})"
            )
        if isinstance(source_airway["waypoint_count"], bool) or not isinstance(source_airway["waypoint_count"], int):
            raise ValueError(f"Invalid airway {airway_id}: waypoint_count must be an integer")
        source_waypoints = source_airway["waypoints"]
        if not isinstance(source_waypoints, list):
            raise ValueError(f"Invalid airway {airway_id}: waypoints must be a list")
        if source_airway["waypoint_count"] != len(source_waypoints):
            raise ValueError(
                f"Invalid airway {airway_id}: waypoint_count is {source_airway['waypoint_count']}, "
                f"but {len(source_waypoints)} waypoint records were found"
            )

        normalized_waypoints = []
        seen_waypoints = set()
        for waypoint_index, source_waypoint in enumerate(source_waypoints):
            waypoint_context = f"airway {airway_id}, waypoint record {waypoint_index}"
            if not isinstance(source_waypoint, dict):
                raise ValueError(f"Invalid {waypoint_context}: expected an object")
            fix = source_waypoint.get("fix")
            if not isinstance(fix, str) or not fix.strip():
                raise ValueError(f"Missing waypoint identifier in {waypoint_context}")
            fix = fix.strip()
            if fix in seen_waypoints:
                raise ValueError(f"Duplicate waypoint identifier {fix!r} in airway {airway_id}")
            seen_waypoints.add(fix)
            for coordinate in ("latitude", "longitude"):
                value = source_waypoint.get(coordinate)
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError(
                        f"Invalid {waypoint_context} {fix}: {coordinate} must be numeric"
                    )
                if not (value == value and abs(value) != float("inf")):
                    raise ValueError(
                        f"Invalid {waypoint_context} {fix}: {coordinate} must be finite"
                    )
            latitude = source_waypoint["latitude"]
            longitude = source_waypoint["longitude"]
            if not -90 <= latitude <= 90:
                raise ValueError(
                    f"Invalid airway {airway_id}, waypoint {fix}: latitude {latitude} is out of range"
                )
            if not -180 <= longitude <= 180:
                raise ValueError(
                    f"Invalid airway {airway_id}, waypoint {fix}: longitude {longitude} is out of range"
                )
            normalized_waypoint = dict(source_waypoint)
            normalized_waypoint.update(name=fix, lat=latitude, lon=longitude)
            normalized_waypoints.append(normalized_waypoint)

        normalized_airway = dict(source_airway)
        normalized_airway["airway"] = airway_id
        normalized_airway["waypoints"] = normalized_waypoints
        normalized_airway["reference_only"] = not ordered
        normalized_airways.append(normalized_airway)

    result = dict(payload)
    result["airways"] = normalized_airways
    return result


def load_arrival_routes():

    with open(
        ROUTES_FILE,
        encoding="utf-8"
    ) as file:

        routes = json.load(file)["routes"]

    return {
        route["id"]: route
        for route in routes
    }


def load_arrival_profiles():
    """Load route/waypoint constraints from the supplied STAR profile CSV."""
    profiles = {}
    try:
        with STAR_PROFILE_CSV.open(encoding="utf-8-sig", newline="") as file:
            for row in csv.DictReader(file):
                route_id = str(row.get("route_id", "")).strip()
                waypoint = str(row.get("waypoint", "")).strip().upper()
                if not route_id or not waypoint:
                    continue
                profile = {"source": "vabb_rwy27_star_profiles.csv",
                           "cum_nm": _float_or_none(row.get("cum_nm")),
                           "range_type": row.get("range_type") or "track",
                           "leg_nm": _float_or_none(row.get("leg_nm")),
                           "project_altitude_ft": _float_or_none(row.get("project_altitude_ft")),
                           "profile_altitude_ft": _float_or_none(row.get("alt_ft")),
                           "alt_basis": str(row.get("alt_basis", "")).strip(),
                           "spd_basis": str(row.get("spd_basis", "")).strip()}
                altitude = _float_or_none(row.get("alt_ft"))
                alt_basis = profile["alt_basis"].lower()
                rule = str(row.get("alt_rule", "")).strip().lower()
                if altitude is not None and alt_basis == "published":
                    kind = {"at": "AT", "at or above": "AT_OR_ABOVE",
                            "at or below": "AT_OR_BELOW"}.get(rule)
                    notation = str(row.get("alt_pub", "")).strip()
                    notation_kind = ("AT" if notation.startswith("@") else
                                     "AT_OR_ABOVE" if notation.startswith("+") else
                                     "AT_OR_BELOW" if notation.startswith("-") else None)
                    if kind and kind == notation_kind:
                        profile["altitude"] = {"type": kind, "feet": altitude}
                    else:
                        logger.warning("Unresolved published altitude route=%s waypoint=%s notation=%r rule=%r basis=%r",
                                       route_id, waypoint, notation, rule, alt_basis)
                speed = _float_or_none(row.get("spd_kt"))
                speed_basis = profile["spd_basis"].lower()
                speed_rule = str(row.get("spd_rule", "")).strip().lower()
                if speed is not None and speed_basis not in {"no published limit", ""}:
                    kind = {"at or below": "MAX", "at": "AT", "": "MAX"}.get(speed_rule)
                    notation = str(row.get("spd_pub", "")).strip()
                    notation_kind = ("AT" if notation.startswith("@") else
                                     "MAX" if notation.startswith("-") else
                                     "MAX" if speed_basis != "published" and not notation else None)
                    if kind and (speed_basis != "published" or kind == notation_kind):
                        profile["speed"] = {"type": kind, "knots": speed,
                                             "basis": "published" if speed_basis == "published" else "carried"}
                    else:
                        logger.warning("Unresolved speed profile route=%s waypoint=%s notation=%r rule=%r basis=%r",
                                       route_id, waypoint, notation, speed_rule, speed_basis)
                project = profile["project_altitude_ft"]
                restriction = profile.get("altitude")
                if project is not None and restriction is None:
                    profile["profile_altitude_ft"] = project
                elif project is not None and restriction["type"] == "AT" and restriction["feet"] != project:
                    logger.info("Published altitude takes precedence: STAR %s %s %s ft, project %s ft",
                                route_id, waypoint, restriction["feet"], project)
                profiles.setdefault(route_id, {})[waypoint] = profile
    except (OSError, csv.Error):
        profiles = {}
    if profiles:
        return profiles
    """Backward-compatible config fallback if the shipped CSV is unavailable."""
    try:
        with ARRIVAL_PROFILES_FILE.open(encoding="utf-8") as file:
            payload = json.load(file)
    except (OSError, json.JSONDecodeError):
        return {}

    routes = payload.get("routes", {}) if isinstance(payload, dict) else {}
    if not isinstance(routes, dict):
        return {}
    normalized = {}
    for route_id, waypoints in routes.items():
        if not isinstance(waypoints, dict):
            continue
        normalized[str(route_id)] = {
            str(name).upper(): profile
            for name, profile in waypoints.items()
            if isinstance(profile, dict)
        }
    return normalized


def _float_or_none(value):
    try:
        number = float(value)
        return number if number == number and abs(number) != float("inf") else None
    except (TypeError, ValueError):
        return None


def load_departure_routes():
    try:
        with DEPARTURE_ROUTES_FILE.open(encoding="utf-8") as file:
            routes = json.load(file)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Malformed departure routes JSON at {DEPARTURE_ROUTES_FILE}: {exc}"
        ) from exc

    if not isinstance(routes, dict):
        raise ValueError(
            f"Invalid departure routes JSON at key <root>: expected an object of routes"
        )

    required_fields = ("route_id", "name", "runway", "type", "waypoints")
    normalized_routes = {}
    for json_key, route in routes.items():
        context = f"{DEPARTURE_ROUTES_FILE} key {json_key!r}"
        if not isinstance(route, dict):
            raise ValueError(f"Invalid departure route at {context}: expected an object")

        missing = [field for field in required_fields if field not in route]
        if missing:
            raise ValueError(
                f"Invalid departure route at {context}: missing required field(s): "
                + ", ".join(missing)
            )
        for field in ("route_id", "name", "runway", "type"):
            value = route[field]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(
                    f"Invalid departure route at {context}, field {field!r}: "
                    "expected a non-empty string"
                )
        route_id = route["route_id"].strip()
        if route_id != str(json_key):
            raise ValueError(
                f"Invalid departure route at {context}, field 'route_id': "
                f"value {route_id!r} does not match its JSON key"
            )
        if route_id in normalized_routes:
            raise ValueError(
                f"Invalid departure route at {context}, field 'route_id': "
                f"duplicate route id {route_id!r}"
            )

        waypoints = route["waypoints"]
        if not isinstance(waypoints, list) or not waypoints:
            raise ValueError(
                f"Invalid departure route at {context}, field 'waypoints': "
                "expected a non-empty list"
            )
        for index, waypoint in enumerate(waypoints):
            waypoint_context = f"{context} key 'waypoints'[{index}]"
            if not isinstance(waypoint, dict):
                raise ValueError(
                    f"Invalid departure waypoint at {waypoint_context}: expected an object"
                )
            for field in ("name", "latitude", "longitude", "altitude", "speed"):
                if field not in waypoint:
                    raise ValueError(
                        f"Invalid departure waypoint at {waypoint_context}: "
                        f"missing required field {field!r}"
                    )
            if not isinstance(waypoint["name"], str) or not waypoint["name"].strip():
                raise ValueError(
                    f"Invalid departure waypoint at {waypoint_context}, key 'name': "
                    "expected a non-empty string"
                )
            for field, lower, upper in (("latitude", -90, 90), ("longitude", -180, 180)):
                value = waypoint[field]
                if (isinstance(value, bool) or not isinstance(value, (int, float))
                        or not math.isfinite(value) or not lower <= value <= upper):
                    raise ValueError(
                        f"Invalid departure waypoint at {waypoint_context}, key {field!r}: "
                        f"expected a finite number between {lower} and {upper}"
                    )
            for field in ("altitude", "speed"):
                if not isinstance(waypoint[field], dict):
                    raise ValueError(
                        f"Invalid departure waypoint at {waypoint_context}, key {field!r}: "
                        "expected an object"
                    )

        normalized_routes[route_id] = route

    return normalized_routes


def load_departure_destination_map():
    """Load the explicit destination-to-SID map used by scheduled departures."""
    try:
        with DEPARTURE_DESTINATION_MAP_FILE.open(encoding="utf-8") as file:
            payload = json.load(file)
    except (OSError, json.JSONDecodeError):
        return {}
    mapping = payload.get("destinations", {}) if isinstance(payload, dict) else {}
    if not isinstance(mapping, dict):
        return {}
    return {str(destination).strip().upper(): str(route_id).strip()
            for destination, route_id in mapping.items()
            if str(destination).strip() and str(route_id).strip()}


def load_departure_profiles():
    """Load route, aircraft, and waypoint matched RWY27 departure profiles."""
    profiles = {}
    try:
        with DEPARTURE_PROFILE_CSV.open(encoding="utf-8-sig", newline="") as file:
            for row in csv.DictReader(file):
                route_id = str(row.get("route", "")).strip()
                route_name = str(row.get("route_name", "")).strip().upper()
                aircraft = str(row.get("aircraft", "")).strip().upper()
                waypoint = str(row.get("waypoint", "")).strip().upper()
                if not all((route_id, route_name, aircraft, waypoint)):
                    continue
                profile = dict(row)
                for field in ("seq", "lat", "lon", "leg_nm", "dist_from_runway_nm",
                              "alt_ft", "ias_kt", "gs_kt", "climb_ft_per_nm", "vs_fpm"):
                    profile[field] = _float_or_none(row.get(field))
                profile["pub_alt_constraint"] = _parse_published_constraint(row.get("pub_alt"), "ft")
                profile["pub_speed_constraint"] = _parse_published_constraint(row.get("pub_spd"), "kt")
                profiles.setdefault((route_id, route_name, aircraft), []).append(profile)
    except (OSError, csv.Error):
        logger.exception("Unable to load RWY27 departure profiles from %s", DEPARTURE_PROFILE_CSV)
        return {}
    for rows in profiles.values():
        rows.sort(key=lambda item: item.get("seq") if item.get("seq") is not None else float("inf"))
    return profiles


def _parse_published_constraint(value, default_unit):
    text = str(value or "").strip().replace(",", "")
    match = re.fullmatch(r"(>=|<=|>|<|=|@)?\s*(-?\d+(?:\.\d+)?)\s*(ft|feet|kt|kts|knots)?", text, re.IGNORECASE)
    if not match:
        return None
    operator = match.group(1) or "="
    unit = (match.group(3) or default_unit).lower()
    return {"operator": operator, "value": float(match.group(2)), "unit": unit}
