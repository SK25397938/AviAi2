"""Observation-only synthetic traffic forecasts. Coordinates and headings use degrees,
altitudes use feet, speeds use knots, rates use ft/min and offsets use simulation seconds.
The worker receives only immutable records, with nested state serialized at capture.
"""
import hashlib
import json
import logging
import math
import uuid
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from threading import RLock

from app.aircraft.aircraft_type import get_aircraft_performance
from app.intelligence.approach_ai import ApproachAI
from app.intelligence.guidance_ai import GuidanceAI
from app.navigation.speed_conversion import indicated_to_true_airspeed
from app.simulation.physics import move_aircraft, TURN_RATE_DEG_PER_SEC

log = logging.getLogger(__name__)
MOTION = ("lat", "lon", "altitude_ft", "speed_kts", "heading_deg", "vertical_speed_fpm")
TARGETS = ("target_heading_deg", "target_speed_kts", "target_altitude_ft",
           "target_vertical_speed_fpm")
STAGED = {"HOLDING_AT_H10", "TAKEOFF_AUTHORIZED", "QUEUED"}


@dataclass(frozen=True)
class PredictionConfig:
    horizon_s: int = 600
    sample_interval_s: int = 5

    def __post_init__(self):
        if not 1 <= self.sample_interval_s <= self.horizon_s <= 600:
            raise ValueError("Invalid trajectory sampling interval or horizon")


@dataclass(frozen=True)
class FleetInput:
    generation: str
    session: str | None
    tick: int
    sim_time: str
    aircraft: tuple[bytes, ...]
    config: PredictionConfig


def encode(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode()


def finite(value):
    return type(value) in (float, int) and math.isfinite(value)


def coordinates(lat, lon):
    return finite(lat) and finite(lon) and abs(lat) <= 90 and abs(lon) <= 180


def _capture_record(engine, ac, aircraft_id):
    state = {key: getattr(ac, key, None) for key in (*MOTION, *TARGETS, "aircraft_type",
             "state", "phase", "star_vertical_guidance")}
    state["departure_max_climb_rate_fpm"] = getattr(ac, "departure_max_climb_rate_fpm", 1500)
    route = list(ac.route)
    cursor = ac.route_index
    target = ac.target_node
    hold = engine.holding_manager.state_for(ac)
    direct = ac.clearance.direct_node
    intent = dict(route=route, cursor=cursor, target=target, assigned=ac.assigned_node,
                  clearance=vars(ac.clearance), active_clearance=vars(ac.active_clearance),
                  performance=get_aircraft_performance(ac.aircraft_type),
                  queue=getattr(ac, "departure_queue_state", None), on_ground=ac.on_ground,
                  approach_cursor=getattr(ac, "approach_index", None))
    legs = []
    end = "fixed_commands"
    if hold:
        intent["hold"] = {k: hold.get(k) for k in ("holding_waypoints", "original_route",
            "next_circuit_end_index", "hold_episode_id", "rejoin_node", "rejoin_waypoint", "holding_route_id")}
        definition = next((r for r in engine.holding_manager.holding_routes
                           if r.get("id") == hold.get("holding_route_id")), {})
        intent["hold"]["turn_direction"] = definition.get("turn_direction")
    if intent["queue"] in STAGED:
        end = "awaiting_takeoff_clearance"
    elif ac.on_ground or ac.state == "TAXI":
        end = "ground_movement"
    elif ac.phase == "FINAL" and not hold:
        points = engine.approach_ai.approach_points
        index = intent["approach_cursor"]
        if isinstance(index, int) and 0 <= index < len(points) and points[index]["id"] == target:
            legs = [(i, p["id"], p["latitude"], p["longitude"], p["altitude_ft"])
                    for i, p in enumerate(points) if i >= index]
            end = "approach_complete"
            intent["approach_speeds"] = {p["id"]: engine.approach_ai._get_speed(ac, p["id"])
                                          for p in points[index:]}
            intent["speed_ceiling"] = getattr(ac, "_sequence_speed_ceiling", None)
        else:
            end = "unresolved_approach"
    elif getattr(ac, "_approach_clearance_waiting", False):
        end = "awaiting_approach_clearance"
    elif route or target or direct or hold:
        end = "route_end"
        if hold:
            end = "hold_release_undetermined"
        elif ac.state == "HOLDING":
            end = "unresolved_hold"
        candidates = (cursor, cursor + 1) if ac.phase == "ARRIVAL" and not hold else (cursor + 1, cursor)
        start = next((i for i in candidates
                      if 0 <= i < len(route) and route[i] == target), None)
        if direct and direct != target and direct != ac.assigned_node:
            end = "conflicting_direct_to"
        elif start is None and target and target == direct and not hold:
            route, start, end = [target], 0, "direct_to_continuation_unknown"
        elif start is None:
            end = "unresolved_route_cursor"
        if start is not None and end in {"route_end", "direct_to_continuation_unknown",
                                          "hold_release_undetermined"}:
            stop = hold["next_circuit_end_index"] + 1 if hold else len(route)
            trigger = engine.arrival_routes.get(getattr(ac, "arrival_route_id", None), {}).get("approach_trigger")
            for i in range(start, min(stop, len(route))):
                name = route[i]
                node = engine.graph.nodes.get(name) or {}
                legs.append((i, name, node.get("lat"), node.get("lon"), None))
                if not hold and trigger and name == trigger:
                    end = "approach_handoff_undetermined"
                    break
    elif ac.state == "HOLDING" or getattr(ac, "arrival_route_id", None) or ac.phase == "APPROACH_COMPLETE":
        end = "unresolved_route_cursor"
    revision = hashlib.sha256(encode([intent, legs, end, ac.phase,
                                       [state[k] for k in TARGETS]])).hexdigest()
    return dict(id=aircraft_id, callsign=ac.callsign, phase=ac.phase, state=state,
                intent=intent, legs=legs, end=end, revision=revision)


def capture(engine, ac, aircraft_id):
    return encode(_capture_record(engine, ac, aircraft_id))


def sample(ac, offset):
    return dict(offset_s=offset, lat_deg=ac.lat, lon_deg=ac.lon, altitude_ft=ac.altitude_ft,
                groundspeed_kt=ac.speed_kts, heading_deg=ac.heading_deg)


class _DetachedAircraft:
    """Attribute storage for the existing scalar physics integrator."""
    __slots__ = (*MOTION, *TARGETS, "aircraft_type", "state", "phase",
                 "star_vertical_guidance", "departure_max_climb_rate_fpm")

    def __init__(self, state):
        for name, value in state.items():
            setattr(self, name, value)


class _BearingToFix:
    """Cache the fixed endpoint terms of navigation.vectoring.heading_between."""
    __slots__ = ("lon_rad", "sin_lat", "cos_lat")

    def __init__(self, lat, lon):
        self.lon_rad = math.radians(lon)
        lat_rad = math.radians(lat)
        self.sin_lat = math.sin(lat_rad)
        self.cos_lat = math.cos(lat_rad)

    def from_position(self, lat, lon):
        lat = math.radians(lat)
        delta = self.lon_rad - math.radians(lon)
        x = math.sin(delta) * self.cos_lat
        y = math.cos(lat) * self.sin_lat - math.sin(lat) * self.cos_lat * math.cos(delta)
        return (math.degrees(math.atan2(x, y)) + 360) % 360


def rollout(raw, config):
    inp = json.loads(raw)
    ac = _DetachedAircraft(inp["state"])
    legs, end = inp["legs"], inp["end"]
    missing = [k for k in MOTION if not finite(getattr(ac, k, None))]
    quality = dict(assumptions=["current commands persist except for known route and approach guidance",
                                "future controller decisions excluded"],
                   missing_fields=missing, quality_flags=[])
    result = dict(aircraft_id=inp["id"], callsign=inp["callsign"], phase=inp["phase"],
                  intent_revision=inp["revision"], status="unavailable", coverage_s=0,
                  termination_reason=end, samples=[], waypoint_events=[], quality=quality)
    if missing or not coordinates(ac.lat, ac.lon) or ac.speed_kts < 0:
        quality["quality_flags"].append("invalid_motion")
        result["termination_reason"] = "invalid_motion"
        return result
    samples = result["samples"]
    samples.append(sample(ac, 0))
    for field in (*TARGETS, "departure_max_climb_rate_fpm"):
        if getattr(ac, field) is not None and not finite(getattr(ac, field)):
            missing.append(field)
            result["termination_reason"] = "invalid_command"
            return result
    if end == "awaiting_takeoff_clearance" and ac.speed_kts == 0:
        result["status"] = "stationary"
        quality["quality_flags"].append("departure_time_unknown")
        return result
    if not legs and end != "fixed_commands":
        quality["quality_flags"].append(end)
        return result
    if end == "hold_release_undetermined":
        quality["quality_flags"].append("continuation_conditional_on_release")
    index = 0
    elapsed = 0
    previous_position = None
    hold = inp["intent"].get("hold")
    hold_names = {p["name"] for p in hold["holding_waypoints"]} if hold else set()
    bearings = [_BearingToFix(p[2], p[3]) if coordinates(p[2], p[3]) else None for p in legs]
    result["status"] = "partial"
    while True:
        if legs:
            occurrence, name, lat, lon, altitude = legs[index]
            if bearings[index] is None:
                missing.append(f"coordinates[{occurrence}] {name}")
                end = "missing_waypoint_geometry"
                break
            planar = not hold and altitude is None and ac.phase in {"DEPARTURE", "CRUISE"}
            distance = (math.hypot(ac.lat - lat, ac.lon - lon) if planar else
                        GuidanceAI._distance_nm(ac.lat, ac.lon, lat, lon))
            radius = GuidanceAI.ARRIVAL_WAYPOINT_CAPTURE_DISTANCE
            if altitude is not None:
                radius = ApproachAI.CAPTURE_DISTANCE_KM / 1.852
            elif hold:
                if name in hold_names and name != hold["rejoin_waypoint"]:
                    radius = max(radius, ac.speed_kts / (3600 * math.radians(TURN_RATE_DEG_PER_SEC))
                                 + ac.speed_kts / 7200)
            elif planar:
                radius = GuidanceAI.WAYPOINT_CAPTURE_DISTANCE
            passed = (not planar and previous_position is not None and distance > radius and
                      distance <= radius + ac.speed_kts / 3600 + 0.01 and
                      GuidanceAI._distance_to_segment_nm(lat, lon, previous_position,
                                                          (ac.lat, ac.lon)) <= radius)
            if distance <= radius or passed:
                result["waypoint_events"].append(dict(fix_id=name, leg_index=occurrence,
                    eta_offset_s=elapsed, conditional=False))
                index += 1
                if index == len(legs):
                    break
                _, _, lat, lon, altitude = legs[index]
                if bearings[index] is None:
                    continue
            ac.target_heading_deg = bearings[index].from_position(ac.lat, ac.lon)
            if altitude is not None:
                ias = inp["intent"]["approach_speeds"].get(legs[index][1])
                if ias is not None:
                    speed = indicated_to_true_airspeed(ias, altitude)
                    ceiling = inp["intent"]["speed_ceiling"]
                    ac.target_speed_kts = min(speed, ceiling) if finite(ceiling) else speed
                ac.target_altitude_ft = altitude
                minutes = max(GuidanceAI._distance_nm(ac.lat, ac.lon, lat, lon) * 60 /
                              max(1, ac.speed_kts), 0.1)
                ac.target_vertical_speed_fpm = max(-1500, min(1500, (altitude-ac.altitude_ft)/minutes))
        if elapsed == config.horizon_s:
            result["status"], end = "complete", "horizon"
            break
        previous_position = (ac.lat, ac.lon)
        move_aircraft(ac, 1)
        elapsed += 1
        if elapsed % config.sample_interval_s == 0:
            samples.append(sample(ac, elapsed))
    if samples[-1]["offset_s"] != elapsed:
        samples.append(sample(ac, elapsed))
    result.update(coverage_s=elapsed, termination_reason=end)
    return result


def predict(fleet):
    aircraft = []
    for raw in fleet.aircraft:
        try:
            aircraft.append(rollout(raw, fleet.config))
        except (TypeError, ValueError, IndexError, KeyError, ArithmeticError):
            # Malformed optional guidance on one aircraft cannot suppress its peers.
            inp = json.loads(raw)
            aircraft.append(dict(aircraft_id=inp["id"], callsign=inp["callsign"],
                phase=inp["phase"], intent_revision=inp["revision"], samples=[], waypoint_events=[],
                coverage_s=0, termination_reason="invalid_guidance", status="unavailable",
                quality=dict(assumptions=[], missing_fields=[], quality_flags=["invalid_guidance"])))
    return encode(dict(schema_version=1, model_version="1.0", world_generation=fleet.generation,
        session_id=fleet.session, source_tick=fleet.tick, source_sim_time=fleet.sim_time,
        horizon_s=fleet.config.horizon_s, sample_interval_s=fleet.config.sample_interval_s,
        aircraft=aircraft))


class PredictionCoordinator:
    """A single worker process and a replaceable pending fleet. No live objects cross IPC."""

    def __init__(self, config=PredictionConfig(), executor=None):
        self.config = config
        self.lock = RLock()
        self.executor = executor
        self.closed = False
        self.running = self.pending = self.result = None
        self.reset(None)

    def reset(self, engine):
        with self.lock:
            self.engine = engine
            self.generation = uuid.uuid4().hex
            self.tick = 0
            self.identities = {}
            self.intent_revisions = ()
            self.pending = self.result = None

    def observe(self, engine, session, sim_time):
        with self.lock:
            if self.closed:
                return
            if engine is not self.engine:
                self.reset(engine)
            self.tick += 1
            tick, generation = self.tick, self.generation
            previous = self.identities
        identities, records, revisions = {}, [], []
        for ac in engine.manager.all():
            old = previous.get(id(ac))
            identity = old[1] if old and old[0] is ac else uuid.uuid4().hex
            identities[id(ac)] = (ac, identity)
            try:
                record = _capture_record(engine, ac, identity)
                records.append(encode(record))
                revisions.append(record["revision"])
            except (TypeError, ValueError, KeyError, AttributeError, IndexError, OverflowError):
                records.append(encode(dict(id=identity, callsign=ac.callsign, phase=ac.phase,
                    state={}, legs=[], revision=None, end="invalid_prediction_input")))
                revisions.append(None)
        fleet = FleetInput(generation, session, tick, sim_time, tuple(records), self.config)
        with self.lock:
            if self.closed or generation != self.generation or tick != self.tick:
                return
            if previous.keys() != identities.keys() or self.intent_revisions != tuple(revisions):
                self.result = None
            self.identities = identities
            self.intent_revisions = tuple(revisions)
            if self.running is None:
                self._submit(fleet)
            else:
                self.pending = fleet

    def _submit(self, fleet):
        if self.executor is None:
            self.executor = ProcessPoolExecutor(max_workers=1)
        future = self.executor.submit(predict, fleet)
        self.running = future
        future.add_done_callback(lambda done: self._finished(done, fleet))

    def _finished(self, future, fleet):
        with self.lock:
            if future is not self.running:
                return
            self.running = None
            try:
                data = future.result()
                if not self.closed and fleet.generation == self.generation and fleet.tick == self.tick:
                    self.result = (fleet.tick, data)
            except Exception as exc:
                log.exception("Fleet prediction failed at simulation tick %s", fleet.tick)
                if isinstance(exc, BrokenProcessPool):
                    self.executor.shutdown(wait=False)
                    self.executor = None
            pending, self.pending = self.pending, None
            if pending and not self.closed:
                self._submit(pending)

    def latest(self):
        with self.lock:
            result, tick = self.result, self.tick
        if result:
            forecast = json.loads(result[1])
            forecast["age_sim_seconds"] = tick - result[0]
            return forecast
        return None

    def close(self):
        with self.lock:
            self.closed = True
            self.reset(None)
            executor = self.executor
        if executor:
            executor.shutdown(wait=True, cancel_futures=True)
