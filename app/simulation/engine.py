
import json
import heapq
import uuid
import logging
import math
import os
import random
import time
import csv
from threading import RLock
from pathlib import Path
from datetime import datetime

from app.weather import weather_store
from app.simulation.manager import AircraftManager
from app.simulation.departure_queue import DepartureQueue
from app.simulation.runway_manager import RunwayManager
from app.simulation.atc_orchestrator import atc_orchestrator
from app.simulation.clock import simulation_clock
from app.simulation.holding_manager import HoldingManager
from app.simulation.spawn import spawn_aircraft
from app.simulation.physics import CLIMB_RATE_FPM, move_aircraft, TURN_RATE_DEG_PER_SEC
from app.simulation.aircraft_db import AircraftDatabase
from app.simulation.traffic_manager import TrafficManager
from app.simulation.traffic_scheduler import TrafficScheduler
from app.aircraft.aircraft_type import AIRCRAFT_PERFORMANCE, get_aircraft_performance
from app.navigation.speed_conversion import mach_to_true_airspeed, true_to_indicated_airspeed
from app.intelligence.instruction_manager import InstructionManager, instruction_manager
from app.intelligence.arrival_manager import ArrivalManager
from app.intelligence.arrival_ai import ArrivalAI
from app.intelligence.guidance_ai import GuidanceAI
from app.intelligence.approach_ai import ApproachAI
from app.intelligence.landing_ai import LandingAI
from app.intelligence.trajectory import apply_arrival_separation
from app.intelligence.mistral.controller import groq_controller as mistral_controller
from app.navigation.runway import Runway
from app.navigation.centerline import build_centerline
from app.navigation.grid_builder import build_grid
from app.navigation.graph_builder import build_graph
from app.navigation.loader import (load_arrival_profiles, load_arrival_routes,
                                   load_departure_routes, load_departure_profiles,
                                   load_departure_destination_map,
                                   load_mumbai_fir_airways)
from app.navigation.arrival_profile import (arrival_schedule_groundspeed,
                                            resolve_spawn_altitude,
                                            resolve_spawn_speed)
from app.navigation.departure_profile import (departure_speed_limit_gs,
                                              match_departure_profile)
from app.navigation.speed_conversion import (indicated_to_true_airspeed,
                                             true_to_indicated_airspeed)
from app.navigation.vectoring import heading_between
from app.config.separation import MIN_HORIZONTAL_SEPARATION_NM


class SimulationEngine:

    MAX_DEPARTURE_AIRWAY_TURN_DEG = 120.0
    TAKEOFF_CLEARANCE_DELAY_SECONDS = 0.0
    DEPARTURE_STAGING_DELAY_SECONDS = 2.0
    CRUISE_SPAWN_INTERVAL_SECONDS = 60.0
    TEST_DEPARTURE_QUEUE_CAPACITY = 8
    CRUISE_SPAWN_AIRWAYS = ("V1", "W14", "G450", "A474", "B459", "P751", "N571",
                           "W28", "Q19", "Q29", "Z1", "G208", "Q1", "W61", "L505")
    CRUISE_AIRCRAFT_TYPES = ("A320", "B737", "A359", "B788", "B77W", "B748", "A388")

    SEQUENCING_WINDOW_NM = 35.0
    MIN_MERGE_SEPARATION_NM = MIN_HORIZONTAL_SEPARATION_NM
    MIN_VERTICAL_SEPARATION_FT = HoldingManager.MIN_VERTICAL_SEPARATION_FT
    CONFLICT_WARNING_DISTANCE_NM = 6.0
    PREDICTION_LOOKAHEAD_SECONDS = 120.0
    SEQUENCING_DECISION_HORIZON_SECONDS = 600.0
    MAX_SEQUENCING_SPEED_DELTA_KTS = 10.0
    CRITICAL_SEPARATION_NM = 1.0

    def __init__(
        self,
        airport_lat=19.0887,
        airport_lon=72.8679,
        session_mode="NORMAL",
        session_id=None,
    ):

        self.session_mode = str(session_mode).upper()
        self._decision_scope_id = session_id or uuid.uuid4().hex
        self.session_id = session_id
        self.normal_generation_allowed = lambda: True
        self._test_spawn_sequence = 0

        self.instructions = InstructionManager() if session_mode == "TEST" else instruction_manager
        self.manager = AircraftManager()
        self.departure_queue = DepartureQueue()
        self._cruise_spawn_elapsed = 0.0
        self._cruise_spawn_sequence = 0
        self._cruise_spawn_airway_cursor = 0
        airport_data = json.loads((Path(__file__).resolve().parents[2]
                                   / "data" / "airports" / "VABB.json").read_text(encoding="utf-8"))
        holding_positions = airport_data.get("holding_positions", [])
        if len(holding_positions) < 10 or not holding_positions[9].get("position"):
            raise ValueError("Configured VABB H10 holding position is unavailable")
        h10_lon, h10_lat = holding_positions[9]["position"]
        self.departure_h10 = {"lat": h10_lat, "lon": h10_lon}
        self.departure_staging_position = self.departure_h10
        self.taxi_graph = None
        self.tower_operational_graph = None
        self.taxi_holding_points = {}
        self.taxiway_names = []
        try:
            from app.airport.graph.builder import AirportGraphBuilder
            airport_path = Path(__file__).resolve().parents[2] / "data" / "airports" / "VABB.json"
            self.taxi_graph = AirportGraphBuilder(airport_path).build()
            from app.simulation.tower_graph import build_tower_graph
            self.tower_operational_graph = build_tower_graph(
                airport_path, Path(__file__).resolve().parents[2] / "data" / "semantics" / "VABB.json")
            self.taxi_holding_points = dict(self.taxi_graph.holding_points)
            semantics = json.loads((Path(__file__).resolve().parents[2]
                                    / "data" / "semantics" / "VABB.json").read_text(encoding="utf-8"))
            self.taxiway_names = sorted({item.get("name") for item in semantics.get("taxiways", [])
                                         if isinstance(item.get("name"), str)})
            h10_node = self.taxi_holding_points.get("H10")
            if h10_node is not None and h10_node in self.taxi_graph.nodes:
                point = self.taxi_graph.nodes[h10_node]
                self.departure_staging_position = {"lat": point.latitude, "lon": point.longitude}
        except (OSError, KeyError, TypeError, ValueError) as error:
            logging.getLogger(__name__).warning("VABB taxi graph unavailable: %s", error)
        self._departure_stage_delay = 0.0
        self._departure_call_sequence = 0

        self.aircraft_db = AircraftDatabase(
            ":memory:" if self.session_mode == "TEST" else "data/simulation/aircraft.sqlite"
        )

        traffic_database_path = (":memory:" if self.session_mode == "TEST"
                                  else "data/simulation/traffic.sqlite")
        self.traffic_manager = TrafficManager(
            seed_database=self.session_mode != "TEST",
            database_path=traffic_database_path,
        )

        if self.session_mode == "TEST":
            self.scheduler = TrafficScheduler(initialize=False, database_path=":memory:")
        else:
            self.scheduler = TrafficScheduler()

        self.airport_lat = airport_lat
        self.airport_lon = airport_lon

        self.runway = Runway(
            ident="27",
            threshold_lat=airport_lat,
            threshold_lon=airport_lon,
            heading=270,
            length_nm=float((self.tower_operational_graph or {}).get("runway_length_nm") or 0.0)
        )
        self.runway_manager = RunwayManager(self.runway.ident)

        self.centerline = build_centerline(
            self.runway
        )

        self.grid = build_grid(
            self.centerline,
            self.runway
        )

        self.graph = build_graph(
            self.grid
        )
        try:
            self.mumbai_fir_airways = load_mumbai_fir_airways()
        except (OSError, ValueError) as error:
            logging.getLogger(__name__).error(
                "Mumbai FIR airway data unavailable; SID aircraft will remain active: %s",
                error,
            )
            self.mumbai_fir_airways = {"airways": [], "requested_airways": []}
        self.navigable_airways = {}

        self.arrival_routes = load_arrival_routes()
        self.arrival_profiles = load_arrival_profiles()
        self.departure_routes = load_departure_routes()
        self.departure_profiles = load_departure_profiles()
        self.departure_destination_map = load_departure_destination_map()
        self._test_departure_generation_enabled = (
            self.session_mode == "TEST"
            and os.getenv("TEST_MODE_AUTO_DEPARTURES", "true").strip().lower()
            in {"1", "true", "yes", "on"}
        )
        self._test_departure_rng = random.Random()
        self._test_departure_pending = []
        self._test_departure_sequence = 0
        self._test_departure_generation_elapsed = 0.0
        try:
            minimum_interval = float(os.getenv(
                "TEST_MODE_DEPARTURE_INTERVAL_MIN_SECONDS", "25"))
        except (TypeError, ValueError):
            minimum_interval = 25.0
        if not math.isfinite(minimum_interval):
            minimum_interval = 25.0
        minimum_interval = max(1.0, minimum_interval)
        try:
            maximum_interval = float(os.getenv(
                "TEST_MODE_DEPARTURE_INTERVAL_MAX_SECONDS", "95"))
        except (TypeError, ValueError):
            maximum_interval = 95.0
        if not math.isfinite(maximum_interval):
            maximum_interval = 95.0
        maximum_interval = max(minimum_interval, maximum_interval)
        self._test_departure_interval_range = (minimum_interval, maximum_interval)
        self._test_departure_next_interval = self._test_departure_rng.uniform(
            minimum_interval, maximum_interval)
        self.destination_airports = self._load_destination_airports()
        self.departure_waypoints = {}
        self.shared_arrival_waypoint_groups = self._shared_arrival_waypoint_groups()
        self.shared_arrival_waypoints = {
            next((str(item[1].get("name")).strip() for item in group
                  if isinstance(item[1].get("name"), str) and item[1].get("name").strip()),
                 f"{group[0][3][0]:.6f},{group[0][3][1]:.6f}"): sorted({item[0] for item in group}, key=str)
            for group in self.shared_arrival_waypoint_groups
        }

        holding_routes_path = Path(__file__).resolve().parents[2] / "holding_routes.json"
        try:
            with holding_routes_path.open("r", encoding="utf-8") as holding_routes_file:
                holding_routes_data = json.load(holding_routes_file)
            if isinstance(holding_routes_data, dict):
                holding_routes_data = holding_routes_data.get("holding_routes", [])
            self.holding_routes = (
                holding_routes_data
                if isinstance(holding_routes_data, list)
                else []
            )
        except (OSError, json.JSONDecodeError):
            self.holding_routes = []

        self.holding_manager = HoldingManager(self.holding_routes, self.graph)
        self.holding_manager.instruction_history = self.instructions
        # Entry reservations cover pending clearances and remain owned until
        # the aircraft passes its assigned entry fix. Clearance requests may
        # be evaluated by concurrent callers, so allocation and pruning share
        # this reentrant lock.
        self.approach_reservations = {}
        self.approach_reservation_status = {}
        self.ai_arrival_decisions_enabled = True
        self._approach_allocation_lock = RLock()
        self.ai_decision_log = []
        self.decision_audit_counts = {}
        self.departure_diagnostics = []
        self._last_separation_event_at = {}
        self._last_holding_release_diagnostic_at = {}

        for route in self.departure_routes.values():
            for waypoint in route["waypoints"]:
                self.departure_waypoints[waypoint["name"]] = waypoint
                self.graph.add_node(waypoint["name"], waypoint["latitude"], waypoint["longitude"])

        for route in self.arrival_routes.values():

            for waypoint in route["waypoints"]:

                self.graph.add_node(
                    waypoint["name"],
                    waypoint["latitude"],
                    waypoint["longitude"]
                )

        # MB398 is available only to routes that explicitly include it as a
        # compatible fallback; it is never inserted into a route by default.
        self.graph.add_node("MB398", 19.453401, 73.462572)
        fallback_waypoints_path = (
            Path(__file__).resolve().parents[2]
            / "data" / "navigation" / "VABB" / "waypoints.json"
        )
        try:
            with fallback_waypoints_path.open("r", encoding="utf-8") as file:
                fallback_waypoints = json.load(file).get("waypoints", [])
        except (OSError, json.JSONDecodeError, AttributeError):
            fallback_waypoints = []
        for waypoint in fallback_waypoints:
            if (isinstance(waypoint, dict)
                    and str(waypoint.get("name", "")).upper() in {"MB398", "OLGUS"}
                    and waypoint.get("lat") is not None and waypoint.get("lon") is not None):
                self.graph.add_node(
                    str(waypoint["name"]).upper(),
                    float(waypoint["lat"]), float(waypoint["lon"]),
                )

        # Keep source data available to the existing API. Only verified,
        # source-ordered geometry is added to the live navigation graph.
        self.mumbai_fir_airway_integration = self._integrate_mumbai_fir_airways()

        self.arrival = ArrivalManager(
            self.graph
        )

        self.arrival_ai = ArrivalAI(self.instructions, self.manager.all)

        self.guidance = GuidanceAI(
            self.graph,
            self.holding_manager,
            self.arrival_routes,
            self._can_release_holding,
            self._record_hold_release,
            self.arrival_profiles,
            self._record_guidance_event,
            self._can_approach_handoff,
            self._choose_holding_level,
            self._validate_arrival_fallback,
            self.arrival_ai.crossing_altitude,
        )

        self.approach_ai = ApproachAI(
            self.runway
        )
        self.holding_manager.route_continuation_validator = self._has_configured_holding_continuation

        self.landing_ai = LandingAI(
            self.runway,
            self.graph
        )
        self.landing_ai.runway_clearance_validator = self._arrival_physically_clear_of_runway

    def _arrival_physically_clear_of_runway(self, aircraft):
        """Keep arrival ownership until the aircraft reaches its assigned runway exit."""
        exit_name = getattr(aircraft, "assigned_runway_exit", None)
        if not exit_name:
            exit_name = self._select_tower_runway_exit(aircraft)
            if exit_name is None:
                return False
            aircraft.assigned_runway_exit = str(exit_name)
        if self.runway_manager.owner != aircraft.callsign:
            return False
        threshold = next((item for item in (self.tower_operational_graph or {}).get("nodes", [])
                          if item.get("id") == "RWY27_23FT"), None)
        if (threshold is None or self._distance_nm_between(
                {"lat": aircraft.lat, "lon": aircraft.lon},
                {"lat": threshold["lat"], "lon": threshold["lon"]}) > 0.2):
            return False
        aircraft.state = "RUNWAY_EXIT"
        return False

    def _tower_arrival_exit_route(self, exit_name):
        """Build threshold-to-exit waypoints only from verified Tower graph edges."""
        graph = self.tower_operational_graph or {}
        nodes = {str(item["id"]): item for item in graph.get("nodes", [])}
        edges = graph.get("edges", [])
        exit_edge = next((edge for edge in edges
                          if edge.get("id", "").startswith("RWY27_EXIT_TO_")
                          and str(edge.get("exit_source_node")) == str(exit_name)
                          and edge.get("enabled")), None)
        centerline = [str(item) for item in graph.get("runway_centerline", [])]
        if not exit_edge or not centerline or "RWY27_23FT" not in nodes:
            return []
        join = str(exit_edge.get("runway_join_node", ""))
        if join not in centerline:
            return []
        zero_index = centerline.index("0") if "0" in centerline else None
        join_index = centerline.index(join)
        if zero_index is None or join_index > zero_index:
            return []
        points = []
        connector = next((edge for edge in edges
                          if edge.get("id") == "RWY27_ARRIVAL_THRESHOLD_CONNECTOR"
                          and edge.get("enabled")), None)
        if not connector or len(connector.get("geometry", [])) < 2:
            return []
        points.extend(reversed(connector["geometry"]))
        runway_points = [[nodes[item]["lon"], nodes[item]["lat"]]
                         for item in reversed(centerline[join_index:zero_index + 1])]
        points.extend(runway_points[1:])
        branch = list(exit_edge.get("geometry", []))
        if len(branch) < 2:
            return []
        if points and self._distance_nm_between(
                {"lat": points[-1][1], "lon": points[-1][0]},
                {"lat": branch[0][1], "lon": branch[0][0]}) > 0.02:
            return []
        points.extend(branch[1:])
        return points

    def _finish_arrival_runway_vacate(self, aircraft):
        aircraft.runway_vacated = True
        aircraft.landing_complete = True
        aircraft.phase = "GROUND"
        aircraft.state = "TAXI"
        aircraft.approach_phase = "RUNWAY_EXIT"
        aircraft.assign_speed(0)
        if self.runway_manager.owner == aircraft.callsign:
            self.runway_manager.release(aircraft.callsign, self.runway.ident)
        self._store_landed_arrival(aircraft)
        self.manager.remove(aircraft)
        print(f"ARRIVAL RUNWAY VACATED: {aircraft.callsign}; aircraft removed at assigned exit")

    def _advance_arrival_runway_vacate(self, aircraft, dt):
        """Move an arrival along its verified runway/exit polyline and remove it at exit."""
        route = getattr(aircraft, "tower_arrival_exit_route", None)
        if not route:
            threshold = next((item for item in (self.tower_operational_graph or {}).get("nodes", [])
                              if item.get("id") == "RWY27_23FT"), None)
            if threshold is None:
                return False
            target = (threshold["lon"], threshold["lat"])
            if self._distance_nm_between({"lat": aircraft.lat, "lon": aircraft.lon},
                                         {"lat": target[1], "lon": target[0]}) > 0.015:
                self._move_aircraft_toward(aircraft, target, dt)
                return True
            aircraft.lat, aircraft.lon = target[1], target[0]
            aircraft.tower_arrival_at_threshold = True
            aircraft.state = "RUNWAY_EXIT"
            exit_name = getattr(aircraft, "assigned_runway_exit", None)
            if not exit_name:
                exit_name = self._select_tower_runway_exit(aircraft)
                if exit_name is None:
                    aircraft.assign_speed(0)
                    return True
                aircraft.assigned_runway_exit = str(exit_name)
            route = self._tower_arrival_exit_route(exit_name)
            if not route:
                aircraft.assign_speed(0)
                return True
            aircraft.tower_arrival_exit_route = route
            aircraft.tower_arrival_exit_index = 1
        if not route:
            return False
        taxi_node = getattr(aircraft, "arrival_exit_taxi_node", None)
        if taxi_node is not None:
            self._advance_arrival_exit_taxi(aircraft, dt)
            return True
        points = {str(item["id"]): item for item in
                  (self.tower_operational_graph or {}).get("nodes", [])}
        runway_start = points.get("0")
        index = max(0, int(getattr(aircraft, "tower_arrival_exit_index", 0)))
        while index < len(route):
            target = route[index]
            distance = self._distance_nm_between(
                {"lat": aircraft.lat, "lon": aircraft.lon},
                {"lat": target[1], "lon": target[0]})
            if distance <= 0.015:
                aircraft.lat, aircraft.lon = float(target[1]), float(target[0])
                aircraft._tower_position_integrated = True
                if (runway_start and self._distance_nm_between(
                        {"lat": aircraft.lat, "lon": aircraft.lon},
                        {"lat": runway_start["lat"], "lon": runway_start["lon"]}) <= 0.001
                        and self.runway_manager.owner == aircraft.callsign):
                    self.runway_manager.mark_arrival_occupied(aircraft.callsign)
                index += 1
                aircraft.tower_arrival_exit_index = index
                continue
            self._move_aircraft_toward(aircraft, target, dt)
            aircraft.tower_arrival_exit_index = index
            return True
        taxi_node = self.taxi_graph.nodes.get(int(getattr(aircraft, "assigned_runway_exit", -1)))
        if taxi_node is None:
            self._finish_arrival_runway_vacate(aircraft)
            return True
        aircraft.arrival_exit_taxi_node = taxi_node.id
        from app.airport.routing.astar import AStar
        destinations = [node_id for node_id in self.taxi_graph.parking_positions.values()
                        if node_id in self.taxi_graph.nodes]
        destinations.extend(node_id for node_id in self.taxi_graph.gates.values()
                            if node_id in self.taxi_graph.nodes)
        taxi_route = min((AStar(self.taxi_graph).search(taxi_node.id, destination)
                          for destination in set(destinations)),
                         key=len, default=[])
        if len(taxi_route) < 2:
            self._finish_arrival_runway_vacate(aircraft)
            return True
        aircraft.arrival_exit_taxi_route = taxi_route
        aircraft.arrival_exit_taxi_index = 0
        aircraft.assigned_node = taxi_node.id
        aircraft.target_node = taxi_route[1]
        aircraft.state = "TAXI"
        aircraft.assign_speed(8)
        self._advance_arrival_exit_taxi(aircraft, dt)
        return True

    def _advance_arrival_exit_taxi(self, aircraft, dt):
        """Continue over the airport graph one taxi node at a time after exit."""
        route = list(getattr(aircraft, "arrival_exit_taxi_route", []) or [])
        index = int(getattr(aircraft, "arrival_exit_taxi_index", 0))
        if not route or index >= len(route) - 1:
            self._finish_arrival_runway_vacate(aircraft)
            return
        node_id = route[index + 1]
        node = self.taxi_graph.nodes.get(node_id) if self.taxi_graph else None
        if node is None:
            self._finish_arrival_runway_vacate(aircraft)
            return
        position = {"lat": aircraft.lat, "lon": aircraft.lon}
        if self._distance_nm_between(position, {"lat": node.latitude,
                                                "lon": node.longitude}) <= 0.015:
            aircraft.lat, aircraft.lon = node.latitude, node.longitude
            aircraft._tower_position_integrated = True
            index += 1
            aircraft.arrival_exit_taxi_index = index
            if index >= len(route) - 1:
                self._finish_arrival_runway_vacate(aircraft)
                return
            next_id = route[index + 1]
            aircraft.arrival_exit_taxi_node = next_id
            aircraft.assigned_node = node_id
            aircraft.target_node = next_id
            node = self.taxi_graph.nodes[next_id]
            aircraft.assign_heading(self.guidance.navigator.heading_to_node(
                aircraft, str(next_id)))
            aircraft.assign_speed(8)
        else:
            aircraft.target_node = node_id
            aircraft.assign_heading(self.guidance.navigator.heading_to_node(
                aircraft, str(node_id)))
            aircraft.assign_speed(8)

    def _move_aircraft_toward(self, aircraft, target, dt):
        distance = self._distance_nm_between(
            {"lat": aircraft.lat, "lon": aircraft.lon},
            {"lat": target[1], "lon": target[0]})
        if distance <= 0:
            return
        speed = max(15.0, float(getattr(aircraft, "speed_kts", 0) or 0))
        travel_nm = speed * max(0.0, float(dt)) / 3600.0
        fraction = min(1.0, travel_nm / distance)
        aircraft.lat += (float(target[1]) - aircraft.lat) * fraction
        aircraft.lon += (float(target[0]) - aircraft.lon) * fraction
        aircraft._tower_position_integrated = True
        dx = float(target[1]) - aircraft.lat
        dy = (float(target[0]) - aircraft.lon) * math.cos(math.radians(aircraft.lat))
        aircraft.assign_heading(math.degrees(math.atan2(dy, dx)) % 360)

    def _store_landed_arrival(self, aircraft):
        self.aircraft_db.upsert(callsign=aircraft.callsign,
                                aircraft_type=aircraft.aircraft_type,
                                runway_exit="27", taxiway="23ft")
        self.scheduler.aircraft_landed(aircraft.callsign)

    def _select_tower_runway_exit(self, aircraft):
        """Choose the configured RWY27 exit for this aircraft type."""
        graph = self.tower_operational_graph or {}
        nodes = {str(item.get("id")): item for item in graph.get("nodes", [])}
        edges = [item for item in graph.get("edges", [])
                 if item.get("enabled") and item.get("start") in nodes
                 and item.get("end") in nodes]
        centerline = [str(item) for item in graph.get("runway_centerline", [])]
        if not centerline or not edges or self.taxi_graph is None:
            return None
        config_path = Path(__file__).resolve().parents[2] / "data" / "semantics" / "vabb.exits.json"
        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        aircraft_type = str(getattr(aircraft, "aircraft_type", "")).upper()
        aircraft_type_aliases = {
            "A350-900": "A359", "A350-1000": "A359",
            "B787-8": "B788", "B787-9": "B789", "B787-10": "B78X",
            "B777-200": "B772", "B777-200LR": "B77L",
            "B777-300": "B773", "B777-300ER": "B77W", "B777F": "B77F",
            "B747-400": "B744", "B747-8": "B748", "B747-8F": "B748F",
            "A380": "A388",
        }
        aircraft_type_names = {aircraft_type,
                               next((name for name, alias in aircraft_type_aliases.items()
                                     if alias == aircraft_type), aircraft_type)}
        exit_by_name = {str(edge.get("exit_name", "")).upper(): edge for edge in edges
                        if edge.get("id", "").startswith("RWY27_EXIT_TO_")}
        for spec in config.get("exits", []):
            name = str(spec.get("taxiway", "")).upper()
            mapped_types = {str(value).upper() for value in spec.get("aircraft_types", [])}
            mapped_types.update(aircraft_type_aliases.get(value, value)
                                for value in tuple(mapped_types))
            if not aircraft_type_names.intersection(mapped_types):
                continue
            edge = exit_by_name.get(name)
            if not edge:
                continue
            target = str(edge.get("exit_source_node", ""))
            if target.isdigit() and int(target) in self.taxi_graph.nodes:
                return int(target)
        return None

    def _integrate_mumbai_fir_airways(self):
        """Add ordered Mumbai FIR airway geometry without selecting routes."""
        from math import isclose

        stats = {
            "waypoint_nodes_added": 0,
            "existing_nodes_reused": 0,
            "connections_created": 0,
            "duplicate_connections_handled": 0,
            "connections_skipped_coordinate_conflict": 0,
            "coordinate_conflicts": [],
            "unverified_airways_connections": 0,
            "unverified_airways_checked": 0,
        }
        self.navigable_airways = {}

        for airway in self.mumbai_fir_airways["airways"]:
            if (airway["waypoint_sequence_ordered"] is not True
                    or airway["sequence_status"] != "ordered_in_source"
                    or len(airway.get("waypoints", [])) < 2):
                stats["unverified_airways_checked"] += 1
                continue

            # Validate an entire airway before mutating the graph. A conflicting
            # fix makes that airway unavailable for navigation rather than
            # leaving a partial sequence that could strand an aircraft.
            usable_waypoints = set()
            conflict = False
            for waypoint in airway["waypoints"]:
                name = waypoint["name"]
                latitude, longitude = waypoint["lat"], waypoint["lon"]
                if name in self.graph.nodes:
                    node = self.graph.nodes[name]
                    if (isclose(node["lat"], latitude, rel_tol=0.0, abs_tol=0.002)
                            and isclose(node["lon"], longitude, rel_tol=0.0, abs_tol=0.002)):
                        stats["existing_nodes_reused"] += 1
                        usable_waypoints.add(name)
                    else:
                        conflict = True
                        stats["coordinate_conflicts"].append({
                            "airway": airway["airway"],
                            "waypoint": name,
                            "existing": {"lat": node["lat"], "lon": node["lon"]},
                            "incoming": {"lat": latitude, "lon": longitude},
                        })
                else:
                    usable_waypoints.add(name)
            if conflict:
                stats["connections_skipped_coordinate_conflict"] += len(airway["waypoints"]) - 1
                continue
            for waypoint in airway["waypoints"]:
                name = waypoint["name"]
                if name not in self.graph.nodes:
                    self.graph.add_node(name, waypoint["lat"], waypoint["lon"])
                    stats["waypoint_nodes_added"] += 1
            for first, second in zip(airway["waypoints"], airway["waypoints"][1:]):
                start, end = first["name"], second["name"]
                already_connected = end in self.graph.neighbors(start)
                metadata = {
                    "type": "mumbai_fir_airway",
                    "airway": airway["airway"],
                    "waypoint_sequence_ordered": True,
                    "sequence_status": airway["sequence_status"],
                    "source_note": airway["source_note"],
                    "from_waypoint": start,
                    "to_waypoint": end,
                    "from_sequence": first.get("sequence"),
                    "to_sequence": second.get("sequence"),
                }
                if already_connected:
                    stats["duplicate_connections_handled"] += 1
                else:
                    stats["connections_created"] += 1
                self.graph.connect(start, end, metadata=metadata)
            self.navigable_airways[airway["airway"]] = airway

        # Unverified records are intentionally never traversed for edges.
        return stats

    @staticmethod
    def _distance_nm_between(first, second):
        lat1, lon1 = math.radians(float(first["lat"])), math.radians(float(first["lon"]))
        lat2, lon2 = math.radians(float(second["lat"])), math.radians(float(second["lon"]))
        dlat, dlon = lat2 - lat1, lon2 - lon1
        value = (math.sin(dlat / 2) ** 2
                 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2)
        return 2 * 3440.065 * math.asin(math.sqrt(min(1.0, value)))

    def _cruise_route_for_airway(self, airway_id, direction=None, continue_connected=True,
                                 continuation_airways=None):
        """Build an endpoint-to-VABB route from verified airway sequences."""
        airway = self.navigable_airways.get(str(airway_id).upper())
        if airway is None:
            return None
        points = airway.get("waypoints", [])
        if len(points) < 2:
            return None
        runway_position = {"lat": self.runway.threshold_lat, "lon": self.runway.threshold_lon}
        endpoints = (points[0], points[-1])
        if direction is None:
            spawn_point = max(
                endpoints,
                key=lambda point: self._distance_nm_between(
                    runway_position, {"lat": point["lat"], "lon": point["lon"]}
                ),
            )
            reverse = spawn_point is points[-1]
        else:
            normalized_direction = str(direction).strip().lower()
            if normalized_direction not in {"forward", "reverse"}:
                raise ValueError("Airway direction must be 'forward' or 'reverse'")
            reverse = normalized_direction == "reverse"
        directed_points = list(reversed(points)) if reverse else list(points)
        spawn_point = directed_points[0]
        route = [point["name"] for point in directed_points]
        transitions = {}
        requested = tuple(str(item).upper() for item in continuation_airways or ())
        if len(set((str(airway_id).upper(), *requested))) != len(requested) + 1:
            return None

        # N571's verified sequence reaches SUGID before DOGET. Inbound traffic
        # enters from DOGET, turns at the shared SUGID fix, then follows V2's
        # verified source order toward BBB. V2 is a continuation, never a spawn.
        if (str(airway_id).upper() == "N571" and route[0] == "DOGET"
                and continue_connected and not requested):
            v2 = self.navigable_airways.get("V2")
            if v2 is None:
                return None
            shared = "SUGID"
            n571_index = next((index for index, name in enumerate(route)
                               if name.upper() == shared), None)
            v2_points = v2.get("waypoints", [])
            v2_index = next((index for index, point in enumerate(v2_points)
                             if point["name"].upper() == shared), None)
            if (n571_index is None or v2_index is None
                    or n571_index == 0 or v2_index + 1 >= len(v2_points)
                    or shared not in self.graph.neighbors(v2_points[v2_index + 1]["name"])):
                return None
            route = route[:n571_index + 1] + [point["name"] for point in v2_points[v2_index + 1:]]
            transitions[shared] = "V2"

        # Explicit direction requests follow ordered geometry and may continue
        # through a real shared terminal fix onto the compatible next airway.
        # Geometry and track select the continuation; no synthetic joins.
        elif continue_connected and (direction is not None or requested):
            def track(first, second):
                a, b = self.graph.get_node(first), self.graph.get_node(second)
                return heading_between(a["lat"], a["lon"], b["lat"], b["lon"])

            def join(path, start, remaining, used):
                for index in range(start, len(path)):
                    fix = path[index]
                    inbound = track(path[index - 1], fix)
                    def turn(next_fix):
                        return abs((track(fix, next_fix) - inbound + 180) % 360 - 180)
                    choices = []
                    candidates = remaining[:1] if remaining else self.navigable_airways
                    for ident in candidates:
                        if ident in used or ident not in self.navigable_airways:
                            continue
                        points = [point["name"] for point in self.navigable_airways[ident]["waypoints"]]
                        for ordered in (points, points[::-1]):
                            if fix not in ordered:
                                continue
                            suffix = ordered[ordered.index(fix) + 1:]
                            if (not suffix or len(set(suffix)) != len(suffix)
                                    or set(suffix).intersection(path[:index + 1])):
                                continue
                            angle = turn(suffix[0])
                            if angle > self.MAX_DEPARTURE_AIRWAY_TURN_DEG:
                                continue
                            if not remaining and index + 1 < len(path) and angle + 15 >= turn(path[index + 1]):
                                continue
                            choices.append((angle, ident, suffix))
                    for _, ident, suffix in sorted(choices):
                        extended = path[:index + 1] + suffix
                        if len(remaining) <= 1:
                            return extended, {fix: ident}
                        onward = join(extended, index + 1, remaining[1:], used | {ident})
                        if onward:
                            return onward[0], {fix: ident, **onward[1]}
                return None

            if requested or continuation_airways is None:
                result = join(route, 1, requested, {str(airway_id).upper()})
                if result:
                    route, transitions = result
                elif requested:
                    return None

        # A verified shared MELAX fix connects L505 to Q29. Honor that
        # published continuation for the route selection without adding a
        # synthetic graph join.
        if (str(airway_id).upper() == "L505" and continue_connected
                and not requested and "MELAX" in [name.upper() for name in route]):
            q29 = self.navigable_airways.get("Q29", {})
            q29_points = q29.get("waypoints", [])
            melax_index = next((index for index, point in enumerate(q29_points)
                                if point["name"].upper() == "MELAX"), None)
            shared_index = next((index for index, name in enumerate(route)
                                 if name.upper() == "MELAX"), None)
            if (melax_index is not None and shared_index is not None
                    and melax_index + 1 < len(q29_points)):
                suffix = [point["name"] for point in q29_points[melax_index + 1:]]
                if all(second in self.graph.neighbors(first)
                       for first, second in zip(route[:shared_index + 1] + suffix,
                                                (route[:shared_index + 1] + suffix)[1:])):
                    route = route[:shared_index + 1] + suffix
                    transitions["MELAX"] = "Q29"

        if len(route) < 2 or any(
            point not in self.graph.nodes for point in route
        ):
            return None
        if any(second not in self.graph.neighbors(first)
               for first, second in zip(route, route[1:])):
            return None
        airway_ids = [str(airway_id).upper(), *transitions.values()]
        return {"route": route, "spawn_point": directed_points[0],
                "airway_ids": airway_ids,
                "transitions": transitions}

    @staticmethod
    def _cruise_flight_level(performance, heading_deg):
        """Choose the nearest modeled cruise level that fits type and direction."""
        nominal = float(performance["cruise_altitude_ft"])
        ceiling = min(39000.0, float(performance["max_cruise_altitude_ft"]))
        odd_levels = (31000, 33000, 35000, 37000, 39000)
        even_levels = (32000, 34000, 36000, 38000)
        eligible = odd_levels if float(heading_deg) <= 180.0 else even_levels
        eligible = [level for level in eligible if 30000 <= level <= ceiling]
        if not eligible:
            raise ValueError("Aircraft has no supported cruise flight level")
        return min(eligible, key=lambda level: (abs(level - nominal), level))

    def spawn_cruising_aircraft(self, airway_id, aircraft_type="A320", direction=None,
                                continue_connected=True, continuation_airways=None):
        """Spawn on either ordered airway end; explicit direction follows joins."""
        airway_id = str(airway_id or "").strip().upper()
        if airway_id not in self._eligible_cruise_spawn_airways():
            raise ValueError(f"Airway {airway_id!r} is not configured as a cruise spawn airway")
        plan = self._cruise_route_for_airway(airway_id, direction, continue_connected,
                                             continuation_airways)
        if plan is None:
            raise ValueError(f"Verified cruise route is unavailable for airway {airway_id}")
        performance = get_aircraft_performance(aircraft_type)
        if not all(key in performance for key in (
            "cruise_altitude_ft", "max_cruise_altitude_ft", "cruise_mach"
        )):
            raise ValueError(f"Cruise performance is unavailable for aircraft {aircraft_type}")
        first_fix = self.graph.get_node(plan["route"][0])
        next_fix = self.graph.get_node(plan["route"][1])
        heading = heading_between(
            first_fix["lat"], first_fix["lon"], next_fix["lat"], next_fix["lon"]
        )
        cruise_altitude = self._cruise_flight_level(performance, heading)
        cruise_mach = float(performance["cruise_mach"])
        cruise_tas = mach_to_true_airspeed(cruise_mach, cruise_altitude)
        self._cruise_spawn_sequence += 1
        callsign = f"CRZ{self._cruise_spawn_sequence:04d}"
        start = plan["spawn_point"]
        aircraft = spawn_aircraft(callsign, aircraft_type, start["lat"], start["lon"])
        # The movement model uses speed_kts as still-air groundspeed. With no
        # wind model, this equals TAS; preserve IAS/TAS/Mach separately for clarity.
        aircraft.altitude_ft = cruise_altitude
        aircraft.target_altitude_ft = cruise_altitude
        aircraft.speed_kts = cruise_tas
        aircraft.target_speed_kts = cruise_tas
        aircraft.cruise_altitude_ft = cruise_altitude
        aircraft.cruise_mach = cruise_mach
        aircraft.cruise_tas_kts = cruise_tas
        aircraft.cruise_ias_kts = true_to_indicated_airspeed(cruise_tas, cruise_altitude)
        aircraft.phase = "CRUISE"
        aircraft.approach_phase = "CRUISE"
        aircraft.state = "ENROUTE"
        aircraft.on_ground = False
        aircraft.origin = "FIR"
        aircraft.destination = "VABB"
        aircraft.assign_route(plan["route"])
        aircraft.route_index = 0
        aircraft.assigned_node = plan["route"][0]
        aircraft.target_node = plan["route"][1]
        aircraft.cruise_route_airways = plan["airway_ids"]
        aircraft.active_airway_id = plan["airway_ids"][0]
        aircraft.airway_transitions = plan["transitions"]
        aircraft.assigned_route_endpoint = plan["route"][-1]
        aircraft.assign_heading(self.guidance.navigator.heading_to_node(
            aircraft, aircraft.target_node
        ))
        self.manager.add(aircraft)
        logging.getLogger(__name__).info(
            "Cruise aircraft %s (%s) spawned on %s at terminal %s FL%d M%.3f TAS %.1f kt",
            callsign, aircraft_type, airway_id, plan["route"][0],
            int(cruise_altitude / 100), cruise_mach, cruise_tas,
        )
        return aircraft

    def _eligible_cruise_spawn_airways(self):
        """Return configured or requested airways with usable ordered geometry."""
        available = getattr(self, "navigable_airways", {})
        requested = getattr(getattr(self, "mumbai_fir_airways", {}),
                            "get", lambda *_: [])("requested_airways", [])
        ordered = tuple(dict.fromkeys(
            airway.upper() for airway in (*self.CRUISE_SPAWN_AIRWAYS, *requested)
            if airway.upper() in available
            and available[airway.upper()].get("waypoint_sequence_ordered") is True
            and available[airway.upper()].get("sequence_status") == "ordered_in_source"
            and len(available[airway.upper()].get("waypoints", [])) >= 2
        ))
        return tuple(airway for airway in ordered
                     if any(self._cruise_route_for_airway(airway, direction) is not None
                            for direction in ("forward", "reverse")))

    def _cruise_airway_loads(self):
        """Count active aircraft against each airway in their assigned route."""
        loads = {airway: 0 for airway in self._eligible_cruise_spawn_airways()}
        for aircraft in self.manager.all():
            for airway in set(str(item).upper() for item in
                              getattr(aircraft, "cruise_route_airways", []) or []):
                if airway in loads:
                    loads[airway] += 1
        return loads

    def _process_cruise_spawns(self, dt):
        if (getattr(self, "session_mode", "NORMAL") == "TEST"
                or not getattr(self, "normal_generation_allowed", lambda: True)()):
            return
        self._cruise_spawn_elapsed = (
            getattr(self, "_cruise_spawn_elapsed", 0.0) + max(0.0, float(dt))
        )
        if self._cruise_spawn_elapsed < self.CRUISE_SPAWN_INTERVAL_SECONDS:
            return
        active_capacity = min(
            getattr(self.traffic_manager, "active_wave_capacity", 0),
            getattr(self.traffic_manager, "MAX_ACTIVE_AIRCRAFT", 13),
        )
        if len(self.manager.all()) >= active_capacity:
            self._cruise_spawn_elapsed = self.CRUISE_SPAWN_INTERVAL_SECONDS
            return
        candidates = []
        for airway_id in self._eligible_cruise_spawn_airways():
            for direction in ("forward", "reverse"):
                plan = self._cruise_route_for_airway(airway_id, direction)
                if plan is not None:
                    candidates.append((airway_id, direction, plan))
        if candidates:
            loads = self._cruise_airway_loads()
            least_load = min(loads.get(item[0], 0) for item in candidates)
            lighter = [item for item in candidates
                       if loads.get(item[0], 0) <= least_load + 1]
            # Weighted draw spreads traffic while favoring less-used airway
            # routes; each valid direction remains independently selectable.
            weights = [1.0 / (1.0 + loads.get(item[0], 0)) ** 2
                       for item in lighter]
            airway_id, direction, _ = random.choices(lighter, weights=weights, k=1)[0]
            try:
                aircraft_type = self.CRUISE_AIRCRAFT_TYPES[
                    self._cruise_spawn_sequence % len(self.CRUISE_AIRCRAFT_TYPES)
                ]
                self.spawn_cruising_aircraft(airway_id, aircraft_type, direction)
            except ValueError as error:
                logging.getLogger(__name__).warning("Cruise aircraft spawn skipped: %s", error)
            else:
                self._cruise_spawn_airway_cursor = (
                    self._cruise_spawn_airway_cursor + 1
                ) % max(1, len(candidates))
                self._cruise_spawn_elapsed = 0.0
                return
        self._cruise_spawn_elapsed = self.CRUISE_SPAWN_INTERVAL_SECONDS

    def _finish_cruise_route(self, aircraft):
        endpoint = getattr(aircraft, "assigned_route_endpoint", None)
        if (not endpoint or str(aircraft.assigned_node).upper() != str(endpoint).upper()
                or getattr(aircraft, "target_node", None) is not None):
            if not getattr(aircraft, "_cruise_route_end_invalid_logged", False):
                logging.getLogger(__name__).error(
                    "Cruise aircraft %s reached an invalid route end fix=%s expected=%s",
                    aircraft.callsign, aircraft.assigned_node, endpoint,
                )
                aircraft._cruise_route_end_invalid_logged = True
            return False
        if getattr(aircraft, "cruise_route_complete", False):
            return True
        aircraft.cruise_route_complete = True
        self.manager.remove(aircraft)
        logging.getLogger(__name__).info(
            "Cruise aircraft %s completed route %s at %s",
            aircraft.callsign, getattr(aircraft, "cruise_route_airways", []), endpoint,
        )
        return True

    def _advance_cruise_aircraft(self, aircraft, dt=1.0):
        self.guidance.update(aircraft, dt)
        transition_airway = getattr(aircraft, "airway_transitions", {}).get(
            str(getattr(aircraft, "assigned_node", "")).upper()
        )
        if transition_airway:
            aircraft.active_airway_id = transition_airway
        if aircraft.target_node is None:
            return self._finish_cruise_route(aircraft)
        return True

    def _decision_session_scope(self):
        """Unique simulation scope for decisions stored by the shared controller."""
        return (str(getattr(self, "session_mode", "NORMAL")),
                str(getattr(self, "_decision_scope_id", None) or getattr(self, "session_id", None) or "default"))

    def _validate_arrival_fallback(self, aircraft, fallback_name):
        """Validate a global delay-fix transition before it is spliced into a route."""
        fallback_name = str(fallback_name).strip().upper()
        if fallback_name not in {"MB398", "OLGUS"}:
            return {"safe": False, "reason": "Fallback is not in the configured global candidate set"}
        route_definition = self.arrival_routes.get(getattr(aircraft, "arrival_route_id", None))
        if not isinstance(route_definition, dict):
            return {"safe": False, "reason": "Arrival route is unavailable"}
        trigger = str(route_definition.get("approach_trigger", "")).upper()
        trigger_point = self.graph.get_node(trigger) if trigger else None
        fallback_point = self.graph.get_node(fallback_name)
        if trigger_point is None or fallback_point is None:
            return {"safe": False, "reason": "Fallback or route trigger is missing from navigation data"}
        try:
            own_lat, own_lon = float(aircraft.lat), float(aircraft.lon)
            speed = float(getattr(aircraft, "target_speed_kts", None)
                          or getattr(aircraft, "speed_kts", 0))
            heading = float(getattr(aircraft, "heading_deg", 0)) % 360.0
            own_altitude = float(getattr(aircraft, "altitude_ft", 0))
            own_vertical_speed = float(getattr(aircraft, "vertical_speed_fpm", 0) or 0)
            fallback_lat, fallback_lon = float(fallback_point["lat"]), float(fallback_point["lon"])
            trigger_lat, trigger_lon = float(trigger_point["lat"]), float(trigger_point["lon"])
        except (TypeError, ValueError, KeyError, AttributeError):
            return {"safe": False, "reason": "Fallback transition geometry is incomplete"}
        if speed <= 0:
            return {"safe": False, "reason": "Aircraft speed is unavailable for fallback reachability"}

        def local_xy(latitude, longitude):
            mean_latitude = math.radians((own_lat + latitude) / 2.0)
            return ((longitude - own_lon) * 60.0 * math.cos(mean_latitude),
                    (latitude - own_latitude) * 60.0)

        own_latitude = own_lat
        fallback_xy = local_xy(fallback_lat, fallback_lon)
        trigger_xy = local_xy(trigger_lat, trigger_lon)
        legs = [(0.0, 0.0, *fallback_xy), (*fallback_xy, *trigger_xy)]
        leg_lengths = [math.hypot(leg[2] - leg[0], leg[3] - leg[1]) for leg in legs]
        if not leg_lengths or any(length < 0.05 or length > 35.0 for length in leg_lengths):
            return {"safe": False, "reason": "Fallback route legs are not within reachable geometry"}
        total_distance = sum(leg_lengths)
        turn_rate = math.radians(TURN_RATE_DEG_PER_SEC)
        turn_radius_nm = speed / 3600.0 / max(turn_rate, 1e-6)
        bearings = [math.degrees(math.atan2(leg[2] - leg[0], leg[3] - leg[1])) % 360.0
                    for leg in legs]
        turns = [abs((bearings[0] - heading + 180.0) % 360.0 - 180.0),
                 abs((bearings[1] - bearings[0] + 180.0) % 360.0 - 180.0)]
        if any(turn_radius_nm * math.radians(turn) > leg_lengths[index] + 1e-6
               for index, turn in enumerate(turns)):
            return {"safe": False, "reason": "Aircraft cannot make the fallback turn within the available leg"}

        duration = total_distance * 3600.0 / speed
        for other in self.manager.all():
            if (other is aircraft or getattr(other, "phase", "")
                    not in {"ARRIVAL", "FINAL", "DEPARTURE"}):
                continue
            try:
                other_speed = max(0.0, float(getattr(other, "speed_kts", 0) or 0))
                other_heading = math.radians(float(getattr(other, "heading_deg", 0) or 0))
                other_lat, other_lon = float(other.lat), float(other.lon)
                other_altitude = float(getattr(other, "altitude_ft", 0))
                other_vs = float(getattr(other, "vertical_speed_fpm", 0) or 0)
            except (TypeError, ValueError, AttributeError):
                return {"safe": False, "reason": "Nearby traffic state is incomplete"}
            other_x, other_y = local_xy(other_lat, other_lon)
            other_vx = other_speed / 3600.0 * math.sin(other_heading)
            other_vy = other_speed / 3600.0 * math.cos(other_heading)
            steps = min(120, max(1, int(math.ceil((duration + 60.0) / 15.0))) )
            for step in range(steps + 1):
                seconds = min(duration + 60.0, step * 15.0)
                travel_nm = min(total_distance, speed * seconds / 3600.0)
                if travel_nm <= leg_lengths[0]:
                    fraction = travel_nm / leg_lengths[0]
                    own_x, own_y = fallback_xy[0] * fraction, fallback_xy[1] * fraction
                else:
                    fraction = min(1.0, (travel_nm - leg_lengths[0]) / leg_lengths[1])
                    own_x = fallback_xy[0] + (trigger_xy[0] - fallback_xy[0]) * fraction
                    own_y = fallback_xy[1] + (trigger_xy[1] - fallback_xy[1]) * fraction
                other_dx = other_vx * seconds
                other_dy = other_vy * seconds
                other_x_t = other_x + other_dx
                other_y_t = other_y + other_dy
                separation_nm = math.hypot(
                    own_x - other_x_t, own_y - other_y_t,
                )
                vertical_separation = abs(
                    own_altitude + own_vertical_speed * seconds / 60.0
                    - other_altitude - other_vs * seconds / 60.0
                )
                if (separation_nm < self.MIN_MERGE_SEPARATION_NM
                        and vertical_separation < self.MIN_VERTICAL_SEPARATION_FT):
                    return {"safe": False, "reason": (
                        f"Fallback path predicts {separation_nm:.2f} NM / "
                        f"{vertical_separation:.0f} ft separation from {other.callsign}"
                    ), "other_aircraft": other.callsign,
                        "predicted_separation_nm": round(separation_nm, 2)}
        return {"safe": True, "distance_nm": round(total_distance, 2),
                "reason": "Fallback geometry and predicted traffic separation validated"}

    def spawn(
        self,
        aircraft_type,
        callsign,
        route_id,
        flight_number=None,
        airline=None,
    ):

        if getattr(self, "session_mode", "NORMAL") == "TEST":
            raise RuntimeError("Scheduled aircraft spawning is disabled in TEST sessions")
        if not getattr(self, "normal_generation_allowed", lambda: True)():
            raise RuntimeError("Normal traffic generation is suspended")

        if route_id not in self.arrival_routes:

            raise ValueError(
                f"No arrival route found for {route_id}"
            )

        route_definition = self.arrival_routes[
            route_id
        ]

        waypoints = route_definition[
            "waypoints"
        ]

        first_waypoint = waypoints[0]

        aircraft = spawn_aircraft(
            callsign,
            aircraft_type,
            first_waypoint["latitude"],
            first_waypoint["longitude"],
            flight_number=flight_number,
            airline=airline,
        )

        route_nodes = [waypoint["name"] for waypoint in waypoints]
        aircraft.assign_route(route_nodes)
        aircraft.arrival_route_id = route_id
        self._initialize_arrival_route(aircraft, route_definition)

        self.manager.add(
            aircraft
        )

        return aircraft

    def test_spawn_nodes(self):
        """Return route-node starts whose route/profile continuation is unique."""
        candidates = {}
        for route_id, route in self.arrival_routes.items():
            points = route.get("waypoints", [])
            profiles = self.arrival_profiles.get(str(route_id), {})
            if not points or any(
                not isinstance(profiles.get(str(item.get("name", "")).upper()), dict)
                or not isinstance(profiles[str(item.get("name", "")).upper()].get("cum_nm"), (int, float))
                or not isinstance(profiles[str(item.get("name", "")).upper()].get("profile_altitude_ft"), (int, float))
                for item in points
            ):
                continue
            for index, point in enumerate(points[:-1]):
                name = str(point.get("name", "")).strip().upper()
                profile = profiles.get(name)
                if (not name or not isinstance(profile, dict)
                        or not isinstance(profile.get("profile_altitude_ft"), (int, float))):
                    continue
                if not isinstance(profile.get("cum_nm"), (int, float)):
                    continue
                constraint = profile.get("altitude")
                profiled_altitude = float(profile["profile_altitude_ft"])
                if isinstance(constraint, dict):
                    limit = float(constraint.get("feet", profiled_altitude))
                    if ((constraint.get("type") == "AT" and profiled_altitude != limit)
                            or (constraint.get("type") == "AT_OR_ABOVE" and profiled_altitude < limit)
                            or (constraint.get("type") == "AT_OR_BELOW" and profiled_altitude > limit)):
                        continue
                speed = resolve_spawn_speed(points, self.arrival_profiles, str(route_id),
                                            float(profile["cum_nm"]), 250.0)
                if (not speed.get("resolved") or not any(
                    speed["speed_kts"] >= get_aircraft_performance(kind)["minimum_arrival_speed_kts"]
                    for kind in AIRCRAFT_PERFORMANCE
                )):
                    continue
                continuation = tuple(str(item.get("name", "")).upper()
                                     for item in points[index:])
                candidates.setdefault(name, []).append((route_id, index, continuation))
        eligible = []
        for name, options in candidates.items():
            continuations = {item[2] for item in options}
            if len(continuations) != 1:
                continue
            route_id, index, _ = options[0]
            route = self.arrival_routes[route_id]
            point = route["waypoints"][index]
            profile = self.arrival_profiles[str(route_id)][name]
            eligible.append({"node": name, "route_id": str(route_id),
                             "latitude": point["latitude"], "longitude": point["longitude"],
                             "altitude_ft": profile["profile_altitude_ft"],
                             "speed_kts": profile.get("speed", {}).get("knots"),
                             "route_index": index})
        return sorted(eligible, key=lambda item: (item["node"], item["route_id"]))

    def spawn_test_aircraft(self, callsign, aircraft_type, node, route_id):
        if getattr(self, "session_mode", "NORMAL") != "TEST" or not getattr(self, "session_id", None):
            raise RuntimeError("Test spawning is not enabled")
        entry = next((item for item in self.test_spawn_nodes()
                      if item["node"] == str(node).upper()
                      and item["route_id"] == str(route_id)), None)
        if entry is None:
            raise ValueError("Node is not an eligible test spawn point")
        if any(ac.callsign == callsign for ac in self.manager.all()):
            raise ValueError("Callsign is already active in this test session")
        points = self.arrival_routes[entry["route_id"]]["waypoints"]
        profile = self.arrival_profiles[entry["route_id"]][entry["node"]]
        performance = get_aircraft_performance(aircraft_type)
        altitude = float(profile.get("profile_altitude_ft"))
        constraint = profile.get("altitude")
        if isinstance(constraint, dict):
            limit = float(constraint.get("feet", altitude))
            if constraint.get("type") == "AT":
                altitude = limit
            if ((constraint.get("type") == "AT_OR_ABOVE" and altitude < limit)
                    or (constraint.get("type") == "AT_OR_BELOW" and altitude > limit)):
                raise ValueError("Node profile conflicts with its published altitude constraint")
        speed_result = resolve_spawn_speed(
            points, self.arrival_profiles, entry["route_id"],
            float(profile["cum_nm"]), performance["spawn_speed_kts"]
        )
        if not speed_result.get("resolved"):
            raise ValueError("Node speed profile cannot be resolved safely")
        speed = speed_result["speed_kts"]
        speed = float(speed)
        if not math.isfinite(altitude) or altitude <= 0 or not math.isfinite(speed):
            raise ValueError("Node has invalid profile data")
        if speed < performance["minimum_arrival_speed_kts"]:
            raise ValueError("Aircraft type is incompatible with the node speed restriction")
        index = entry["route_index"]
        aircraft = spawn_aircraft(callsign, aircraft_type, entry["latitude"], entry["longitude"])
        aircraft.altitude_ft = round(altitude)
        aircraft.target_altitude_ft = round(altitude)
        aircraft.speed_kts = round(speed)
        aircraft.target_speed_kts = round(speed)
        aircraft.assign_route([item["name"] for item in points])
        aircraft.arrival_route_id = entry["route_id"]
        aircraft.test_session_id = self.session_id
        aircraft.test_spawned = True
        aircraft.phase = "ARRIVAL"
        aircraft.approach_phase = "ARRIVAL"
        aircraft.assigned_node = points[index]["name"]
        aircraft.route_index = index + 1
        aircraft.target_node = points[index + 1]["name"]
        next_point = points[index + 1]
        aircraft.heading_deg = heading_between(aircraft.lat, aircraft.lon,
                                                next_point["latitude"], next_point["longitude"])
        aircraft.target_heading_deg = aircraft.heading_deg
        aircraft.current_distance = 0.0
        self.manager.add(aircraft)
        return aircraft

    def spawn_random_test_aircraft(self, node, route_id):
        entry = next((item for item in self.test_spawn_nodes()
                      if item["node"] == str(node).upper()
                      and item["route_id"] == str(route_id)), None)
        if entry is None:
            raise ValueError("Node is not an eligible test spawn point")
        profile = self.arrival_profiles[entry["route_id"]][entry["node"]]
        speed = resolve_spawn_speed(
            self.arrival_routes[entry["route_id"]]["waypoints"], self.arrival_profiles,
            entry["route_id"], float(profile["cum_nm"]), 250.0
        )
        compatible = [kind for kind in AIRCRAFT_PERFORMANCE
                      if speed.get("resolved") and speed["speed_kts"] >=
                      get_aircraft_performance(kind)["minimum_arrival_speed_kts"]]
        if not compatible:
            raise ValueError("No aircraft type is compatible with this node profile")
        aircraft_type = random.choice(compatible)
        self._test_spawn_sequence += 1
        callsign = f"TST{self._test_spawn_sequence:04d}"
        return self.spawn_test_aircraft(callsign, aircraft_type, node, route_id)

    def remove_test_aircraft(self, callsign):
        if getattr(self, "session_mode", "NORMAL") != "TEST":
            raise ValueError("Test session is not active")
        aircraft = next((item for item in self.manager.all()
                         if item.callsign == callsign
                         and getattr(item, "test_session_id", None) == self.session_id), None)
        if aircraft is None:
            return False
        if getattr(aircraft, "departure_queue_entry_id", None):
            return self.remove_test_departure(callsign)
        self.holding_manager.cancel_holding_route(aircraft, "test aircraft removed")
        if getattr(aircraft, "_crossing_leg", None):
            self.arrival_ai.release_crossing(aircraft, holding=True)
        self._release_approach_reservation(aircraft)
        self.manager.remove(aircraft)
        self._cancel_tower_departure_handoff(aircraft)
        queued = self.departure_queue.remove(callsign)
        self.runway_manager.release(callsign, self.runway.ident)
        if queued is not None and queued is self.departure_queue.first():
            self._departure_stage_delay = 0.0
        self._last_separation_event_at.pop(callsign, None)
        self._last_holding_release_diagnostic_at.pop(callsign, None)
        atc_orchestrator.release(aircraft)
        return True

    def spawn_due_arrivals(self, dt=1.0):

        if (getattr(self, "session_mode", "NORMAL") == "TEST"
                or not getattr(self, "normal_generation_allowed", lambda: True)()):
            return []

        active_aircraft = self.manager.all()
        wave_active_count = sum(
            1 for aircraft in active_aircraft
            if not (
                getattr(aircraft, "arrival_route_id", None) is not None
                and getattr(aircraft, "phase", "") == "FINAL"
            )
        )
        arrivals = self.traffic_manager.update(
            dt,
            can_release_arrival=self._arrival_has_spacing,
            active_aircraft_count=len(active_aircraft),
            wave_active_aircraft_count=wave_active_count,
        )

        active_callsigns = {
            aircraft.callsign
            for aircraft in self.manager.all()
        }
        spawned_this_update = []

        if not self.arrival_routes:
            return

        for index, aircraft_data in enumerate(arrivals):

            callsign = aircraft_data["callsign"]

            if callsign in active_callsigns:
                continue

            route_id = self._arrival_route_for(
                callsign,
                additional_aircraft=spawned_this_update
            )

            if route_id is None:
                continue

            # The traffic manager releases the initial batch together and does
            # not consult its spacing callback for that batch. Recheck here so
            # an initial arrival cannot occupy an already-used route entry.
            if not self._arrival_has_spacing(
                aircraft_data,
                route_id=route_id,
                additional_aircraft=spawned_this_update
            ):
                self.traffic_manager.mark_arrival_available(callsign)
                continue

            try:

                aircraft = self.spawn(
                    aircraft_type=aircraft_data["aircraft_type"],
                    callsign=callsign,
                    route_id=route_id,
                    flight_number=aircraft_data.get("flight_number"),
                    airline=aircraft_data.get("airline"),
                )

                aircraft.arrival_route_id = route_id
                spawned_this_update.append(aircraft)

                print(
                    f"TRAFFIC SPAWNED: "
                    f"{callsign} | "
                    f"{aircraft_data['airline']} | "
                    f"{aircraft_data['origin']} -> "
                    f"{aircraft_data['destination']}"
                )

            except Exception as error:

                print(
                    f"ARRIVAL SPAWN ERROR "
                    f"{callsign}: {error}"
                )

    @staticmethod
    def _route_segment_length_nm(start, end):

        mean_lat = math.radians(
            (start["latitude"] + end["latitude"]) / 2
        )
        dx = (end["longitude"] - start["longitude"]) * 60.0 * math.cos(mean_lat)
        dy = (end["latitude"] - start["latitude"]) * 60.0
        return math.hypot(dx, dy)

    def _route_progress_nm(self, aircraft, route):

        if not isinstance(route, dict):
            return None

        points = route.get("waypoints", [])
        if len(points) < 2:
            return None

        progress = 0.0
        best_progress = None
        best_distance_sq = float("inf")
        lat = aircraft.lat
        lon = aircraft.lon

        for start, end in zip(points, points[1:]):
            mean_lat = math.radians(
                (start["latitude"] + end["latitude"]) / 2
            )
            lon_scale = 60.0 * math.cos(mean_lat)
            dx = (end["longitude"] - start["longitude"]) * lon_scale
            dy = (end["latitude"] - start["latitude"]) * 60.0
            px = (lon - start["longitude"]) * lon_scale
            py = (lat - start["latitude"]) * 60.0
            length_sq = dx * dx + dy * dy
            fraction = (
                0.0
                if length_sq == 0
                else max(0.0, min(1.0, (px * dx + py * dy) / length_sq))
            )
            distance_sq = (px - fraction * dx) ** 2 + (py - fraction * dy) ** 2
            segment_nm = math.sqrt(length_sq)

            if distance_sq < best_distance_sq:
                best_distance_sq = distance_sq
                best_progress = progress + fraction * segment_nm

            progress += segment_nm

        return best_progress

    def _route_distance_to_waypoint_nm(self, aircraft, route, waypoint_name, progress=None):
        points = route.get("waypoints", []) if isinstance(route, dict) else []
        if not points:
            return None
        if progress is None:
            progress = self._route_progress_nm(aircraft, route)
        if progress is None:
            return None
        travelled = 0.0
        for index, point in enumerate(points):
            if index:
                travelled += self._route_segment_length_nm(points[index - 1], point)
            if (str(point.get("name", "")).upper() == str(waypoint_name).upper()
                    and travelled >= progress - 0.1):
                return max(0.0, travelled - progress)
        return None

    def _active_route_distance_to_trigger_nm(self, aircraft, route, waypoint_name=None):
        """Measure from current position along its active route to a named fix."""
        active_route = getattr(aircraft, "route", None)
        route_points = route.get("waypoints", []) if isinstance(route, dict) else []
        trigger = str(waypoint_name or route.get("approach_trigger", "")).upper() if isinstance(route, dict) else ""
        if not isinstance(active_route, list) or not active_route or not route_points or not trigger:
            return None

        names = [str(name).upper() for name in active_route]
        target = str(getattr(aircraft, "target_node", "")).upper()
        route_index = getattr(aircraft, "route_index", 0)
        cursor = max(0, min(int(route_index or 0), len(names) - 1))
        target_indices = [index for index, name in enumerate(names) if name == target]
        active_target_index = next((index for index in target_indices if index >= cursor), None)
        if active_target_index is not None:
            start_index = active_target_index
        elif target_indices:
            start_index = target_indices[0]
        else:
            start_index = cursor
            if (getattr(self, "holding_manager", None) is not None
                    and self.holding_manager.has_active_holding_route(aircraft)):
                start_index = min(start_index + 1, len(names) - 1)
        end_index = next((index for index in range(start_index, len(names))
                          if names[index] == trigger), None)
        if end_index is None:
            return None

        coordinates = {
            str(point.get("name", "")).upper(): (point.get("latitude"), point.get("longitude"))
            for point in route_points if isinstance(point, dict)
        }
        graph = getattr(self, "graph", None)
        if graph is not None:
            for name, node in graph.nodes.items():
                coordinates[str(name).upper()] = (node.get("lat"), node.get("lon"))

        def point_for(name):
            point = coordinates.get(name)
            if point is None or point[0] is None or point[1] is None:
                return None
            return {"latitude": float(point[0]), "longitude": float(point[1])}

        target_point = point_for(names[start_index])
        if target_point is None:
            return None
        distance = self._route_segment_length_nm(
            {"latitude": float(aircraft.lat), "longitude": float(aircraft.lon)}, target_point
        )
        for index in range(start_index + 1, end_index + 1):
            previous, current = point_for(names[index - 1]), point_for(names[index])
            if previous is None or current is None:
                return None
            distance += self._route_segment_length_nm(previous, current)
        return distance

    def _approach_merge_eta_seconds(self, aircraft, route, progress, speed):
        points = route.get("waypoints", []) if isinstance(route, dict) else []
        approach_points = getattr(self.approach_ai, "approach_points", [])
        if len(points) < 2 or not approach_points or speed <= 0:
            return None

        if getattr(aircraft, "phase", "") == "FINAL":
            index = getattr(aircraft, "approach_index", None)
            if not isinstance(index, int) or index >= len(approach_points):
                return None
            current = {"latitude": aircraft.lat, "longitude": aircraft.lon}
            distance = self._route_segment_length_nm(current, approach_points[index])
            for previous, following in zip(approach_points[index:], approach_points[index + 1:]):
                distance += self._route_segment_length_nm(previous, following)
            return distance * 3600.0 / speed

        active_remaining = self._active_route_distance_to_trigger_nm(aircraft, route)
        if active_remaining is not None:
            remaining = active_remaining
            endpoint = next((point for point in points
                             if str(point.get("name", "")).upper()
                             == str(route.get("approach_trigger", "")).upper()), points[-1])
        else:
            total_route_distance = sum(
            self._route_segment_length_nm(first, second)
            for first, second in zip(points, points[1:])
            )
            remaining = max(0.0, total_route_distance - progress)
            endpoint = points[-1]
        intercept_index = min(
            range(len(approach_points)),
            key=lambda index: self._route_segment_length_nm(endpoint, approach_points[index]),
        )
        remaining += self._route_segment_length_nm(endpoint, approach_points[intercept_index])
        for index in range(intercept_index, len(approach_points) - 1):
            remaining += self._route_segment_length_nm(approach_points[index], approach_points[index + 1])
        return remaining * 3600.0 / speed

    def _approach_point_etas(self, aircraft, route, progress, speed):
        """Estimate arrival time at each downstream fix on the shared approach path."""
        route_points = route.get("waypoints", []) if isinstance(route, dict) else []
        approach_points = getattr(self.approach_ai, "approach_points", [])
        if not route_points or not approach_points or speed <= 0:
            return {}
        if getattr(aircraft, "phase", "") == "FINAL":
            start_index = getattr(aircraft, "approach_index", None)
            if not isinstance(start_index, int) or start_index >= len(approach_points):
                return {}
            start = {"latitude": aircraft.lat, "longitude": aircraft.lon}
            distance = self._route_segment_length_nm(start, approach_points[start_index])
            result = {}
            for index in range(start_index, len(approach_points)):
                if index > start_index:
                    distance += self._route_segment_length_nm(approach_points[index - 1], approach_points[index])
                result[index] = distance * 3600.0 / speed
            return result

        active_remaining = self._active_route_distance_to_trigger_nm(aircraft, route)
        if active_remaining is None:
            travelled_to_end = sum(self._route_segment_length_nm(a, b)
                                   for a, b in zip(route_points, route_points[1:]))
            endpoint = route_points[-1]
            remaining_distance = max(0.0, travelled_to_end - progress)
        else:
            remaining_distance = active_remaining
            endpoint = next((point for point in route_points
                             if str(point.get("name", "")).upper()
                             == str(route.get("approach_trigger", "")).upper()), route_points[-1])
        start_index = min(range(len(approach_points)),
                          key=lambda index: self._route_segment_length_nm(endpoint, approach_points[index]))
        distance = remaining_distance
        distance += self._route_segment_length_nm(endpoint, approach_points[start_index])
        result = {}
        for index in range(start_index, len(approach_points)):
            if index > start_index:
                distance += self._route_segment_length_nm(approach_points[index - 1], approach_points[index])
            result[index] = distance * 3600.0 / speed
        return result

    def _apply_merge_speed_delay(self, aircraft, distance_to_merge_nm, leader_eta_seconds, max_speed):
        target = getattr(aircraft, "target_speed_kts", None)
        minimum_speed = self._minimum_sequencing_speed(aircraft)
        if not isinstance(target, (int, float)) or target <= minimum_speed or distance_to_merge_nm <= 0:
            return False
        safe_gap_seconds = self.MIN_MERGE_SEPARATION_NM * 3600.0 / max_speed
        desired_eta = leader_eta_seconds + safe_gap_seconds
        if desired_eta <= 0:
            return False
        required_speed = distance_to_merge_nm * 3600.0 / desired_eta
        minimum_sequencing_target = max(
            minimum_speed, float(target) - self.MAX_SEQUENCING_SPEED_DELTA_KTS
        )
        if required_speed < minimum_sequencing_target or required_speed >= target - 1.0:
            return False
        if not hasattr(aircraft, "_engine_shared_waypoint_original_target_speed"):
            aircraft._engine_shared_waypoint_original_target_speed = target
        aircraft.assign_speed(required_speed)
        aircraft._sequence_speed_ceiling = required_speed
        aircraft._engine_shared_waypoint_applied_target_speed = required_speed
        return True

    def _minimum_sequencing_speed(self, aircraft):
        """Return a type- and phase-appropriate speed floor for sequencing."""
        performance = get_aircraft_performance(getattr(aircraft, "aircraft_type", ""))
        altitude = float(getattr(aircraft, "altitude_ft", 0) or 0)
        minimum = indicated_to_true_airspeed(
            float(performance.get("minimum_arrival_speed_kts", 170)), altitude
        )
        if getattr(aircraft, "phase", "") == "FINAL":
            index = getattr(aircraft, "approach_index", None)
            points = self.approach_ai.approach_points
            if isinstance(index, int) and 0 <= index < len(points):
                profile_speed = self.approach_ai._get_speed(aircraft, points[index].get("id"))
                if isinstance(profile_speed, (int, float)):
                    profile_speed = indicated_to_true_airspeed(
                        profile_speed, points[index].get("altitude_ft", altitude)
                    )
                    # Permit modest sequencing reduction while retaining a
                    # floor tied to this aircraft's configured approach speed.
                    minimum = max(135.0, min(minimum, float(profile_speed) - 10.0))
        return minimum

    @staticmethod
    def _relative_closure(first, second):
        """Horizontal range and positive closure rate, in NM and knots."""
        mean_latitude = math.radians((float(first.lat) + float(second.lat)) / 2.0)
        east = (float(second.lon) - float(first.lon)) * 60.0 * math.cos(mean_latitude)
        north = (float(second.lat) - float(first.lat)) * 60.0
        distance = math.hypot(east, north)
        if distance <= 1e-6:
            return distance, 0.0
        first_speed = float(getattr(first, "speed_kts", 0) or 0)
        second_speed = float(getattr(second, "speed_kts", 0) or 0)
        first_heading = math.radians(float(getattr(first, "heading_deg", 0) or 0))
        second_heading = math.radians(float(getattr(second, "heading_deg", 0) or 0))
        relative_east = second_speed * math.sin(second_heading) - first_speed * math.sin(first_heading)
        relative_north = second_speed * math.cos(second_heading) - first_speed * math.cos(first_heading)
        closure = -(east * relative_east + north * relative_north) / distance
        return distance, closure

    def _initialize_arrival_route(self, aircraft, route):
        """Initialize an arrival at route.waypoints[0], preserving route order."""
        waypoints = route.get("waypoints", [])
        if not waypoints:
            raise ValueError("Arrival route has no waypoints")

        first = waypoints[0]
        aircraft.lat = float(first["latitude"])
        aircraft.lon = float(first["longitude"])
        aircraft.route = [point["name"] for point in waypoints]
        aircraft.route_index = 0
        aircraft.assigned_node = aircraft.route[0]
        # The first waypoint is the initial target and is captured by normal
        # navigation on the first update before the aircraft heads to waypoint 1.
        aircraft.target_node = aircraft.route[0]
        aircraft._arrival_start_fix_pending = True

        route_profiles = self.arrival_profiles.get(str(aircraft.arrival_route_id), {})
        fallback = int(aircraft.altitude_ft)
        resolved = resolve_spawn_altitude(
            aircraft.arrival_route_id, waypoints, self.arrival_profiles,
            aircraft.lat, aircraft.lon, fallback,
        )
        if resolved["resolved"]:
            aircraft.altitude_ft = resolved["altitude_ft"]
            aircraft.target_altitude_ft = resolved["altitude_ft"]
        else:
            logging.getLogger(__name__).warning(
                "Arrival route profile unresolved route=%s waypoint=%s: %s; "
                "using documented aircraft performance spawn altitude %s ft",
                aircraft.arrival_route_id, resolved.get("waypoint"),
                resolved.get("reason"), fallback)

        scheduled_speed = arrival_schedule_groundspeed(
            getattr(aircraft, "aircraft_type", "A320"), aircraft.altitude_ft
        )
        first_fix_profile = route_profiles.get(str(first["name"]).upper(), {})
        first_fix_constraint = first_fix_profile.get("speed", {})
        if isinstance(first_fix_constraint, dict):
            first_fix_speed = first_fix_constraint.get("knots")
            if isinstance(first_fix_speed, (int, float)) and first_fix_speed > 0:
                speed_at_fix = indicated_to_true_airspeed(first_fix_speed, aircraft.altitude_ft)
                scheduled_speed = (min(scheduled_speed, speed_at_fix)
                                   if first_fix_constraint.get("type") == "MAX" else speed_at_fix)
        aircraft.target_speed_kts = scheduled_speed

        print(f"ARRIVAL SPAWN: {aircraft.callsign} route={aircraft.arrival_route_id} "
              f"spawn={first['name']} index=0 lat={aircraft.lat} lon={aircraft.lon} "
              f"alt={aircraft.altitude_ft} speed={aircraft.speed_kts} "
              f"profile_progress_nm={resolved.get('progress_nm')} "
              f"target_speed={aircraft.target_speed_kts}")

    def _arrival_route_for(self, callsign, additional_aircraft=()):

        route_ids = list(self.arrival_routes)
        if not route_ids:
            return None

        active_aircraft = list(self.manager.all())
        active_ids = {id(aircraft) for aircraft in active_aircraft}
        active_aircraft.extend(
            aircraft
            for aircraft in additional_aircraft
            if id(aircraft) not in active_ids
        )

        route_loads = {
            route_id: sum(
                1
                for aircraft in active_aircraft
                if getattr(aircraft, "arrival_route_id", None) == route_id
            )
            for route_id in route_ids
        }

        lowest_load = min(route_loads.values())
        least_loaded = [route_id for route_id, load in route_loads.items() if load == lowest_load]
        return random.choice(least_loaded)

    def _arrival_entry(self, route_id):

        route = self.arrival_routes.get(route_id)
        if not isinstance(route, dict):
            return None, None

        waypoints = route.get("waypoints", [])
        if not waypoints or not isinstance(waypoints[0], dict):
            return None, None

        first_waypoint = waypoints[0]
        name = first_waypoint.get("name")
        try:
            coordinates = (
                float(first_waypoint["latitude"]),
                float(first_waypoint["longitude"])
            )
        except (KeyError, TypeError, ValueError):
            coordinates = None

        if isinstance(name, str) and name.strip():
            return ("name", name.strip().upper()), coordinates
        if coordinates is None or not all(math.isfinite(value) for value in coordinates):
            return None, None
        return ("coordinates", round(coordinates[0], 6), round(coordinates[1], 6)), coordinates

    def _arrival_has_spacing(
        self,
        candidate,
        route_id=None,
        additional_aircraft=()
    ):

        if route_id is None:
            route_id = getattr(candidate, "arrival_route_id", None)
        if route_id is None:
            callsign = candidate.get("callsign") if isinstance(candidate, dict) else candidate
            route_id = self._arrival_route_for(callsign)
        if route_id is None:
            return True

        entry_key, entry_coordinates = self._arrival_entry(route_id)
        if entry_key is None or entry_coordinates is None:
            return True

        aircraft_on_route = list(self.manager.all())
        active_ids = {id(aircraft) for aircraft in aircraft_on_route}
        aircraft_on_route.extend(
            aircraft
            for aircraft in additional_aircraft
            if id(aircraft) not in active_ids
        )

        entry_point = {
            "latitude": entry_coordinates[0],
            "longitude": entry_coordinates[1]
        }
        for aircraft in aircraft_on_route:
            distance_nm = self._route_segment_length_nm(
                entry_point,
                {"latitude": aircraft.lat, "longitude": aircraft.lon}
            )
            if distance_nm + 1e-9 < self.MIN_MERGE_SEPARATION_NM:
                return False

        return True

    def _shared_arrival_waypoint_groups(self):

        occurrences = []
        for route_id, route in self.arrival_routes.items():
            if not isinstance(route, dict):
                continue

            points = route.get("waypoints", [])
            if not isinstance(points, list) or len(points) < 2:
                continue

            try:
                coordinates = [
                    (float(point["latitude"]), float(point["longitude"]))
                    for point in points
                ]
            except (KeyError, TypeError, ValueError):
                continue

            if not all(
                math.isfinite(value)
                for coordinate in coordinates
                for value in coordinate
            ):
                continue

            progress = 0.0
            for index, waypoint in enumerate(points):
                if index:
                    progress += self._route_segment_length_nm(
                        {
                            "latitude": coordinates[index - 1][0],
                            "longitude": coordinates[index - 1][1]
                        },
                        {
                            "latitude": coordinates[index][0],
                            "longitude": coordinates[index][1]
                        }
                    )
                occurrences.append((
                    route_id,
                    waypoint,
                    progress,
                    coordinates[index]
                ))

        parents = list(range(len(occurrences)))

        def find(index):
            while parents[index] != index:
                parents[index] = parents[parents[index]]
                index = parents[index]
            return index

        def union(first, second):
            first_root = find(first)
            second_root = find(second)
            if first_root != second_root:
                parents[second_root] = first_root

        for first in range(len(occurrences)):
            first_route, first_point, _, first_coordinates = occurrences[first]
            for second in range(first + 1, len(occurrences)):
                second_route, second_point, _, second_coordinates = occurrences[second]
                if first_route == second_route:
                    continue

                first_name = first_point.get("name")
                second_name = second_point.get("name")
                same_name = (
                    isinstance(first_name, str)
                    and isinstance(second_name, str)
                    and first_name.strip().upper() == second_name.strip().upper()
                )
                same_position = self._route_segment_length_nm(
                    {
                        "latitude": first_coordinates[0],
                        "longitude": first_coordinates[1]
                    },
                    {
                        "latitude": second_coordinates[0],
                        "longitude": second_coordinates[1]
                    }
                ) <= 0.05
                if same_name or same_position:
                    union(first, second)

        grouped = {}
        for index, occurrence in enumerate(occurrences):
            grouped.setdefault(find(index), []).append(occurrence)

        return [
            group
            for group in grouped.values()
            if len({occurrence[0] for occurrence in group}) > 1
        ]

    def _detect_approach_merge_conflicts(self, aircraft_list):
        arrivals = []
        for aircraft in aircraft_list:
            route_id = getattr(aircraft, "arrival_route_id", None)
            route = self.arrival_routes.get(route_id)
            if (not isinstance(route, dict)
                    or getattr(aircraft, "phase", "") not in ("ARRIVAL", "FINAL")
                    or self.holding_manager.has_active_holding_route(aircraft)
                    or getattr(aircraft, "separation_status", None) == "APPROACH DELAYED"
                    ):
                continue
            progress = self._route_progress_nm(aircraft, route)
            speed = getattr(aircraft, "target_speed_kts", None) or getattr(aircraft, "speed_kts", None)
            if progress is None or not isinstance(speed, (int, float)) or speed <= 0:
                continue
            point_etas = self._approach_point_etas(aircraft, route, progress, float(speed))
            if point_etas:
                arrivals.append((aircraft, route_id, route, progress, float(speed), point_etas))
        conflicts = []
        for first_index, first in enumerate(arrivals):
            for second in arrivals[first_index + 1:]:
                common_points = set(first[5]).intersection(second[5])
                candidates = []
                for point_index in common_points:
                    first_eta, second_eta = first[5][point_index], second[5][point_index]
                    if max(first_eta * first[4] / 3600.0,
                           second_eta * second[4] / 3600.0) > self.SEQUENCING_WINDOW_NM:
                        continue
                    first_altitude = (float(getattr(first[0], "altitude_ft", 0))
                                      + float(getattr(first[0], "vertical_speed_fpm", 0)) * first_eta / 60.0)
                    second_altitude = (float(getattr(second[0], "altitude_ft", 0))
                                       + float(getattr(second[0], "vertical_speed_fpm", 0)) * second_eta / 60.0)
                    gap_nm = abs(first_eta - second_eta) * max(first[4], second[4]) / 3600.0
                    if gap_nm < self.MIN_MERGE_SEPARATION_NM:
                        candidates.append((max(first_eta, second_eta), point_index,
                                           first_eta, second_eta, gap_nm))
                if not candidates:
                    continue
                _, approach_index, first_eta, second_eta, gap_nm = min(candidates)
                if max(first_eta, second_eta) > self.SEQUENCING_DECISION_HORIZON_SECONDS:
                    continue
                delayed = first if first_eta >= second_eta else second
                leader_eta = second_eta if delayed is first else first_eta
                delayed_eta = first_eta if delayed is first else second_eta
                leader = second if delayed is first else first
                current_separation, closure_rate = self._relative_closure(leader[0], delayed[0])
                horizons = (30, 60, 90, 120)
                projected_horizons = {
                    str(seconds): round(max(0.0, current_separation - closure_rate * seconds / 3600.0), 2)
                    for seconds in horizons
                }
                delayed_route = delayed[2]
                route_points = delayed_route.get("waypoints", [])
                endpoint_name = route_points[-1].get("name") if route_points else None
                distance_to_merge = delayed_eta * delayed[4] / 3600.0
                if (distance_to_merge > 0.1 and
                        self._apply_merge_speed_delay(delayed[0], distance_to_merge,
                                                      leader_eta, max(first[4], second[4]))):
                    self._record_separation_event(
                        delayed[0], leader[0], self.approach_ai.approach_points[approach_index].get("id"),
                        "SPEED REDUCTION",
                        f"ETA separation predicts {gap_nm:.2f} NM at downstream fix; "
                        f"current spacing {current_separation:.2f} NM, closure {closure_rate:.1f} kt",
                    )
                    continue
                if not endpoint_name:
                    continue
                timing = {
                    str(item[0].callsign): {
                        "route_id": item[1], "route_index": getattr(item[0], "route_index", None),
                        "current_waypoint": getattr(item[0], "target_node", None),
                        "distance_to_fix_nm": self._route_distance_to_waypoint_nm(
                            item[0], item[2], item[2].get("waypoints", [{}])[-1].get("name"), item[3]
                        ),
                        "eta_to_fix_seconds": first_eta if item is first else second_eta,
                        "altitude_ft": getattr(item[0], "altitude_ft", None),
                        "target_altitude_ft": getattr(item[0], "target_altitude_ft", None),
                        "speed_kts": getattr(item[0], "speed_kts", None),
                        "target_speed_kts": getattr(item[0], "target_speed_kts", None),
                        "heading_deg": getattr(item[0], "heading_deg", None),
                    } for item in (first, second)
                }
                conflicts.append({
                    "waypoint": endpoint_name,
                    "aircraft": (first[0], second[0]),
                    "routes": self.arrival_routes,
                    "holding_routes": self.holding_routes,
                    "holding_geometries": {
                        str(pattern.get("id")): self.holding_manager.racetrack_waypoints(pattern)
                        for pattern in self.holding_routes if isinstance(pattern, dict)
                    },
                    "active_runway": self.runway.ident,
                    "predicted_timing": {
                        "first_seconds_to_waypoint": round(first_eta, 1),
                        "second_seconds_to_waypoint": round(second_eta, 1),
                        "predicted_separation_nm": round(gap_nm, 2),
                        "merge_waypoint": self.approach_ai.approach_points[approach_index].get("id"),
                        "aircraft_ahead": str(leader[0].callsign),
                        "aircraft_behind": str(delayed[0].callsign),
                        "current_separation_nm": round(current_separation, 2),
                        "relative_closure_rate_kts": round(closure_rate, 1),
                        "time_to_required_separation_seconds": (
                            round(max(0.0, current_separation - self.MIN_MERGE_SEPARATION_NM)
                                  * 3600.0 / closure_rate, 1) if closure_rate > 0 else None
                        ),
                        "eta_ahead_at_merge_seconds": round(min(first_eta, second_eta), 1),
                        "eta_behind_at_merge_seconds": round(max(first_eta, second_eta), 1),
                        "projected_separation_nm_by_horizon": projected_horizons,
                        "prediction_horizon_seconds": max(horizons),
                    },
                    "required_separation_nm": self.MIN_MERGE_SEPARATION_NM,
                    "aircraft_timing": timing,
                    "traffic_context": [
                        {"callsign": other.callsign,
                         "position": {"latitude": other.lat, "longitude": other.lon},
                         "altitude": other.altitude_ft, "speed": other.speed_kts,
                         "heading": other.heading_deg, "route_id": getattr(other, "arrival_route_id", None),
                         "route": list(getattr(other, "route", [])),
                         "target_waypoint": getattr(other, "target_node", None)}
                        for other in aircraft_list
                        if other not in (first[0], second[0])
                        and getattr(other, "phase", "") in ("ARRIVAL", "FINAL")
                    ],
                })
        return conflicts

    def _detect_shared_waypoint_conflicts(self, aircraft_list):

        shared_waypoint_groups = self.shared_arrival_waypoint_groups
        detected_conflicts = []

        arrivals = []
        for aircraft in aircraft_list:
            route_id = getattr(aircraft, "arrival_route_id", None)
            if (
                getattr(aircraft, "phase", "") not in ("ARRIVAL", "FINAL")
                or route_id not in self.arrival_routes
                or self.holding_manager.has_active_holding_route(aircraft)
            ):
                continue

            route = self.arrival_routes[route_id]
            try:
                progress = self._route_progress_nm(aircraft, route)
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
            speed = getattr(aircraft, "speed_kts", None)
            target_speed = getattr(aircraft, "target_speed_kts", speed)
            if (
                progress is None
                or not isinstance(speed, (int, float))
                or not math.isfinite(speed)
                or speed <= 0
            ):
                continue

            effective_speed = (float(speed) + float(target_speed)) / 2.0 if isinstance(target_speed, (int, float)) and target_speed > 0 else float(speed)
            arrivals.append((aircraft, route_id, progress, effective_speed))

        arrivals.sort(key=lambda arrival: str(arrival[0].callsign))
        held_this_update = set()

        for group in shared_waypoint_groups:
            for first_index in range(len(arrivals)):
                first = arrivals[first_index]
                if id(first[0]) in held_this_update:
                    continue

                for second_index in range(first_index + 1, len(arrivals)):
                    second = arrivals[second_index]
                    if (
                        id(second[0]) in held_this_update
                        or self.holding_manager.has_active_holding_route(first[0])
                        or self.holding_manager.has_active_holding_route(second[0])
                    ):
                        continue

                    first_occurrences = sorted(
                        (
                            occurrence
                            for occurrence in group
                            if occurrence[0] == first[1]
                            and occurrence[2] - first[2] > 0
                        ),
                        key=lambda occurrence: occurrence[2] - first[2]
                    )
                    second_occurrences = sorted(
                        (
                            occurrence
                            for occurrence in group
                            if occurrence[0] == second[1]
                            and occurrence[2] - second[2] > 0
                        ),
                        key=lambda occurrence: occurrence[2] - second[2]
                    )
                    if not first_occurrences or not second_occurrences:
                        continue

                    for first_occurrence in first_occurrences:
                        first_remaining = first_occurrence[2] - first[2]
                        first_remaining_active = self._active_route_distance_to_trigger_nm(
                            first[0], self.arrival_routes[first[1]], first_occurrence[1].get("name")
                        )
                        if first_remaining_active is not None:
                            first_remaining = first_remaining_active
                        first_eta_seconds = first_remaining * 3600.0 / first[3]

                        for second_occurrence in second_occurrences:
                            first_name = first_occurrence[1].get("name")
                            second_name = second_occurrence[1].get("name")
                            same_name = (
                                isinstance(first_name, str)
                                and isinstance(second_name, str)
                                and first_name.strip().upper() == second_name.strip().upper()
                            )
                            same_position = self._route_segment_length_nm(
                                {
                                    "latitude": first_occurrence[3][0],
                                    "longitude": first_occurrence[3][1]
                                },
                                {
                                    "latitude": second_occurrence[3][0],
                                    "longitude": second_occurrence[3][1]
                                }
                            ) <= 0.05
                            if not (same_name or same_position):
                                continue

                            second_remaining = second_occurrence[2] - second[2]
                            second_remaining_active = self._active_route_distance_to_trigger_nm(
                                second[0], self.arrival_routes[second[1]], second_occurrence[1].get("name")
                            )
                            if second_remaining_active is not None:
                                second_remaining = second_remaining_active
                            if max(first_remaining, second_remaining) > self.SEQUENCING_WINDOW_NM:
                                continue
                            second_eta_seconds = second_remaining * 3600.0 / second[3]
                            prediction_time = max(first_eta_seconds, second_eta_seconds)
                            if prediction_time > self.SEQUENCING_DECISION_HORIZON_SECONDS:
                                continue
                            first_altitude = (float(getattr(first[0], "altitude_ft", 0))
                                              + float(getattr(first[0], "vertical_speed_fpm", 0)) * prediction_time / 60.0)
                            second_altitude = (float(getattr(second[0], "altitude_ft", 0))
                                               + float(getattr(second[0], "vertical_speed_fpm", 0)) * prediction_time / 60.0)
                            vertical_separation = abs(first_altitude - second_altitude)
                            fastest_speed = max(first[3], second[3])
                            arrival_gap_nm = (
                                abs(first_eta_seconds - second_eta_seconds)
                                * fastest_speed
                                / 3600.0
                            )
                            if arrival_gap_nm >= self.MIN_MERGE_SEPARATION_NM:
                                continue

                            first_waypoint = first_name
                            second_waypoint = second_name
                            if not first_waypoint or not second_waypoint:
                                continue

                            first_timing = (
                                first_eta_seconds,
                                first_remaining,
                                str(first[1]),
                                str(first[0].callsign)
                            )
                            second_timing = (
                                second_eta_seconds,
                                second_remaining,
                                str(second[1]),
                                str(second[0].callsign)
                            )
                            delayed, delayed_waypoint = (
                                (first, first_waypoint)
                                if first_timing > second_timing
                                else (second, second_waypoint)
                            )
                            delayed_eta = first_eta_seconds if delayed is first else second_eta_seconds
                            leader_eta = second_eta_seconds if delayed is first else first_eta_seconds
                            if self._apply_merge_speed_delay(
                                delayed[0], delayed_eta * delayed[3] / 3600.0,
                                leader_eta, fastest_speed
                            ):
                                self._record_separation_event(
                                    delayed[0], first[0] if delayed is second else second[0],
                                    delayed_waypoint, "SPEED REDUCTION",
                                    "Predicted merge spacing was below the configured minimum",
                                )
                                held_this_update.update((id(first[0]), id(second[0])))
                                break
                            detected_conflicts.append({
                                "waypoint": delayed_waypoint,
                                "aircraft": (first[0], second[0]),
                                "routes": self.arrival_routes,
                                "holding_routes": self.holding_routes,
                                "holding_geometries": {
                                    str(pattern.get("id")): self.holding_manager.racetrack_waypoints(pattern)
                                    for pattern in self.holding_routes
                                    if isinstance(pattern, dict)
                                },
                                "active_runway": self.runway.ident,
                                "predicted_timing": {
                                    "first_seconds_to_waypoint": round(first_eta_seconds, 1),
                                    "second_seconds_to_waypoint": round(second_eta_seconds, 1),
                                    "predicted_separation_nm": round(arrival_gap_nm, 2),
                                },
                                "required_separation_nm": self.MIN_MERGE_SEPARATION_NM,
                                "aircraft_timing": {
                                    str(first[0].callsign): {
                                        "route_id": first[1],
                                        "current_waypoint": getattr(first[0], "target_node", None),
                                        "distance_to_fix_nm": round(first_remaining, 2),
                                        "eta_to_fix_seconds": round(first_eta_seconds, 1),
                                        "route_index": getattr(first[0], "route_index", None),
                                        "altitude_ft": getattr(first[0], "altitude_ft", None),
                                        "target_altitude_ft": getattr(first[0], "target_altitude_ft", None),
                                        "speed_kts": getattr(first[0], "speed_kts", None),
                                        "target_speed_kts": getattr(first[0], "target_speed_kts", None),
                                        "heading_deg": getattr(first[0], "heading_deg", None),
                                        "predicted_vertical_separation_ft": round(vertical_separation),
                                    },
                                    str(second[0].callsign): {
                                        "route_id": second[1],
                                        "current_waypoint": getattr(second[0], "target_node", None),
                                        "distance_to_fix_nm": round(second_remaining, 2),
                                        "eta_to_fix_seconds": round(second_eta_seconds, 1),
                                        "route_index": getattr(second[0], "route_index", None),
                                        "altitude_ft": getattr(second[0], "altitude_ft", None),
                                        "target_altitude_ft": getattr(second[0], "target_altitude_ft", None),
                                        "speed_kts": getattr(second[0], "speed_kts", None),
                                        "target_speed_kts": getattr(second[0], "target_speed_kts", None),
                                        "heading_deg": getattr(second[0], "heading_deg", None),
                                        "predicted_vertical_separation_ft": round(vertical_separation),
                                    },
                                },
                                "traffic_context": [
                                    {
                                        "callsign": other.callsign,
                                        "position": {"latitude": other.lat, "longitude": other.lon},
                                        "altitude": other.altitude_ft,
                                        "speed": other.speed_kts,
                                        "heading": other.heading_deg,
                                        "route_id": getattr(other, "arrival_route_id", None),
                                        "route": list(getattr(other, "route", [])),
                                        "target_waypoint": getattr(other, "target_node", None),
                                    }
                                    for other in aircraft_list
                                    if other not in (first[0], second[0])
                                    and getattr(other, "phase", "") in ("ARRIVAL", "FINAL")
                                ],
                            })
                            held_this_update.update((id(first[0]), id(second[0])))
                            break

                        if id(first[0]) in held_this_update or id(second[0]) in held_this_update:
                            break

        detected_conflicts.extend(self._detect_held_waypoint_conflicts(aircraft_list))
        detected_conflicts.extend(self._detect_approach_merge_conflicts(aircraft_list))

        unique_conflicts = {}
        for conflict in detected_conflicts:
            pair = tuple(sorted(str(ac.callsign) for ac in conflict["aircraft"]))
            if pair in getattr(self, "_predictive_pairs", ()):
                continue
            conflict["session_scope"] = self._decision_session_scope()
            key = mistral_controller.conflict_key(conflict)
            unique_conflicts.setdefault(key, conflict)
        active_holds = {
            aircraft.callsign for aircraft in aircraft_list
            if self.holding_manager.has_active_holding_route(aircraft)
        }
        mistral_controller.clear_conflicts(
            set(unique_conflicts), active_holds,
            session_scope=self._decision_session_scope(),
        )
        mistral_controller.process_pending(
            list(unique_conflicts.values()), self.holding_manager,
            self._record_ai_conflict_decision,
        )
        for conflict in unique_conflicts.values():
            requested = mistral_controller.request_conflict(
                conflict,
                self.holding_manager,
                self._record_ai_conflict_decision,
            )
            if requested:
                first, second = conflict["aircraft"]
                self._record_separation_event(
                    first, second, conflict["waypoint"], "MERGE DETECTED",
                    f"Predicted merge spacing {conflict['predicted_timing'].get('predicted_separation_nm')} NM; "
                    f"minimum {conflict.get('required_separation_nm', self.MIN_MERGE_SEPARATION_NM)} NM",
                )
                timing = conflict.get("aircraft_timing", {})
                print(f"CONFLICT CHECK | fix={conflict['waypoint']} | "
                      f"predicted_separation={conflict['predicted_timing']['predicted_separation_nm']} NM | "
                      f"required={conflict.get('required_separation_nm', self.MIN_MERGE_SEPARATION_NM)} NM | conflict=true")
                for aircraft in conflict["aircraft"]:
                    values = timing.get(str(aircraft.callsign), {})
                    print(f"  callsign={aircraft.callsign} route={values.get('route_id')} "
                          f"current_waypoint={values.get('current_waypoint')} "
                          f"distance_to_fix={values.get('distance_to_fix_nm')} NM "
                          f"ETA_to_fix={values.get('eta_to_fix_seconds')} s")

    def _detect_held_waypoint_conflicts(self, aircraft_list):
        """Coordinate active holding patterns with traffic crossing their protected fix."""
        if not hasattr(self, "holding_manager"):
            return []
        conflicts = []
        active_holds = [ac for ac in aircraft_list
                        if self.holding_manager.has_active_holding_route(ac)]
        if not active_holds:
            return conflicts
        horizon = float(getattr(self, "SEQUENCING_DECISION_HORIZON_SECONDS", 1800))
        minimum_nm = float(getattr(self, "MIN_MERGE_SEPARATION_NM", 6.0))
        for held in active_holds:
            hold = self.holding_manager.state_for(held) or {}
            fix = str(hold.get("rejoin_waypoint") or hold.get("holding_fix") or "").upper()
            route_id = hold.get("holding_route_id")
            pattern = self.holding_manager._holding_route_by_id(route_id) or {}
            geometry = self.holding_manager.racetrack_waypoints(pattern)
            if not fix or len(geometry) < 2:
                continue
            speed = max(1.0, float(getattr(held, "speed_kts", 0) or
                                   getattr(held, "holding_speed_kts", 0) or 1))
            circuit_nm = sum(self.holding_manager._distance_nm(a, b)
                             for a, b in zip(geometry, geometry[1:]))
            if circuit_nm <= 0:
                continue
            start_index = max(0, int(getattr(held, "route_index", 0) or 0))
            route = list(getattr(held, "route", []) or [])
            rejoin_index = next((i for i in range(start_index, len(route))
                                 if str(route[i]).upper() == fix), None)
            for crossing in aircraft_list:
                if crossing is held or self.holding_manager.has_active_holding_route(crossing):
                    continue
                route = list(getattr(crossing, "route", []) or [])
                index = int(getattr(crossing, "route_index", 0) or 0)
                occurrence = next((i for i in range(max(0, index), len(route))
                                  if str(route[i]).upper() == fix), None)
                if occurrence is None:
                    crossing_clearance = getattr(crossing, "crossing_clearance", None) or {}
                    if str(crossing_clearance.get("fix", "")).upper() != fix:
                        continue
                try:
                    if occurrence is not None:
                        crossing_node = self.graph.get_node(str(route[index]).upper())
                        distance = self._distance_nm_between(
                            {"lat": crossing.lat, "lon": crossing.lon}, crossing_node
                        )
                    else:
                        destination = self.graph.get_node(fix)
                        distance = self._distance_nm_between(
                            {"lat": crossing.lat, "lon": crossing.lon}, destination
                        )
                except (AttributeError, KeyError, TypeError, ValueError):
                    distance = float(getattr(crossing, "crossing_clearance", {}).get("distance_nm", 0) or 0)
                if occurrence is not None and occurrence > index + 1:
                    previous = self.graph.get_node(str(route[index + 1]).upper())
                    distance += sum(self._distance_nm_between(
                        self.graph.get_node(str(route[i]).upper()),
                        self.graph.get_node(str(route[i + 1]).upper()),
                    ) for i in range(index + 1, occurrence))
                crossing_speed = max(1.0, float(getattr(crossing, "speed_kts", 0) or 1))
                crossing_eta = distance * 3600 / crossing_speed
                if crossing_eta > horizon:
                    continue
                # Approximate next hold-fix passage from the racetrack circuit phase.
                hold_eta = max(0.0, circuit_nm * 3600 / speed)
                phase = hold.get("seconds_to_rejoin")
                if phase is None:
                    cursor = int(hold.get("holding_rejoin_index", start_index) or 0)
                    held_route = list(getattr(held, "holding_waypoints", []) or geometry)
                    cursor = min(max(0, cursor), len(held_route) - 1)
                    remaining_geometry = held_route[cursor:]
                    remaining_nm = sum(self.holding_manager._distance_nm(a, b)
                                       for a, b in zip(remaining_geometry, remaining_geometry[1:]))
                    phase = remaining_nm * 3600 / speed
                hold_eta = max(0.0, min(circuit_nm * 3600 / speed, float(phase)))
                gap_nm = abs(crossing_eta - hold_eta) * max(speed, crossing_speed) / 3600
                crossing_rate = float(getattr(crossing, "target_vertical_speed_fpm", None)
                                       or getattr(crossing, "vertical_speed_fpm", 0) or 0)
                crossing_altitude = float(getattr(crossing, "altitude_ft", 0)) + crossing_rate * crossing_eta / 60
                held_altitude = float(hold.get("target_holding_level_ft") or
                                      getattr(held, "holding_altitude_ft", getattr(held, "altitude_ft", 0)))
                held_rate = float(getattr(held, "target_vertical_speed_fpm", None)
                                  or getattr(held, "vertical_speed_fpm", 0) or 0)
                held_altitude_at_fix = held_altitude + held_rate * hold_eta / 60
                vertical_gap = abs(crossing_altitude - held_altitude_at_fix)
                if (gap_nm >= minimum_nm
                        or vertical_gap >= float(getattr(self, "MIN_VERTICAL_SEPARATION_FT", 1000))):
                    continue
                conflict = {
                    "waypoint": fix, "aircraft": (held, crossing),
                    "routes": self.arrival_routes, "holding_routes": self.holding_routes,
                    "holding_geometries": {str(route_id): geometry},
                    "active_runway": getattr(getattr(self, "runway", None), "ident", None),
                    "conflict_type": "ACTIVE_HOLD_CROSSING", "traffic_snapshot": True,
                    "predicted_timing": {"first_seconds_to_waypoint": round(hold_eta, 1),
                        "second_seconds_to_waypoint": round(crossing_eta, 1),
                        "predicted_separation_nm": round(gap_nm, 2),
                        "predicted_vertical_separation_ft": round(vertical_gap),
                        "predicted_levels_ft": {str(held.callsign): round(held_altitude_at_fix),
                                                 str(crossing.callsign): round(crossing_altitude)},
                        "holding_circuit_seconds": round(circuit_nm * 3600 / speed, 1),
                        "holding_geometry_nm": round(circuit_nm, 2),
                        "rejected_alternatives": ["cross at assigned level", "release hold on predicted conflict"]},
                    "required_separation_nm": minimum_nm,
                    "aircraft_timing": {
                        str(held.callsign): {"eta_to_fix_seconds": round(hold_eta, 1),
                            "altitude_ft": getattr(held, "altitude_ft", None),
                            "target_altitude_ft": held_altitude, "speed_kts": speed,
                            "target_speed_kts": getattr(held, "target_speed_kts", speed),
                            "route_id": route_id, "active_hold": True},
                        str(crossing.callsign): {"eta_to_fix_seconds": round(crossing_eta, 1),
                            "altitude_ft": getattr(crossing, "altitude_ft", None),
                            "target_altitude_ft": getattr(crossing, "target_altitude_ft", None),
                            "speed_kts": crossing_speed,
                            "target_speed_kts": getattr(crossing, "target_speed_kts", crossing_speed),
                            "route_id": getattr(crossing, "arrival_route_id", None),
                            "crossing_restriction": getattr(crossing, "crossing_clearance", None),
                            "climb_descend_rate_fpm": crossing_rate}},
                    "traffic_context": [],
                }
                conflict["priority_callsign"] = str(held.callsign)
                conflict["trailing_callsign"] = str(crossing.callsign)
                conflict["decision_source"] = "shared_waypoint_traffic_assessment"
                conflicts.append(conflict)
        return conflicts

    def _record_ai_conflict_decision(self, result):
        decision = result["decision"]
        conflict = result["conflict"]
        if not hasattr(self, "ai_decision_log"):
            self.ai_decision_log = []
        selected = decision.get("callsign")
        decision_source = result.get("decision_source", "DETERMINISTIC_FALLBACK")
        self._count_decision_audit("SHARED_WAYPOINT_CONFLICT", decision_source)
        self.ai_decision_log.insert(0, {
            "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
            "callsign": selected,
            "controller": decision["controller"],
            "decision": decision["decision"],
            "instruction": decision["instruction"],
            "conflict_waypoint": conflict["waypoint"],
            "other_aircraft": next(
                (aircraft.callsign for aircraft in conflict["aircraft"]
                 if aircraft.callsign != selected), None
            ),
            "altitude": decision.get("altitude"),
            "speed": decision.get("speed"),
            "holding_route_id": decision.get("holding_route_id"),
            "hold_circuits": decision.get("hold_circuits"),
            "rejoin_node": decision.get("rejoin_node"),
            "reason": decision["reason"],
            "decision_source": decision_source,
            "lifecycle_state": "COMMITTED" if result.get("holding") else "REJECTED",
            "validation_result": result.get("validation_result"),
            "validation_reason": result.get("validation_reason"),
            "hold_failures": result.get("hold_failures", []),
            "aircraft_ahead": conflict.get("predicted_timing", {}).get("aircraft_ahead"),
            "aircraft_behind": conflict.get("predicted_timing", {}).get("aircraft_behind"),
            "current_separation_nm": conflict.get("predicted_timing", {}).get("current_separation_nm"),
            "relative_closure_rate_kts": conflict.get("predicted_timing", {}).get("relative_closure_rate_kts"),
            "predicted_merge_separation_nm": conflict.get("predicted_timing", {}).get("predicted_separation_nm"),
            "prediction_horizon_seconds": conflict.get("predicted_timing", {}).get("prediction_horizon_seconds"),
            "aircraft_timing": conflict.get("aircraft_timing", {}),
            "conflict_type": conflict.get("conflict_type", "ARRIVAL_MERGE"),
            "predicted_levels_ft": conflict.get("predicted_timing", {}).get("predicted_levels_ft", {}),
            "predicted_etas_seconds": {
                str(callsign): values.get("eta_to_fix_seconds")
                for callsign, values in conflict.get("aircraft_timing", {}).items()
            },
            "chosen_action": decision.get("decision"),
            "rejected_alternatives": conflict.get("predicted_timing", {}).get("rejected_alternatives", []),
            "decision_source_detail": conflict.get("decision_source"),
        })
        del self.ai_decision_log[50:]

    def _count_decision_audit(self, decision_type, decision_source):
        if not hasattr(self, "decision_audit_counts"):
            self.decision_audit_counts = {}
        by_type = self.decision_audit_counts.setdefault(str(decision_type), {})
        source = str(decision_source or "UNATTRIBUTED")
        by_type[source] = by_type.get(source, 0) + 1

    def _record_guidance_event(self, aircraft, event, waypoint, reason, decision_source=None):
        if not hasattr(self, "_last_separation_event_at"):
            self._last_separation_event_at = {}
        if not hasattr(self, "ai_decision_log"):
            self.ai_decision_log = []
        event_key = (str(aircraft.callsign), str(event), str(waypoint),
                     getattr(aircraft, "route_index", None),
                     str(reason) if event == "APPROACH CLEARANCE WITHHELD" else None)
        now = datetime.now().astimezone()
        previous = self._last_separation_event_at.get(event_key)
        if previous is not None and (now - previous).total_seconds() < 30:
            return
        self._last_separation_event_at[event_key] = now
        if decision_source is None:
            if str(event).startswith("AI "):
                decision_source = "AI"
            elif str(event).startswith("DETERMINISTIC "):
                decision_source = "DETERMINISTIC_FALLBACK"
            elif event == "APPROACH CLEARANCE WITHHELD":
                decision_source = "SAFETY_REJECTION"
            else:
                decision_source = "UNATTRIBUTED"
        decision_type = ("APPROACH_ENTRY" if "APPROACH ENTRY" in event
                         else "HOLD_RELEASE" if "HOLD RELEASE" in event or "HOLD CONTINUED" in event
                         else "HOLD_LEVEL" if "HOLD LEVEL" in event
                         else "APPROACH_RESOLUTION" if "APPROACH WAIT" in event or "HOLD SELECTED" in event
                         else str(event))
        self._count_decision_audit(decision_type, decision_source)
        logging.getLogger(__name__).info(
            "Aircraft navigation event",
            extra={
                "event": str(event),
                "aircraft_callsign": getattr(aircraft, "callsign", None),
                "route_id": getattr(aircraft, "arrival_route_id", None),
                "route_cursor": getattr(aircraft, "route_index", None),
                "active_route": list(getattr(aircraft, "route", []) or []),
                "assigned_waypoint": getattr(aircraft, "assigned_node", None),
                "target_waypoint": getattr(aircraft, "target_node", None),
                "clearance_direct_node": getattr(getattr(aircraft, "clearance", None), "direct_node", None),
                "distance_nm": getattr(aircraft, "current_distance", None),
                "altitude_ft": getattr(aircraft, "altitude_ft", None),
                "target_altitude_ft": getattr(aircraft, "target_altitude_ft", None),
                "heading_deg": getattr(aircraft, "heading_deg", None),
                "target_heading_deg": getattr(aircraft, "target_heading_deg", None),
                "speed_kts": getattr(aircraft, "speed_kts", None),
                "guidance_mode": getattr(aircraft, "phase", None),
                "hold_active": bool(callable(getattr(getattr(self, "holding_manager", None),
                                                       "has_active_holding_route", None))
                                    and self.holding_manager.has_active_holding_route(aircraft)),
                "approach_clearance": bool(getattr(aircraft, "approach_clearance", False)),
                "approach_entry_node": getattr(aircraft, "_approach_entry_node", None),
                "decision_source": decision_source,
                "reason": reason,
            },
        )
        self.ai_decision_log.insert(0, {
            "timestamp": now.isoformat(timespec="seconds"),
            "callsign": aircraft.callsign,
            "controller": "Arrival",
            "decision": event,
            "instruction": event.replace("_", " "),
            "conflict_waypoint": waypoint,
            "route_id": getattr(aircraft, "arrival_route_id", None),
            "route_index": getattr(aircraft, "route_index", None),
            "active_route": list(getattr(aircraft, "route", []) or []),
            "assigned_waypoint": getattr(aircraft, "assigned_node", None),
            "target_waypoint": getattr(aircraft, "target_node", None),
            "clearance_direct_node": getattr(getattr(aircraft, "clearance", None), "direct_node", None),
            "distance_nm": getattr(aircraft, "current_distance", None),
            "altitude": getattr(aircraft, "altitude_ft", None),
            "target_altitude_ft": getattr(aircraft, "target_altitude_ft", None),
            "speed": getattr(aircraft, "speed_kts", None),
            "target_speed_kts": getattr(aircraft, "target_speed_kts", None),
            "next_constrained_waypoint": getattr(aircraft, "target_node", None),
            "reason": reason,
            "decision_source": decision_source,
        })
        del self.ai_decision_log[50:]

    def _record_separation_event(self, aircraft, other, waypoint, action, reason):
        aircraft_pair = tuple(sorted((str(aircraft.callsign), str(getattr(other, "callsign", "")))))
        event_key = (aircraft_pair, str(waypoint), str(action))
        now = datetime.now().astimezone()
        previous = self._last_separation_event_at.get(event_key)
        if previous is not None and (now - previous).total_seconds() < 30:
            return
        self._last_separation_event_at[event_key] = now
        separation_nm, closure_kts = self._relative_closure(aircraft, other) if other is not None else (None, None)
        ahead, behind = None, None
        eta_ahead, eta_behind = None, None
        if other is not None:
            etas = []
            for item in (aircraft, other):
                route = self.arrival_routes.get(getattr(item, "arrival_route_id", None))
                speed = getattr(item, "target_speed_kts", None) or getattr(item, "speed_kts", 0)
                progress = self._route_progress_nm(item, route) if route else None
                eta = (self._approach_merge_eta_seconds(item, route, progress, float(speed))
                       if route and progress is not None and speed else None)
                etas.append(eta)
            if etas[0] is not None and etas[1] is not None:
                ahead, behind = ((aircraft.callsign, other.callsign) if etas[0] <= etas[1]
                                 else (other.callsign, aircraft.callsign))
                eta_ahead, eta_behind = sorted(etas)
        self.ai_decision_log.insert(0, {
            "timestamp": now.isoformat(timespec="seconds"),
            "callsign": aircraft.callsign,
            "other_aircraft": getattr(other, "callsign", None),
            "controller": "Arrival",
            "decision": action,
            "instruction": f"{action} at shared waypoint {waypoint}",
            "conflict_waypoint": waypoint,
            "altitude": getattr(aircraft, "target_altitude_ft", None),
            "speed": getattr(aircraft, "target_speed_kts", None),
            "current_separation_nm": round(separation_nm, 2) if separation_nm is not None else None,
            "relative_closure_rate_kts": round(closure_kts, 1) if closure_kts is not None else None,
            "aircraft_ahead": ahead,
            "aircraft_behind": behind,
            "eta_ahead_at_merge_seconds": round(eta_ahead, 1) if eta_ahead is not None else None,
            "eta_behind_at_merge_seconds": round(eta_behind, 1) if eta_behind is not None else None,
            "target_speed_kts": getattr(aircraft, "target_speed_kts", None),
            "target_altitude_ft": getattr(aircraft, "target_altitude_ft", None),
            "reason": reason,
        })
        del self.ai_decision_log[50:]

    def _enforce_predictive_separation(self, aircraft_list):
        """Apply speed control for predicted near-term conflicts before movement."""
        traffic = [ac for ac in aircraft_list
                   if getattr(ac, "phase", "") in ("ARRIVAL", "FINAL", "DEPARTURE")
                   and not getattr(ac, "on_ground", False)]
        previous = getattr(self, "_predictive_pairs", {})
        self._predictive_pairs = {}
        kinematics = []
        for aircraft in traffic:
            speed_kts = max(0.0, float(getattr(aircraft, "speed_kts", 0) or 0))
            heading = math.radians(float(getattr(aircraft, "heading_deg", 0) or 0))
            speed_nm_per_second = speed_kts / 3600.0
            kinematics.append((
                aircraft,
                float(aircraft.lat),
                float(aircraft.lon),
                speed_kts,
                speed_nm_per_second * math.sin(heading),
                speed_nm_per_second * math.cos(heading),
            ))

        for first_index, first_data in enumerate(kinematics):
            first, first_lat, first_lon, first_speed_kts, first_east, first_north = first_data
            for second_data in kinematics[first_index + 1:]:
                second, second_lat, second_lon, second_speed_kts, second_east, second_north = second_data
                mean_latitude = math.radians((first_lat + second_lat) / 2.0)
                east = (second_lon - first_lon) * 60.0 * math.cos(mean_latitude)
                north = (second_lat - first_lat) * 60.0
                detection_radius_nm = max(
                    self.MIN_MERGE_SEPARATION_NM,
                    self.CONFLICT_WARNING_DISTANCE_NM,
                    self.CRITICAL_SEPARATION_NM,
                )
                maximum_closure_nm = (
                    detection_radius_nm + (first_speed_kts + second_speed_kts)
                    * self.PREDICTION_LOOKAHEAD_SECONDS / 3600.0 + 1e-9
                )
                if math.hypot(east, north) > maximum_closure_nm:
                    continue
                relative_east = second_east - first_east
                relative_north = second_north - first_north
                relative_speed_sq = relative_east ** 2 + relative_north ** 2
                if relative_speed_sq <= 1e-12:
                    closest_time = 0.0
                else:
                    closest_time = max(0.0, min(self.PREDICTION_LOOKAHEAD_SECONDS,
                        -(east * relative_east + north * relative_north) / relative_speed_sq))
                closest_distance = math.hypot(east + relative_east * closest_time,
                                              north + relative_north * closest_time)
                vertical_difference = abs(
                    (float(getattr(second, "altitude_ft", 0)) - float(getattr(first, "altitude_ft", 0)))
                    + (float(getattr(second, "vertical_speed_fpm", 0))
                       - float(getattr(first, "vertical_speed_fpm", 0))) * closest_time / 60.0
                )
                if closest_distance < self.CONFLICT_WARNING_DISTANCE_NM:
                    self._record_separation_event(
                        first, second, getattr(first, "target_node", None), "SEPARATION WARNING",
                        f"Predicted closest spacing {closest_distance:.2f} NM in {closest_time:.0f} seconds",
                    )
                if closest_distance <= self.CRITICAL_SEPARATION_NM:
                    self._record_separation_event(
                        first, second, getattr(first, "target_node", None), "CRITICAL SEPARATION CONFLICT",
                        f"Aircraft are predicted {closest_distance:.2f} NM apart in {closest_time:.0f} seconds",
                    )
                if closest_distance >= self.MIN_MERGE_SEPARATION_NM:
                    continue

                first_route = self.arrival_routes.get(getattr(first, "arrival_route_id", None), {})
                second_route = self.arrival_routes.get(getattr(second, "arrival_route_id", None), {})
                first_progress = self._route_progress_nm(first, first_route) if first_route else None
                second_progress = self._route_progress_nm(second, second_route) if second_route else None
                if (getattr(first, "arrival_route_id", None) == getattr(second, "arrival_route_id", None)
                        and first_progress is not None and second_progress is not None):
                    yielding, leader = (first, second) if first_progress < second_progress else (second, first)
                else:
                    first_eta = (self._approach_merge_eta_seconds(first, first_route, first_progress, first_speed_kts)
                                 if first_progress is not None else None)
                    second_eta = (self._approach_merge_eta_seconds(second, second_route, second_progress, second_speed_kts)
                                  if second_progress is not None else None)
                    if first_eta is not None and second_eta is not None:
                        yielding, leader = (first, second) if first_eta >= second_eta else (second, first)
                    else:
                        yielding, leader = (first, second) if first_speed_kts <= second_speed_kts else (second, first)

                pair = tuple(sorted((str(first.callsign), str(second.callsign))))
                merge = self._next_common_route_waypoint(yielding, leader)
                decision_id = (*self._decision_session_scope(), "predictive", *pair)
                self._predictive_pairs[pair] = decision_id
                self._resolve_predictive_pair(
                    yielding, leader, traffic, merge, closest_distance, closest_time,
                    vertical_difference, (math.hypot(east, north)), decision_id,
                    {first.callsign: first_progress, second.callsign: second_progress},
                    math.sqrt(relative_speed_sq),
                )

        for pair in previous.keys() - self._predictive_pairs.keys():
            mistral_controller.cancel_operational_decision(previous[pair])
            getattr(self, "_predictive_commits", {}).pop(previous[pair], None)
            getattr(self, "_predictive_speed_attempts", set()).discard(previous[pair])

    def _resolve_predictive_pair(self, yielding, leader, traffic, merge, distance, seconds,
                                 vertical, current_distance, decision_id, progress, closure):
        manager = self.holding_manager
        if manager.has_active_holding_route(yielding) and not manager.has_active_holding_route(leader):
            yielding, leader = leader, yielding
        pair = (yielding, leader)
        fields = ("callsign", "lat", "lon", "altitude_ft", "heading_deg", "speed_kts",
                  "vertical_speed_fpm", "target_speed_kts", "target_altitude_ft", "arrival_route_id",
                  "route_index", "route", "target_node", "phase", "holding_route_id")
        states = [{field: getattr(ac, field, None) for field in fields} for ac in pair]
        choices = {}
        options = {}
        minimum = self._minimum_sequencing_speed(yielding)
        target = getattr(yielding, "target_speed_kts", None)
        deficit = self.MIN_MERGE_SEPARATION_NM - distance
        if (not manager.has_active_holding_route(yielding)
                and isinstance(target, (int, float)) and target > minimum):
            speed = max(minimum, target - self.MAX_SEQUENCING_SPEED_DELTA_KTS,
                        min(target, leader.speed_kts - max(.25, deficit) * 12))
            if speed < target:
                choices["SPEED_ADJUST"] = dict(speed=speed)
        levels = [leader.altitude_ft + 1000, leader.altitude_ft - 1000]
        levels = [level for level in levels if level >= 1000 and all(
            other is yielding or other is leader or
            abs(other.altitude_ft - level) >= self.MIN_VERTICAL_SEPARATION_FT for other in traffic)]
        active = any(manager.has_active_holding_route(ac) for ac in pair)
        if levels and not manager.has_active_holding_route(yielding):
            choices["ALTITUDE_SEPARATION"] = dict(altitude=min(levels, key=lambda n: abs(n-yielding.altitude_ft)))
        safe_wait = (vertical >= self.MIN_VERTICAL_SEPARATION_FT and
                     abs(yielding.altitude_ft - leader.altitude_ft) >= self.MIN_VERTICAL_SEPARATION_FT and
                     (yielding.altitude_ft - leader.altitude_ft) *
                     (yielding.altitude_ft - leader.altitude_ft +
                      (yielding.vertical_speed_fpm - leader.vertical_speed_fpm) * seconds / 60) > 0)
        if safe_wait:
            # Clearance changes can initiate a climb or descent after this sample.
            lower, upper = sorted(pair, key=lambda ac: ac.altitude_ft)
            lower_ceiling = max(lower.altitude_ft, getattr(lower, "target_altitude_ft", None) or lower.altitude_ft)
            upper_floor = min(upper.altitude_ft, getattr(upper, "target_altitude_ft", None) or upper.altitude_ft)
            safe_wait = upper_floor - lower_ceiling >= self.MIN_VERTICAL_SEPARATION_FT
        if safe_wait:
            choices["WAIT"] = {}
        for ac in pair:
            options[ac.callsign] = []
            for option in manager.compatible_holding_options(ac, merge) if merge and not active else ():
                rid = option["holding_route_id"]
                route = manager._holding_route_by_id(rid)
                levels_ft = manager.safe_holding_levels(ac, rid, exclude_current=False)
                limit = float(route.get("max_speed_kt", 230))
                speed = math.floor(min(ac.speed_kts, limit))
                if speed <= 0:
                    continue
                options[ac.callsign].append(dict(option, capacity=route.get("capacity", 1),
                    available_levels_ft=levels_ft, max_speed_kt=limit, requested_speed=speed))
                for level in levels_ft:
                    for circuits in range(1, manager.MAX_PLANNED_CIRCUITS + 1):
                        key = f"HOLD {ac.callsign} {rid} {level:g} {speed} {circuits}"
                        choices[key] = dict(callsign=ac.callsign, holding_route_id=rid,
                            holding_fix=option["holding_fix"], rejoin_node=option["rejoin_node"] or option["holding_fix"],
                            altitude=level, speed=speed, hold_circuits=circuits)
        emergency = (current_distance <= self.CRITICAL_SEPARATION_NM and
                     abs(yielding.altitude_ft-leader.altitude_ft) < self.MIN_VERTICAL_SEPARATION_FT)
        snapshot = dict(aircraft=states, common_waypoint=merge, route_progress_nm=progress,
            closest_nm=distance, seconds=seconds, vertical_ft=vertical, options=options,
            current_distance_nm=current_distance, required_nm=self.MIN_MERGE_SEPARATION_NM,
            active_assignments=[(ac.callsign, getattr(ac, "holding_route_id", None)) for ac in traffic
                                if manager.has_active_holding_route(ac)],
            nearby=[{k: getattr(ac, k, None) for k in fields[:7]} for ac in traffic
                    if ac is not yielding and ac is not leader and
                    math.hypot((ac.lat-yielding.lat)*60, (ac.lon-yielding.lon)*60*
                               math.cos(math.radians(yielding.lat))) < 30],
            speed_attempted=(hasattr(yielding, "_engine_predictive_applied_target_speed")
                or decision_id in getattr(self, "_predictive_speed_attempts", ())))
        # Recompute the menu every tick. Compare both moving aircraft with tolerances
        # while retaining exact route, ownership and clearance identity.
        signature = dict(merge=merge, menu=tuple(choices), emergency=emergency,
                         predictive_timing=(distance, seconds, vertical),
                         nearby_callsigns=tuple(item["callsign"] for item in snapshot["nearby"]),
                         assignments=tuple(snapshot["active_assignments"]),
                         hold_context=tuple((name, opt["holding_route_id"], opt["occupancy"],
                                             opt["rejoin_node"]) for name, routes in options.items()
                                            for opt in routes),
                         aircraft=tuple((ac.callsign, id(ac), tuple(ac.route), ac.route_index,
                           getattr(ac, "target_node", None), getattr(ac, "arrival_route_id", None),
                           ac.phase, getattr(ac, "target_altitude_ft", None),
                           getattr(ac, "target_speed_kts", None)) for ac in pair),
                         predictive_motion=tuple((ac.lat, ac.lon, ac.altitude_ft, ac.heading_deg,
                                                   ac.speed_kts, ac.vertical_speed_fpm) for ac in pair))
        if not hasattr(self, "_predictive_commits"):
            self._predictive_commits = {}
        committed = self._predictive_commits.get(decision_id)
        repeat = committed and mistral_controller._operational_snapshot_matches(committed[0], signature)
        if repeat and committed[1]["choice"] not in ("SPEED_ADJUST", "ALTITUDE_SEPARATION"):
            return
        fallback = "WAIT" if safe_wait else ("SPEED_ADJUST" if "SPEED_ADJUST" in choices else "ALTITUDE_SEPARATION")
        if repeat:
            # The update loop restores temporary targets before each separation pass.
            answer = committed[1]
        elif emergency or not choices:
            reason = "Immediate separation breach" if emergency else "No safe maneuver available"
            answer = dict(choice="ALTITUDE_SEPARATION", reason=reason, source="deterministic_fallback")
            mistral_controller.cancel_operational_decision(decision_id)
        else:
            prompt = ("Resolve this simulated predictive conflict. Return JSON with choice and reason. "
                      "Choose one exact menu string. HOLD fields are callsign, route ID, altitude ft, speed kt, circuits. "
                      "Fix, speed and rejoin are bound to the listed route option. "
                      "Other maneuvers apply to the first aircraft. " +
                      json.dumps(dict(snapshot=snapshot, menu=list(choices),
                                      maneuvers={k:v for k,v in choices.items() if not k.startswith("HOLD ")})))
            answer = mistral_controller.operational_choice(decision_id, prompt, choices, signature, fallback)
            if answer.get("status") == "pending":
                return
        choice, source, reason = answer["choice"], answer["source"], answer["reason"]
        rejected = source != "Groq" or choice not in choices
        if choice not in choices and source == "Groq":
            reason, source, choice = "Recommendation outside live menu", "deterministic_fallback", fallback
        selected = yielding
        params = choices.get(choice, {})
        if choice.startswith("HOLD ") and choice in choices:
            selected = next(ac for ac in pair if ac.callsign == params["callsign"])
            result = manager.apply_holding_route(selected, params["holding_route_id"],
                decision_source=source, circuits=params["hold_circuits"], preferred_level_ft=params["altitude"], requested_speed_kts=params["speed"],
                required_delay_seconds=seconds + deficit / closure if closure else None)
            if not result["success"]:
                reason = result.get("message", "Hold failed live validation")
                choice, source, rejected, selected = fallback, "deterministic_fallback", True, yielding
                params = choices.get(choice, {})
        if choice == "SPEED_ADJUST":
            if not hasattr(self, "_predictive_speed_attempts"):
                self._predictive_speed_attempts = set()
            self._predictive_speed_attempts.add(decision_id)
            if not hasattr(selected, "_engine_predictive_original_target_speed"):
                selected._engine_predictive_original_target_speed = target
            selected.assign_speed(params["speed"])
            selected._sequence_speed_ceiling = selected._engine_predictive_applied_target_speed = params["speed"]
        elif choice == "ALTITUDE_SEPARATION" and params:
            if not hasattr(selected, "_separation_original_target_altitude"):
                selected._separation_original_target_altitude = selected.target_altitude_ft
            selected.target_vertical_speed_fpm = None
            selected.assign_altitude(params["altitude"])
            selected._separation_applied_target_altitude = params["altitude"]
            selected.separation_status = "CRITICAL CONFLICT"
        action = choice.split()[0] if choice in choices else "NO_SAFE_ACTION"
        if repeat:
            return
        # Consume this response once. A later conflict must get fresh advice even
        # if a released hold returns the aircraft to the same route and level.
        mistral_controller.clear_operational_decision(decision_id)
        self._predictive_commits[decision_id] = signature, dict(choice=choice, source=source, reason=reason)
        row = dict(timestamp=datetime.now().astimezone().isoformat(timespec="seconds"),
                   controller="Arrival", callsign=selected.callsign,
                   other_aircraft=next(ac.callsign for ac in pair if ac is not selected),
                   decision=action, instruction=f"{action} for {selected.callsign}", reason=reason,
                   conflict_waypoint=merge, predicted_merge_separation_nm=distance,
                   time_to_closest_seconds=seconds, predicted_vertical_ft=vertical,
                   decision_source=source, validation_result="fallback" if rejected else "validated",
                   fallback_reason=reason if rejected else None,
                   groq_explanation=answer["reason"] if answer.get("source") == "Groq" else None)
        row.update(params)
        unavailable = []
        for ac in pair:
            for option in options[ac.callsign]:
                if not option["available_levels_ft"]:
                    route = manager._holding_route_by_id(option["holding_route_id"])
                    unavailable.append(dict(callsign=ac.callsign, route=route["id"],
                        level_diagnostics=manager.holding_level_diagnostics(ac, route)))
        if unavailable:
            row["hold_failures"] = unavailable
        if not hasattr(self, "ai_decision_log"):
            self.ai_decision_log = []
        self.ai_decision_log.insert(0, row)
        del self.ai_decision_log[50:]
        self._count_decision_audit("PREDICTIVE_SEPARATION", source)
        logging.getLogger(__name__).info("Predictive separation decision %s", row)

    @staticmethod
    def _next_common_route_waypoint(first, second):
        first_route = getattr(first, "route", [])
        second_route = getattr(second, "route", [])
        first_index = max(0, int(getattr(first, "route_index", 0)))
        second_index = max(0, int(getattr(second, "route_index", 0)))
        second_names = {str(name).upper() for name in second_route[second_index:]}
        return next((name for name in first_route[first_index:]
                     if str(name).upper() in second_names), None)

    def _record_route_following_actions(self, aircraft_list):
        by_route = {}
        for aircraft in aircraft_list:
            if not hasattr(aircraft, "_separation_target_speed"):
                continue
            route = self.arrival_routes.get(getattr(aircraft, "arrival_route_id", None))
            if not route:
                continue
            progress = self._route_progress_nm(aircraft, route)
            if progress is not None:
                by_route.setdefault(aircraft.arrival_route_id, []).append((progress, aircraft))
        for arrivals in by_route.values():
            arrivals.sort(key=lambda item: item[0])
            for index, (_, follower) in enumerate(arrivals):
                if not hasattr(follower, "_separation_target_speed"):
                    continue
                leader = next((ac for _, ac in arrivals[index + 1:]), None)
                self._record_separation_event(
                    follower, leader, getattr(follower, "target_node", None), "SPEED REDUCTION",
                    f"Same-route following spacing applied at {getattr(follower, 'target_speed_kts', 0):.0f} knots",
                )

    def _choose_holding_level(self, aircraft, hold):
        current_level = hold.get("target_holding_level_ft")
        holding_id = hold.get("holding_route_id")
        safe_levels = self.holding_manager.safe_holding_levels(aircraft, holding_id)
        interval = int(hold.get("completed_circuits", 0)) // 2
        decision_id = ("holding-level", *self._decision_session_scope(),
                       str(aircraft.callsign), str(holding_id), interval)
        occupants = [
            {"callsign": item.get("callsign"), "level_ft": item.get("holding_level_ft"),
             "circuits_completed": item.get("circuits_completed")}
            for item in self.holding_manager.active_holding_routes()
            if str(item.get("holding_route_id")) == str(holding_id)
        ]
        snapshot = {
            "session_scope": self._decision_session_scope(),
            "callsign": str(aircraft.callsign), "holding_route_id": str(holding_id),
            "current_level_ft": float(current_level or aircraft.altitude_ft),
            "safe_levels_ft": tuple(int(level) for level in safe_levels),
            "occupants": tuple(sorted((str(item["callsign"]), item["level_ft"])
                                       for item in occupants)),
        }
        holding_config = self.holding_manager._holding_route_by_id(holding_id) or {}
        fallback_level = self.holding_manager._select_holding_level(
            aircraft, holding_config,
            self.holding_manager._flight_level(holding_config.get("lower_limit")),
            self.holding_manager._flight_level(holding_config.get("upper_limit")),
            exclude_aircraft=aircraft, exclude_level=current_level,
        ) if safe_levels else None
        fallback = str(int(fallback_level)) if fallback_level is not None else "REMAIN"
        choices = {"REMAIN", *(str(int(level)) for level in safe_levels)}
        prompt = json.dumps({
            "task": "After a completed circuit, choose REMAIN or one safe holding level listed below.",
            "aircraft": {"callsign": aircraft.callsign,
                         "type": getattr(aircraft, "aircraft_type", None),
                         "altitude_ft": aircraft.altitude_ft,
                         "current_holding_level_ft": current_level,
                         "speed_kts": aircraft.speed_kts,
                         "holding_fix": hold.get("rejoin_waypoint"),
                         "circuits_completed": hold.get("completed_circuits"),
                         "holding_route_id": holding_id},
            "available_safe_levels_ft": safe_levels,
            "other_aircraft_in_hold": occupants,
            "hold_capacity": holding_config.get("capacity"),
            "policy": "Level changes are considered only at the existing eligible circuit boundary; use 2,000 ft spacing when practical.",
            "choice_schema": {"choice": "REMAIN or one listed level in feet", "reason": "short rationale"},
        }, separators=(",", ":"))
        result = (mistral_controller.operational_choice(
            decision_id, prompt, choices, snapshot, fallback
        ) if getattr(self, "ai_arrival_decisions_enabled", False) else {
            "status": "decided", "choice": fallback, "source": "deterministic_fallback",
            "reason": "AI path disabled for this engine instance",
        })
        if result["status"] == "pending":
            return {"choice": "PENDING", "level_ft": None, "source": "pending"}
        if result["choice"] == "REMAIN":
            self._record_guidance_event(
                aircraft, "AI HOLD LEVEL RETAINED", hold.get("rejoin_waypoint"),
                f"{result.get('reason', '')}; source={result.get('source')}",
            )
            return {"choice": "REMAIN", "level_ft": None, "source": result.get("source")}
        try:
            selected_level = float(result["choice"])
        except (TypeError, ValueError):
            selected_level = None
        if selected_level not in safe_levels:
            selected_level = fallback_level
            source = "deterministic_fallback"
            reason = "AI level no longer passes current holding-level safety validation"
        else:
            source = result.get("source")
            reason = result.get("reason", "")
        if selected_level is None:
            return {"choice": "REMAIN", "level_ft": None, "source": source}
        self._record_guidance_event(
            aircraft, "AI HOLD LEVEL SELECTED" if source == "Groq"
            else "DETERMINISTIC HOLD LEVEL SELECTED",
            hold.get("rejoin_waypoint"),
            f"{current_level} ft to {selected_level:g} ft: {reason}; source={source}",
        )
        return {"choice": "CHANGE", "level_ft": selected_level, "source": source}

    def _can_release_holding(self, aircraft):
        hold = self.holding_manager.state_for(aircraft)
        if hold is None:
            return self._holding_release_denial(
                aircraft, None, "Active holding state is missing",
                failed_condition="active_holding_state_missing",
            )
        holding_config = next((item for item in getattr(self, "holding_routes", [])
                               if isinstance(item, dict)
                               and str(item.get("id")) == str(hold.get("holding_route_id"))), {})
        area = str(hold.get("rejoin_waypoint", "")).upper()
        area_capacity = holding_config.get("downstream_capacity")
        if area_capacity is not None:
            try:
                area_capacity = max(1, int(area_capacity))
            except (TypeError, ValueError):
                area_capacity = 6
            occupancy = self._downstream_segment_occupancy(aircraft, area)
            if occupancy >= area_capacity:
                return self._holding_release_denial(
                    aircraft, hold,
                    f"Downstream segment at {area} is at capacity ({occupancy}/{area_capacity})",
                    failed_condition="downstream_segment_capacity_reached",
                    conflict_waypoint=area, downstream_occupancy=occupancy,
                    downstream_capacity=area_capacity,
                )
        priority_callsign = hold.get("priority_callsign")
        protected_merge_point = hold.get("protected_merge_point")
        if priority_callsign and protected_merge_point:
            priority = next((item for item in self.manager.all()
                             if str(item.callsign) == str(priority_callsign)), None)
            priority_cleared = priority is None
            priority_route_id = getattr(priority, "arrival_route_id", None) if priority is not None else None
            priority_index = getattr(priority, "route_index", None) if priority is not None else None
            merge_index = None
            if priority is not None:
                priority_route = self.arrival_routes.get(priority_route_id, {})
                priority_points = priority_route.get("waypoints", []) if isinstance(priority_route, dict) else []
                merge_index = next((index for index, point in enumerate(priority_points)
                                    if str(point.get("name", "")).upper()
                                    == str(protected_merge_point).upper()), None)
                priority_cleared = (
                    merge_index is not None and isinstance(priority_index, int)
                    and priority_index > merge_index
                    and not self.holding_manager.has_active_holding_route(priority)
                )
            if not priority_cleared:
                return self._holding_release_denial(
                    aircraft, hold,
                    f"Waiting for priority aircraft {priority_callsign} to clear {protected_merge_point}",
                    failed_condition="priority_aircraft_not_clear_of_protected_merge",
                    other_aircraft=priority_callsign,
                    conflict_waypoint=protected_merge_point,
                    priority_route_id=priority_route_id,
                    priority_route_index=priority_index,
                    priority_merge_index=merge_index,
                    priority_is_holding=(self.holding_manager.has_active_holding_route(priority)
                                         if priority is not None else None),
                )
            # Clearing the protected merge point is necessary but not
            # sufficient: continue through approach-entry and reservation
            # validation before authorizing hold release.
        route_id = getattr(aircraft, "arrival_route_id", None)
        route_definition = self.arrival_routes.get(route_id, {})
        route_points = route_definition.get("waypoints", [])
        route_names = hold["original_route"]
        fix_name = str(hold["rejoin_waypoint"]).upper()
        fix_index = next((i for i, name in enumerate(route_names) if str(name).upper() == fix_name), None)
        if fix_index is None:
            return self._holding_release_denial(
                aircraft, hold, "Holding fix is not on the permanent route",
                failed_condition="holding_fix_not_on_saved_route", holding_fix=fix_name,
            )

        def cumulative(points):
            values = [0.0]
            for previous, current in zip(points, points[1:]):
                values.append(values[-1] + self._route_segment_length_nm(
                    {"latitude": previous["latitude"], "longitude": previous["longitude"]},
                    {"latitude": current["latitude"], "longitude": current["longitude"]},
                ))
            return values

        by_name = {str(point.get("name", "")).upper(): point for point in route_points if isinstance(point, dict)}
        try:
            held_points = [by_name[str(name).upper()] for name in route_names]
            held_progress = cumulative(held_points)
        except (KeyError, TypeError, ValueError):
            return self._holding_release_denial(
                aircraft, hold, "Permanent route coordinates are incomplete",
                failed_condition="permanent_route_coordinates_incomplete",
                missing_route_waypoints=[name for name in route_names
                                         if str(name).upper() not in by_name],
            )
        own_speed = getattr(aircraft, "target_speed_kts", None) or getattr(aircraft, "speed_kts", 0)
        own_altitude = getattr(aircraft, "altitude_ft", 0)
        if not isinstance(own_speed, (int, float)) or own_speed <= 0:
            return self._holding_release_denial(
                aircraft, hold, "No valid speed for rejoin prediction",
                failed_condition="invalid_rejoin_speed", target_speed_kts=own_speed,
            )

        downstream = []
        for index in range(fix_index + 1, len(route_names)):
            downstream.append((route_names[index], held_points[index],
                               (held_progress[index] - held_progress[fix_index]) * 3600.0 / own_speed))
        traffic = self.manager.all()
        for other in traffic:
            if other is aircraft or getattr(other, "phase", "") not in {"ARRIVAL", "FINAL"}:
                continue
            other_route_id = getattr(other, "arrival_route_id", None)
            other_definition = self.arrival_routes.get(other_route_id)
            if not isinstance(other_definition, dict):
                continue
            other_state = self.holding_manager.state_for(other)
            if (other_state is not None
                    and other_state.get("holding_route_id") == hold.get("holding_route_id")):
                continue
            other_route_points = other_definition.get("waypoints", [])
            try:
                other_progress = self._route_progress_nm(other, other_definition)
            except (AttributeError, KeyError, TypeError, ValueError):
                other_progress = None
            if other_progress is None:
                continue
            other_speed = getattr(other, "target_speed_kts", None) or getattr(other, "speed_kts", 0)
            if not isinstance(other_speed, (int, float)) or other_speed <= 0:
                continue
            try:
                other_cumulative = cumulative(other_route_points)
            except (KeyError, TypeError, ValueError):
                return self._holding_release_denial(
                    aircraft, hold, f"{other.callsign} route coordinates are unavailable",
                    failed_condition="blocking_aircraft_route_coordinates_unavailable",
                    other_aircraft=other.callsign,
                )
            for name, held_point, held_eta in downstream:
                for other_index, other_point in enumerate(other_route_points):
                    same_name = str(other_point.get("name", "")).upper() == str(name).upper()
                    try:
                        same_position = self._route_segment_length_nm(held_point, other_point) <= 0.05
                    except (KeyError, TypeError, ValueError):
                        same_position = False
                    if not (same_name or same_position) or other_cumulative[other_index] < other_progress - 0.1:
                        continue
                    if other_state is not None:
                        if other_state["completed_circuits"] < other_state["requested_circuits"]:
                            continue
                        own_priority = HoldingManager.holding_priority_score(hold)
                        other_priority = HoldingManager.holding_priority_score(other_state)
                        if own_priority >= other_priority:
                            continue
                        return self._holding_release_denial(
                            aircraft, hold,
                            f"{other.callsign} has higher circuit-and-age holding priority and is ready to rejoin the downstream route",
                            failed_condition="higher_priority_holding_aircraft_ready_to_rejoin",
                            other_aircraft=other.callsign, conflict_waypoint=name,
                        )
                    time_gap = abs(held_eta - (other_cumulative[other_index] - other_progress) * 3600.0 / other_speed)
                    other_altitude = getattr(other, "altitude_ft", 0)
                    predicted_gap_nm = time_gap * max(float(own_speed), float(other_speed)) / 3600.0
                    if predicted_gap_nm < self.MIN_MERGE_SEPARATION_NM:
                        return self._holding_release_denial(
                            aircraft, hold, f"{other.callsign} is predicted to merge at {name}",
                            failed_condition="predicted_downstream_merge_spacing",
                            other_aircraft=other.callsign, conflict_waypoint=name,
                            predicted_separation_nm=round(predicted_gap_nm, 2),
                            required_separation_nm=self.MIN_MERGE_SEPARATION_NM,
                        )

        own_eta = self._approach_merge_eta_seconds(
            aircraft, route_definition, held_progress[fix_index], float(own_speed)
        )
        if own_eta is not None:
            for other in traffic:
                if other is aircraft or getattr(other, "phase", "") not in {"ARRIVAL", "FINAL"}:
                    continue
                other_state = self.holding_manager.state_for(other)
                if (other_state is not None
                        and other_state.get("holding_route_id") == hold.get("holding_route_id")):
                    continue
                other_route = self.arrival_routes.get(getattr(other, "arrival_route_id", None))
                other_speed = getattr(other, "target_speed_kts", None) or getattr(other, "speed_kts", 0)
                if not isinstance(other_route, dict) or not isinstance(other_speed, (int, float)) or other_speed <= 0:
                    continue
                other_progress = self._route_progress_nm(other, other_route)
                if other_progress is None:
                    continue
                other_eta = self._approach_merge_eta_seconds(
                    other, other_route, other_progress, float(other_speed)
                )
                if other_eta is None or abs(own_eta - other_eta) * max(float(own_speed), float(other_speed)) / 3600.0 >= self.MIN_MERGE_SEPARATION_NM:
                    continue
                final_approach_fix = (self.approach_ai.approach_points[-1].get("id")
                                      if self.approach_ai.approach_points else "downstream approach")
                return self._holding_release_denial(
                    aircraft, hold,
                    f"{other.callsign} is predicted to converge on the downstream approach at {final_approach_fix}",
                    failed_condition="predicted_downstream_approach_spacing",
                    other_aircraft=other.callsign, conflict_waypoint=final_approach_fix,
                    predicted_separation_nm=round(
                        abs(own_eta - other_eta) * max(float(own_speed), float(other_speed)) / 3600.0, 2
                    ),
                    required_separation_nm=self.MIN_MERGE_SEPARATION_NM,
                )
        handoff = self._can_approach_handoff(aircraft)
        if not handoff.get("safe"):
            return self._holding_release_denial(
                aircraft, hold,
                handoff.get("reason", "Configured approach transition is unavailable"),
                failed_condition="approach_handoff_rejected",
                handoff_details={key: value for key, value in handoff.items() if key != "safe"},
            )
        # The deterministic validator owns the release decision. An AI pending
        # response or preference to continue cannot veto an already safe release.
        return {"safe": True, "reason": "Downstream route clear and required separation available",
                "decision_source": "deterministic_safety_validation",
                "approach_entry_index": handoff["approach_entry_index"],
                "approach_entry_node": handoff["approach_entry_node"]}
        decision_id = ("hold-release", *self._decision_session_scope(), str(aircraft.callsign),
                       str(hold.get("holding_route_id")), str(route_id))
        reservations = tuple(sorted(
            (str(node), str(getattr(owner, "callsign", "")))
            for node, owner in getattr(self, "approach_reservations", {}).items()
        ))
        snapshot = {
            "session_scope": self._decision_session_scope(),
            "callsign": str(aircraft.callsign),
            "arrival_route_id": str(route_id),
            "holding_route_id": str(hold.get("holding_route_id")),
            "holding_level_ft": float(hold.get("target_holding_level_ft") or aircraft.altitude_ft),
            "rejoin_waypoint": str(hold.get("rejoin_waypoint", "")),
            "completed_circuits": int(hold.get("completed_circuits", 0)),
            "route_index": getattr(aircraft, "route_index", None),
            "assigned_node": str(getattr(aircraft, "assigned_node", "")),
            "target_node": str(getattr(aircraft, "target_node", "")),
            "position": (round(float(getattr(aircraft, "lat", 0)), 5),
                         round(float(getattr(aircraft, "lon", 0)), 5)),
            "approach_entry_node": handoff["approach_entry_node"],
            "feasible_approach_entries": tuple(
                item["node"] for item in handoff.get("approach_candidates_considered", [])
                if item.get("eligible")
            ),
            "approach_reservations": reservations,
        }
        nearby = [{
            "callsign": item.callsign, "type": getattr(item, "aircraft_type", None),
            "position": [item.lat, item.lon], "altitude_ft": item.altitude_ft,
            "speed_kts": item.speed_kts, "route_id": getattr(item, "arrival_route_id", None),
            "next_waypoint": getattr(item, "target_node", None),
            "holding": (self.holding_manager.holding_status(item)
                        if callable(getattr(self.holding_manager, "holding_status", None)) else None),
        } for item in traffic if getattr(item, "phase", "") in {"ARRIVAL", "FINAL"}]
        prompt = json.dumps({
            "task": "Choose RELEASE only if this held aircraft should rejoin now; otherwise choose CONTINUE.",
            "aircraft": {"callsign": aircraft.callsign, "type": getattr(aircraft, "aircraft_type", None),
                         "position": [aircraft.lat, aircraft.lon], "altitude_ft": aircraft.altitude_ft,
                         "holding_level_ft": snapshot["holding_level_ft"],
                         "speed_kts": aircraft.speed_kts, "route": hold.get("original_route", []),
                         "rejoin_waypoint": hold.get("rejoin_waypoint"),
                         "rejoin_node": hold.get("rejoin_node"),
                         "circuits_completed": hold.get("completed_circuits"),
                         "target_waypoint": getattr(aircraft, "target_node", None)},
            "validated_safe_release": {"approach_entry_node": handoff["approach_entry_node"],
                                       "approach_entry_index": handoff["approach_entry_index"],
                                       "reason": handoff.get("reason")},
            "currently_feasible_approach_entries": handoff.get("approach_candidates_considered", []),
            "holding_capacity": {"route_id": hold.get("holding_route_id"),
                                 "occupancy": (self.holding_manager.holding_occupancy(hold.get("holding_route_id"))
                                               if callable(getattr(self.holding_manager, "holding_occupancy", None)) else None),
                                 "capacity": holding_config.get("capacity"),
                                 "assigned_level_ft": snapshot["holding_level_ft"]},
            "entry_reservations": [
                {"node": node, "callsign": owner.callsign,
                 "status": getattr(self, "approach_reservation_status", {}).get(node, "active")}
                for node, owner in getattr(self, "approach_reservations", {}).items()
            ],
            "nearby_arrivals": nearby,
            "choice_schema": {"choice": "RELEASE or CONTINUE", "reason": "short rationale"},
        }, separators=(",", ":"))
        choice = mistral_controller.operational_choice(
            decision_id, prompt, {"RELEASE", "CONTINUE"}, snapshot, "RELEASE"
        )
        if choice["status"] == "pending":
            return self._holding_release_denial(
                aircraft, hold, "Waiting for AI hold-release decision",
                failed_condition="ai_release_decision_pending",
                conflict_waypoint=handoff["approach_entry_node"],
            )
        if choice["choice"] == "CONTINUE":
            mistral_controller.clear_operational_decision(decision_id)
            self._release_approach_reservation(aircraft)
            self._record_guidance_event(
                aircraft, "AI HOLD CONTINUED", hold.get("rejoin_waypoint"),
                choice.get("reason", "AI selected another holding circuit"),
            )
            return self._holding_release_denial(
                aircraft, hold, choice.get("reason", "AI selected another holding circuit"),
                failed_condition="ai_selected_continue_holding",
            )
        self._record_guidance_event(
            aircraft, "AI HOLD RELEASE SELECTED", handoff["approach_entry_node"],
            f"{choice.get('reason', '')}; source={choice.get('source')}",
        )
        return {"safe": True, "reason": choice.get("reason", "AI selected safe hold release"),
                "decision_source": choice.get("source"),
                "approach_entry_index": handoff["approach_entry_index"],
                "approach_entry_node": handoff["approach_entry_node"]}

    def _downstream_segment_occupancy(self, releasing_aircraft, area):
        """Count aircraft actually past this area's hold fix on compatible routes."""
        count = 0
        for other in self.manager.all():
            if (other is releasing_aircraft
                    or getattr(other, "phase", "") not in {"ARRIVAL", "FINAL"}
                    or self.holding_manager.has_active_holding_route(other)):
                continue
            route_id = str(getattr(other, "arrival_route_id", ""))
            route = self.arrival_routes.get(route_id)
            if not isinstance(route, dict):
                continue
            names = [str(point.get("name", "")).upper()
                     for point in route.get("waypoints", []) if isinstance(point, dict)]
            if area not in names:
                continue
            cursor = getattr(other, "route_index", None)
            if not isinstance(cursor, int) or isinstance(cursor, bool):
                continue
            # route_index is the next active target for arrival navigation.
            # Count only after the area fix and through this route's approach
            # trigger; aircraft still upstream are not occupying the segment.
            area_index = names.index(area)
            trigger = str(route.get("approach_trigger", "")).upper()
            trigger_index = next((i for i in range(area_index + 1, len(names))
                                  if names[i] == trigger), len(names) - 1)
            if area_index < cursor <= trigger_index or (
                    getattr(other, "phase", "") == "FINAL" and cursor > area_index):
                count += 1
        return count

    def _holding_release_denial(self, aircraft, hold, reason, **details):
        """Log a throttled structured explanation while preserving the denial result."""
        callsign = str(getattr(aircraft, "callsign", "<unknown>"))
        hold_id = (hold.get("holding_route_id") if isinstance(hold, dict) else
                   getattr(aircraft, "holding_route_id", None))
        completed = hold.get("completed_circuits") if isinstance(hold, dict) else None
        requested = hold.get("requested_circuits") if isinstance(hold, dict) else None
        key = (callsign, str(hold_id), str(reason))
        now = time.monotonic()
        last_emitted = getattr(self, "_last_holding_release_diagnostic_at", {})
        previous = last_emitted.get(key)
        if previous is None or now - previous >= 30.0:
            last_emitted[key] = now
            self._last_holding_release_diagnostic_at = last_emitted
            logging.getLogger(__name__).warning(
                "Holding release denied: %s", reason,
                extra={
                    "event": "holding_release_denied",
                    "aircraft_callsign": callsign,
                    "hold_id": hold_id,
                    "circuits_completed": completed,
                    "circuits_requested": requested,
                    "release_denial_reason": reason,
                    "blocking_aircraft": details.get("other_aircraft"),
                    "blocking_condition": details.get("failed_condition"),
                    "blocking_waypoint": details.get("conflict_waypoint"),
                    "release_details": details,
                },
            )
        result_keys = {"other_aircraft", "conflict_waypoint", "predicted_separation_nm"}
        failed_condition = details.get("failed_condition")
        result = {"safe": False, "reason": reason,
                  **{key: value for key, value in details.items() if key in result_keys}}
        if failed_condition == "ai_selected_continue_holding":
            result["decision_source"] = "AI"
        elif failed_condition == "ai_release_decision_pending":
            result["decision_source"] = "AI_PENDING"
        return result

    def _can_approach_handoff(self, aircraft, from_fallback=False):
        with self._approach_allocation_lock:
            return self._evaluate_approach_handoff(aircraft, from_fallback=from_fallback)

    def _has_configured_holding_continuation(self, aircraft, trigger):
        route = self.arrival_routes.get(getattr(aircraft, "arrival_route_id", None))
        if not isinstance(route, dict):
            return False
        points = route.get("waypoints", [])
        trigger = str(trigger).upper()
        if (not points or str(route.get("approach_trigger", "")).upper() != trigger
                or str(points[-1].get("name", "")).upper() != trigger):
            return False
        endpoint = points[-1]
        return any(
            isinstance(point.get("arrival_entry_transition"), dict)
            and point["arrival_entry_transition"].get("type") == "DIRECT_FROM_ARRIVAL_TRIGGER"
            and self._route_segment_length_nm(
                endpoint, {"latitude": point["latitude"], "longitude": point["longitude"]}
            ) <= self.SEQUENCING_WINDOW_NM
            for point in self.approach_ai.approach_points
        )

    def _evaluate_approach_handoff(self, aircraft, from_fallback=False):
        if not hasattr(self, "approach_reservation_status"):
            self.approach_reservation_status = {}
        self._prune_approach_reservations()
        route = self.arrival_routes.get(getattr(aircraft, "arrival_route_id", None))
        if not isinstance(route, dict):
            self._release_approach_reservation(aircraft)
            return {"safe": False, "reason": "Arrival route is unavailable for approach sequencing"}
        own_speed = getattr(aircraft, "target_speed_kts", None) or getattr(aircraft, "speed_kts", 0)
        own_progress = self._route_progress_nm(aircraft, route)
        if own_progress is None or own_speed <= 0:
            self._release_approach_reservation(aircraft)
            return {"safe": False, "reason": "Approach trajectory cannot be predicted"}
        traffic = self.manager.all()

        # Consider each configured approach point, then validate its explicit
        # transition and operational feasibility below. This keeps an absent
        # or unsupported transition visible in diagnostics instead of silently
        # dropping that node from the candidate set.
        points = self.approach_ai.approach_points
        entries = [(index, point) for index, point in enumerate(points)
                   if isinstance(point, dict) and point.get("id")]
        if not entries:
            self._release_approach_reservation(aircraft)
            return {"safe": False, "reason": "No configured arrival-trigger approach transition is available"}

        prior_entry = next((node for node, owner in self.approach_reservations.items()
                            if owner is aircraft), None)
        configured_preferences = route.get("approach_entry_preferences", [])
        if not isinstance(configured_preferences, list):
            configured_preferences = []
        preference_rank = {
            str(node).strip().upper(): rank
            for rank, node in enumerate(configured_preferences)
            if isinstance(node, str) and node.strip()
        }
        candidates = []
        failures = []
        candidate_diagnostics = []
        required_hold_delays = []
        for index, point in entries:
            node = str(point["id"]).upper()
            transition = point.get("arrival_entry_transition")
            if (not isinstance(transition, dict)
                    or transition.get("type") != "DIRECT_FROM_ARRIVAL_TRIGGER"):
                reason = f"{node} has no supported transition from the arrival trigger"
                failures.append(reason)
                candidate_diagnostics.append({"node": node, "eligible": False, "reason": reason})
                continue
            owner = self.approach_reservations.get(node)
            if owner is not None and owner is not aircraft:
                reason = f"{node} reserved for {owner.callsign}"
                failures.append(reason)
                candidate_diagnostics.append({"node": node, "eligible": False, "reason": reason})
                continue
            eta = self._approach_entry_eta_seconds(aircraft, route, own_progress,
                                                   float(own_speed), point,
                                                   from_fallback=from_fallback)
            if eta is None:
                reason = f"{node} trajectory cannot be predicted"
                failures.append(reason)
                candidate_diagnostics.append({"node": node, "eligible": False, "reason": reason})
                continue
            speed = float(own_speed)
            predicted_altitude = float(aircraft.altitude_ft) + float(
                getattr(aircraft, "vertical_speed_fpm", 0) or 0
            ) * eta / 60.0
            target_altitude = float(point.get("altitude_ft", predicted_altitude))
            required_vs = (target_altitude - float(aircraft.altitude_ft)) * 60.0 / max(eta, 1.0)
            if abs(required_vs) > 1500.0:
                reason = f"{node} altitude is not reachable at current readiness"
                failures.append(reason)
                candidate_diagnostics.append({"node": node, "eligible": False, "reason": reason})
                continue

            # Routes must end close enough to join the selected entry through
            # the configured approach geometry.
            route_points = route.get("waypoints", [])
            trigger = str(route.get("approach_trigger", "")).upper()
            if (not route_points
                    or str(route_points[-1].get("name", "")).upper() != trigger):
                reason = f"{node} direct transition does not start at the configured arrival trigger"
                failures.append(reason)
                candidate_diagnostics.append({"node": node, "eligible": False, "reason": reason})
                continue
            endpoint = route_points[-1]
            connector_nm = self._route_segment_length_nm(
                endpoint, {"latitude": point["latitude"], "longitude": point["longitude"]}
            )
            if connector_nm > self.SEQUENCING_WINDOW_NM:
                reason = f"{node} is incompatible with this arrival route"
                failures.append(reason)
                candidate_diagnostics.append({"node": node, "eligible": False, "reason": reason})
                continue

            occupied = None
            for other in traffic:
                if (other is aircraft
                        or getattr(other, "phase", "") not in {"ARRIVAL", "FINAL"}
                        or self._route_segment_length_nm(
                            {"latitude": point["latitude"], "longitude": point["longitude"]},
                            {"latitude": other.lat, "longitude": other.lon},
                        ) >= self.MIN_MERGE_SEPARATION_NM
                        ):
                    continue
                # A nearby aircraft is not an automatic entry conflict if its
                # validated route and ETA show it will clear before this
                # aircraft arrives. The downstream separation checks below
                # remain authoritative. Keep the conservative occupancy
                # rejection only when that traffic cannot be predicted.
                other_route = self.arrival_routes.get(getattr(other, "arrival_route_id", None))
                other_speed = getattr(other, "target_speed_kts", None) or getattr(other, "speed_kts", 0)
                other_progress = (self._route_progress_nm(other, other_route)
                                  if isinstance(other_route, dict)
                                  and isinstance(other_speed, (int, float)) and other_speed > 0
                                  and not self.holding_manager.has_active_holding_route(other)
                                  else None)
                other_etas = (self._approach_point_etas(
                    other, other_route, other_progress, float(other_speed)
                ) if other_progress is not None else {})
                if not set(range(index, len(points))).intersection(other_etas):
                    occupied = other
                    break
            if occupied is not None:
                reason = f"{node} is currently occupied by {occupied.callsign} and downstream ETA cannot be predicted"
                failures.append(reason)
                candidate_diagnostics.append({"node": node, "eligible": False, "reason": reason})
                continue

            minimum_margin = float("inf")
            unsafe_reason = None
            speed_solution = None
            for other in traffic:
                if other is aircraft or getattr(other, "phase", "") not in {"ARRIVAL", "FINAL"}:
                    continue
                if self.holding_manager.has_active_holding_route(other):
                    continue
                other_route = self.arrival_routes.get(getattr(other, "arrival_route_id", None))
                other_speed = getattr(other, "target_speed_kts", None) or getattr(other, "speed_kts", 0)
                if not isinstance(other_route, dict) or not isinstance(other_speed, (int, float)) or other_speed <= 0:
                    continue
                other_progress = self._route_progress_nm(other, other_route)
                if other_progress is None:
                    continue
                other_etas = self._approach_point_etas(other, other_route, other_progress, float(other_speed))
                for downstream_index in set(range(index, len(points))).intersection(other_etas):
                    own_eta = eta + sum(
                        self._route_segment_length_nm(points[j - 1], points[j]) * 3600.0 / speed
                        for j in range(index + 1, downstream_index + 1)
                    )
                    other_eta = other_etas[downstream_index]
                    own_alt = target_altitude + float(
                        getattr(aircraft, "vertical_speed_fpm", 0) or 0
                    ) * (own_eta - eta) / 60.0
                    other_alt = float(other.altitude_ft) + float(
                        getattr(other, "vertical_speed_fpm", 0) or 0
                    ) * other_eta / 60.0
                    gap = abs(own_eta - other_eta) * max(speed, float(other_speed)) / 3600.0
                    minimum_margin = min(minimum_margin, gap - self.MIN_MERGE_SEPARATION_NM)
                    if gap < self.MIN_MERGE_SEPARATION_NM:
                        required_hold_delays.append(max(
                            0.0,
                            other_eta + self.MIN_MERGE_SEPARATION_NM * 3600.0
                            / max(speed, float(other_speed)) - own_eta,
                        ))
                        if own_eta > other_eta:
                            desired_eta = other_eta + self.MIN_MERGE_SEPARATION_NM * 3600.0 / max(
                                speed, float(other_speed)
                            )
                            required_speed = own_eta * speed / max(desired_eta, 1.0)
                            minimum_speed = self._minimum_sequencing_speed(aircraft)
                            minimum_sequencing_target = max(
                                minimum_speed, speed - self.MAX_SEQUENCING_SPEED_DELTA_KTS
                            )
                            if minimum_sequencing_target <= required_speed < speed - 1.0:
                                speed_solution = (required_speed if speed_solution is None
                                                  else min(speed_solution, required_speed))
                                continue
                        unsafe_reason = (
                            f"{other.callsign} is predicted inside {self.MIN_MERGE_SEPARATION_NM:g} NM at "
                            f"{points[downstream_index].get('id', 'approach fix')}"
                        )
                        break
                if unsafe_reason:
                    break
            if unsafe_reason:
                reason = f"{node}: {unsafe_reason}"
                failures.append(reason)
                candidate_diagnostics.append({"node": node, "eligible": False, "reason": reason})
                continue
            if speed_solution is not None:
                adjusted_margin = float("inf")
                for other in traffic:
                    if other is aircraft or getattr(other, "phase", "") not in {"ARRIVAL", "FINAL"}:
                        continue
                    if self.holding_manager.has_active_holding_route(other):
                        continue
                    other_route = self.arrival_routes.get(getattr(other, "arrival_route_id", None))
                    other_speed = getattr(other, "target_speed_kts", None) or getattr(other, "speed_kts", 0)
                    if not isinstance(other_route, dict) or not isinstance(other_speed, (int, float)) or other_speed <= 0:
                        continue
                    other_progress = self._route_progress_nm(other, other_route)
                    if other_progress is None:
                        continue
                    other_etas = self._approach_point_etas(other, other_route, other_progress, float(other_speed))
                    for downstream_index in set(range(index, len(points))).intersection(other_etas):
                        original_own_eta = eta + sum(
                            self._route_segment_length_nm(points[j - 1], points[j]) * 3600.0 / speed
                            for j in range(index + 1, downstream_index + 1)
                        )
                        adjusted_own_eta = original_own_eta * speed / speed_solution
                        own_alt = target_altitude + float(
                            getattr(aircraft, "vertical_speed_fpm", 0) or 0
                        ) * (adjusted_own_eta - eta) / 60.0
                        other_alt = float(other.altitude_ft) + float(
                            getattr(other, "vertical_speed_fpm", 0) or 0
                        ) * other_etas[downstream_index] / 60.0
                        gap = abs(adjusted_own_eta - other_etas[downstream_index]) * max(
                            speed_solution, float(other_speed)
                        ) / 3600.0
                        if gap < self.MIN_MERGE_SEPARATION_NM:
                            unsafe_reason = (
                                f"{other.callsign} remains inside {self.MIN_MERGE_SEPARATION_NM:g} NM at "
                                f"{points[downstream_index].get('id', 'approach fix')} after speed adjustment"
                            )
                            break
                        adjusted_margin = min(adjusted_margin, gap - self.MIN_MERGE_SEPARATION_NM)
                    if unsafe_reason:
                        break
                if unsafe_reason:
                    failures.append(f"{node}: {unsafe_reason}")
                    continue
                minimum_margin = adjusted_margin
            # Route preferences rank already-safe configured entries. They
            # never admit a candidate rejected by the checks above. Within a
            # preference rank, downstream margin, connector length and ETA
            # rank the feasible options. Preserve a safe prior reservation to
            # avoid switching on repeated clearance reassessment.
            rank = preference_rank.get(node, len(preference_rank))
            candidates.append((node == prior_entry, -rank, minimum_margin,
                               -connector_nm, -eta, index, node, speed_solution))
            candidate_diagnostics.append({"node": node, "eligible": True,
                                          "connector_nm": round(connector_nm, 2),
                                          "eta_seconds": round(eta, 1),
                                          "altitude_ft": target_altitude,
                                          "downstream_margin_nm": (None if math.isinf(minimum_margin)
                                                                   else round(minimum_margin, 2))})

        logging.getLogger(__name__).info(
            "Approach candidates evaluated callsign=%s route=%s trigger=%s candidates=%s",
            getattr(aircraft, "callsign", "<unknown>"), getattr(aircraft, "arrival_route_id", None),
            route.get("approach_trigger"), candidate_diagnostics,
        )

        if not candidates:
            trigger_name = str(route.get("approach_trigger", "")).upper()
            compatible_holds = getattr(self.holding_manager, "compatible_holding_options", None)
            holds = compatible_holds(aircraft, trigger_name) if callable(compatible_holds) else []
            hold_choices = [f"HOLD:{item['holding_route_id']}" for item in holds]
            fallback_action = hold_choices[0] if hold_choices else "WAIT"
            resolution_id = ("approach-resolution", *self._decision_session_scope(), str(aircraft.callsign),
                             str(getattr(aircraft, "arrival_route_id", "")), trigger_name)
            resolution_snapshot = {
                "session_scope": self._decision_session_scope(),
                "callsign": str(aircraft.callsign),
                "route_id": str(getattr(aircraft, "arrival_route_id", "")),
                "trigger": trigger_name,
                "phase": str(getattr(aircraft, "phase", "")),
                "route_cursor": getattr(aircraft, "route_index", None),
                "assigned_node": str(getattr(aircraft, "assigned_node", "")),
                "target_node": str(getattr(aircraft, "target_node", "")),
                "navigation_state_version": getattr(aircraft, "navigation_state_version", None),
                "holding_options": tuple(hold_choices),
                "reservations": tuple(sorted(
                    (str(node), str(getattr(owner, "callsign", "")))
                    for node, owner in self.approach_reservations.items() if owner is not aircraft
                )),
                "latitude": float(getattr(aircraft, "lat", 0)),
                "longitude": float(getattr(aircraft, "lon", 0)),
            }
            resolution_prompt = json.dumps({
                "task": "No approach entry passed the deterministic safety checks. Choose one listed compatible hold or WAIT.",
                "aircraft": {"callsign": aircraft.callsign,
                             "type": getattr(aircraft, "aircraft_type", None),
                             "position": [getattr(aircraft, "lat", None), getattr(aircraft, "lon", None)],
                             "altitude_ft": getattr(aircraft, "altitude_ft", None),
                             "speed_kts": getattr(aircraft, "speed_kts", None),
                             "route_id": getattr(aircraft, "arrival_route_id", None),
                             "route": list(getattr(aircraft, "route", []) or []),
                             "next_waypoint": getattr(aircraft, "target_node", None)},
                "approach_candidate_rejections": failures,
                "approach_candidates_considered": candidate_diagnostics,
                "compatible_holds": holds,
                "active_holding_assignments": (self.holding_manager.active_holding_routes()
                                                if callable(getattr(self.holding_manager, "active_holding_routes", None)) else []),
                "available_actions": hold_choices + ["WAIT"],
                "choice_schema": {"choice": "one listed HOLD:<route_id> or WAIT", "reason": "short rationale"},
            }, separators=(",", ":"))
            resolution = (mistral_controller.operational_choice(
                resolution_id, resolution_prompt, hold_choices + ["WAIT"],
                resolution_snapshot, fallback_action,
            ) if getattr(self, "ai_arrival_decisions_enabled", False) else {
                "status": "decided", "choice": fallback_action,
                "source": "deterministic_fallback", "reason": "AI path disabled for this engine instance",
            })
            if resolution["status"] == "pending":
                return {"safe": False, "ai_pending": True,
                        "reason": "Waiting for an AI hold-or-wait decision; no approach entry is safe",
                        "holding_route_id": fallback_action[5:] if fallback_action.startswith("HOLD:") else None,
                        "approach_candidates_considered": candidate_diagnostics}
            if resolution["choice"].startswith("HOLD:"):
                self._record_guidance_event(
                    aircraft, "AI HOLD SELECTED" if resolution.get("source") == "Groq"
                    else "DETERMINISTIC HOLD SELECTED", trigger_name,
                    f"{resolution.get('reason', '')}; hold={resolution['choice'][5:]}; source={resolution.get('source')}",
                )
                return {"safe": False, "ai_action": "HOLD",
                        "holding_route_id": resolution["choice"][5:],
                        "decision_source": resolution.get("source"),
                        "reason": resolution.get("reason", "Holding selected because no approach entry is safe"),
                        "approach_candidates_considered": candidate_diagnostics}
            self._record_guidance_event(
                aircraft, "AI APPROACH WAIT SELECTED" if resolution.get("source") == "Groq"
                else "DETERMINISTIC APPROACH WAIT SELECTED", trigger_name,
                f"{resolution.get('reason', '')}; source={resolution.get('source')}",
            )
            rejection_reason = "; ".join(failures) or "Neither approach entry is safe"
            if not any(isinstance(point.get("arrival_entry_transition"), dict)
                       and point["arrival_entry_transition"].get("type") == "DIRECT_FROM_ARRIVAL_TRIGGER"
                       for point in points if isinstance(point, dict)):
                rejection_reason = f"No configured arrival-trigger approach transition; {rejection_reason}"
            result = {"safe": False,
                      "ai_action": "WAIT",
                      "reason": (resolution.get("reason") if resolution.get("source") == "Groq"
                                 else f"{rejection_reason}; {resolution.get('reason', '')}"),
                      "approach_candidates_considered": candidate_diagnostics}
            if required_hold_delays:
                result["required_delay_seconds"] = max(required_hold_delays)
            return result
        candidates.sort(reverse=True)
        deterministic_candidate = candidates[0]
        safe_entries = [
            {"node": item[6], "index": item[5], "preference_rank": -item[1],
             "predicted_entry_eta_seconds": round(-item[4], 1),
             "downstream_margin_nm": (None if math.isinf(item[2]) else round(item[2], 2)),
             "altitude_ft": float(points[item[5]].get("altitude_ft", 0) or 0)}
            for item in candidates
        ]
        reservation_snapshot = tuple(sorted(
            (str(node).upper(), str(getattr(owner, "callsign", "")))
            for node, owner in self.approach_reservations.items() if owner is not aircraft
        ))
        decision_id = ("approach-entry", *self._decision_session_scope(), str(aircraft.callsign),
                       str(getattr(aircraft, "arrival_route_id", "")),
                       str(route.get("approach_trigger", "")).upper())
        snapshot = {
            "session_scope": self._decision_session_scope(),
            "callsign": str(aircraft.callsign),
            "route_id": str(getattr(aircraft, "arrival_route_id", "")),
            "trigger": str(route.get("approach_trigger", "")).upper(),
            "phase": str(getattr(aircraft, "phase", "")),
            "approach_clearance": bool(getattr(aircraft, "approach_clearance", False)),
            "route_cursor": getattr(aircraft, "route_index", None),
            "assigned_node": str(getattr(aircraft, "assigned_node", "")),
            "target_node": str(getattr(aircraft, "target_node", "")),
            "navigation_state_version": getattr(aircraft, "navigation_state_version", None),
            "safe_nodes": tuple(item["node"] for item in safe_entries),
            "reservations": reservation_snapshot,
            "latitude": float(getattr(aircraft, "lat", 0)),
            "longitude": float(getattr(aircraft, "lon", 0)),
        }
        prompt = json.dumps({
            "task": "Choose one safe, compatible approach entry for this arrival. Select only a listed safe node.",
            "policy": [
                "Honor the route-specific preference rank unless traffic conditions justify another listed safe node.",
                "If APP32 is reserved, consider APP38 when safe and compatible.",
                "If APP38 is assigned to a leading aircraft and APP25 is listed safe for this trailing aircraft, prefer APP25 over APP32.",
                "Do not treat different nodes as proof of separation; the listed candidates already passed the safety checks.",
            ],
            "aircraft": {
                "callsign": aircraft.callsign, "type": getattr(aircraft, "aircraft_type", None),
                "position": {"latitude": aircraft.lat, "longitude": aircraft.lon},
                "altitude_ft": getattr(aircraft, "altitude_ft", None),
                "target_altitude_ft": getattr(aircraft, "target_altitude_ft", None),
                "speed_kts": getattr(aircraft, "speed_kts", None), "route_id": getattr(aircraft, "arrival_route_id", None),
                "route": list(getattr(aircraft, "route", []) or []),
                "route_index": getattr(aircraft, "route_index", None),
                "next_waypoint": getattr(aircraft, "target_node", None),
                "current_entry": prior_entry,
            },
            "arrival_preferences": configured_preferences,
            "entry_candidates_validated_safe": safe_entries,
            "approach_candidates_considered": candidate_diagnostics,
            "existing_entry_reservations": [
                {"node": node, "callsign": owner.callsign,
                 "reservation_status": self.approach_reservation_status.get(node, "active"),
                 "phase": getattr(owner, "phase", None),
                 "approach_index": getattr(owner, "approach_index", None)}
                for node, owner in self.approach_reservations.items()
            ],
            "nearby_arrivals": [
                {"callsign": item.callsign, "position": [item.lat, item.lon],
                 "altitude_ft": item.altitude_ft, "speed_kts": item.speed_kts,
                 "route_id": getattr(item, "arrival_route_id", None),
                 "next_waypoint": getattr(item, "target_node", None),
                 "assigned_entry": getattr(item, "_approach_entry_node", None),
                 "approach_index": getattr(item, "approach_index", None)}
                for item in traffic if item is not aircraft
                and getattr(item, "phase", "") in {"ARRIVAL", "FINAL"}
            ],
            "choice_schema": {"choice": "one listed node ID", "reason": "short rationale"},
        }, separators=(",", ":"))
        ai_choice = (mistral_controller.operational_choice(
            decision_id, prompt, [item["node"] for item in safe_entries], snapshot,
            deterministic_candidate[6],
        ) if getattr(self, "ai_arrival_decisions_enabled", False) else {
            "status": "decided", "choice": deterministic_candidate[6],
            "source": "deterministic_fallback", "reason": "AI path disabled for this engine instance",
        })
        if ai_choice["status"] == "pending":
            provisional_node = deterministic_candidate[6]
            self._release_approach_reservation(aircraft)
            self.approach_reservations[provisional_node] = aircraft
            # The candidate has already passed every deterministic route,
            # altitude, traffic, and separation check. Do not leave the
            # aircraft orbiting its arrival trigger while the optional model
            # preference is still pending; commit this safe deterministic
            # fallback through the normal clearance path.
            self.approach_reservation_status[provisional_node] = "active"
            aircraft._approach_entry_index = deterministic_candidate[5]
            aircraft._approach_entry_node = provisional_node
            self._record_guidance_event(
                aircraft, "APPROACH_CANDIDATE_SELECTED", provisional_node,
                "AI selection pending; committing the highest-ranked deterministic candidate after safety validation",
                decision_source="DETERMINISTIC_PENDING_FALLBACK",
            )
            self._record_guidance_event(
                aircraft, "APPROACH_RESERVATION_GRANTED", provisional_node,
                "Deterministic safety checks passed; reservation committed while AI preference was pending",
                decision_source="DETERMINISTIC_PENDING_FALLBACK",
            )
            return {"safe": True,
                    "reason": "AI preference pending; deterministic safe approach entry committed",
                    "approach_entry_index": deterministic_candidate[5],
                    "approach_entry_node": provisional_node,
                    "decision_source": "DETERMINISTIC_PENDING_FALLBACK",
                    "approach_candidates_considered": candidate_diagnostics}
        selected_candidate = next(
            (item for item in candidates if item[6] == ai_choice["choice"]),
            deterministic_candidate,
        )
        if ai_choice.get("source") == "deterministic_fallback" and prior_entry is not None:
            selected_candidate = next((item for item in candidates if item[6] == prior_entry),
                                      selected_candidate)
        selected_node = selected_candidate[6]
        selected_index = selected_candidate[5]
        preference_score = selected_candidate[1]
        negative_eta = selected_candidate[4]
        speed_solution = selected_candidate[7]
        self._release_approach_reservation(aircraft)
        self.approach_reservations[selected_node] = aircraft
        self.approach_reservation_status[selected_node] = "active"
        eta = -negative_eta
        aircraft._approach_entry_index = selected_index
        aircraft._approach_entry_node = selected_node
        selected_eta = (eta * float(own_speed) / speed_solution
                        if speed_solution is not None else eta)
        decision_reason = ai_choice.get("reason", "Safe route-priority fallback")
        self._record_guidance_event(
            aircraft,
            "APPROACH_CANDIDATE_SELECTED",
            selected_node,
            f"{decision_reason}; source={ai_choice.get('source')}",
            decision_source=ai_choice.get("source"),
        )
        self._record_guidance_event(
            aircraft,
            "APPROACH_RESERVATION_GRANTED",
            selected_node,
            "Deterministic validation passed and entry reservation was committed",
            decision_source=ai_choice.get("source"),
        )
        self._record_guidance_event(
            aircraft,
            "AI APPROACH ENTRY SELECTED" if ai_choice.get("source") == "Groq"
            else "DETERMINISTIC APPROACH ENTRY SELECTED",
            selected_node,
            f"{decision_reason}; source={ai_choice.get('source')}",
        )
        logging.getLogger(__name__).info(
            "Approach entry selected callsign=%s node=%s source=%s safe_candidates=%s",
            getattr(aircraft, "callsign", "<unknown>"), selected_node,
            ai_choice.get("source"), [item["node"] for item in safe_entries],
        )
        return {"safe": True, "reason": f"{selected_node} selected with downstream separation available: {decision_reason}",
                "approach_entry_index": selected_index, "approach_entry_node": selected_node,
                "approach_entry_preference_rank": -preference_score,
                "predicted_entry_eta_seconds": round(selected_eta, 1),
                "decision_source": ai_choice.get("source"),
                "approach_candidates_considered": candidate_diagnostics,
                **({"speed_reduction_kts": round(speed_solution, 1)}
                   if speed_solution is not None else {})}

    def _approach_entry_eta_seconds(self, aircraft, route, progress, speed, point,
                                    from_fallback=False):
        route_points = route.get("waypoints", [])
        if not route_points or speed <= 0:
            return None
        remaining_route = self._active_route_distance_to_trigger_nm(aircraft, route)
        if remaining_route is not None:
            origin = next((item for item in route_points
                           if str(item.get("name", "")).upper()
                           == str(route.get("approach_trigger", "")).upper()), route_points[-1])
        elif from_fallback:
            remaining_route = 0.0
            origin = {"latitude": aircraft.lat, "longitude": aircraft.lon}
        else:
            remaining_route = sum(self._route_segment_length_nm(a, b)
                                  for a, b in zip(route_points, route_points[1:])) - progress
            origin = route_points[-1]
        connector = self._route_segment_length_nm(
            origin, {"latitude": point["latitude"], "longitude": point["longitude"]}
        )
        if remaining_route < -0.1:
            return None
        return max(0.0, remaining_route + connector) * 3600.0 / speed

    def _prune_approach_reservations(self):
        with self._approach_allocation_lock:
            active = {id(item): item for item in self.manager.all()}
            for node, owner in list(self.approach_reservations.items()):
                if id(owner) not in active or active[id(owner)] is not owner:
                    self._release_approach_reservation(owner)
                    continue
                # A hold assignment suspends approach sequencing ownership.
                # Retaining its old entry reservation blocks another arrival
                # even though the held aircraft has not committed that entry.
                if self.holding_manager.has_active_holding_route(owner):
                    self._release_approach_reservation(owner)
                    continue
                entry_index = getattr(owner, "_approach_entry_index", None)
                if (getattr(owner, "phase", "") not in {"ARRIVAL", "FINAL"}
                        or (isinstance(entry_index, int)
                            and isinstance(getattr(owner, "approach_index", None), int)
                            and owner.approach_index > entry_index)):
                    self._release_approach_reservation(owner)

            # Recover ownership from a clearance already handed to ApproachAI
            # if a caller restored aircraft state without the in-memory map.
            # A reservation already owned by another aircraft remains
            # authoritative and is never overwritten here.
            configured_entries = {
                str(point.get("id", "")).upper()
                for point in self.approach_ai.approach_points
                if isinstance(point.get("arrival_entry_transition"), dict)
                and point["arrival_entry_transition"].get("type")
                == "DIRECT_FROM_ARRIVAL_TRIGGER"
            }
            for aircraft in active.values():
                node = str(getattr(aircraft, "_approach_entry_node", "")).upper()
                entry_index = getattr(aircraft, "_approach_entry_index", None)
                if ((node not in configured_entries or not isinstance(entry_index, int))
                        and getattr(aircraft, "phase", "") == "FINAL"
                        and getattr(aircraft, "approach_clearance", False)):
                    active_target = str(getattr(aircraft, "target_node", "")).upper()
                    target_entry = next((
                        (index, str(point.get("id", "")).upper())
                        for index, point in enumerate(self.approach_ai.approach_points)
                        if isinstance(point, dict)
                        and str(point.get("id", "")).upper() == active_target
                        and active_target in configured_entries
                    ), None)
                    if target_entry is not None:
                        entry_index, node = target_entry
                        aircraft._approach_entry_index = entry_index
                        aircraft._approach_entry_node = node
                if (node not in configured_entries
                        or not isinstance(entry_index, int)
                        or getattr(aircraft, "phase", "") not in {"ARRIVAL", "FINAL"}):
                    continue
                if (isinstance(getattr(aircraft, "approach_index", None), int)
                        and aircraft.approach_index > entry_index):
                    continue
                owner = self.approach_reservations.get(node)
                if owner is None or owner is aircraft:
                    self.approach_reservations[node] = aircraft

    def _release_approach_reservation(self, aircraft):
        for node, owner in list(self.approach_reservations.items()):
            if owner is aircraft:
                self.approach_reservations.pop(node, None)
                getattr(self, "approach_reservation_status", {}).pop(node, None)
        for name in ("_approach_entry_index", "_approach_entry_node"):
            if hasattr(aircraft, name):
                delattr(aircraft, name)


    def _record_hold_release(self, aircraft, release):
        safety = release.get("safety", {})
        route_id = aircraft.arrival_route_id
        route = self.arrival_routes.get(route_id, {}).get("waypoints", [])
        rejoin = release.get("rejoin_waypoint")
        rejoin_index = next((i for i, point in enumerate(route)
                             if str(point.get("name", "")).upper() == str(rejoin).upper()), None)
        next_node = route[rejoin_index + 1]["name"] if rejoin_index is not None and rejoin_index + 1 < len(route) else None
        self.ai_decision_log.insert(0, {
            "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
            "callsign": aircraft.callsign, "controller": "Arrival", "decision": "RELEASE HOLD",
            "instruction": "Resume the permanent arrival route", "conflict_waypoint": rejoin,
            "other_aircraft": safety.get("other_aircraft"), "altitude": aircraft.altitude_ft,
            "speed": aircraft.speed_kts, "holding_route_id": release.get("holding_route_id"),
            "hold_circuits": release.get("completed_circuits"), "rejoin_node": next_node,
            "reason": safety.get("reason", "Downstream route clear and required separation available"),
            "decision_source": safety.get("decision_source", "DETERMINISTIC_SAFETY_VALIDATION"),
            "old_state": release.get("old_state"), "new_state": release.get("new_state"),
            "old_route": release.get("old_route"),
            "old_route_index": release.get("old_route_index"),
            "old_target_node": release.get("old_target_node"),
            "active_route": list(getattr(aircraft, "route", []) or []),
            "route_index": getattr(aircraft, "route_index", None),
            "assigned_waypoint": getattr(aircraft, "assigned_node", None),
            "target_waypoint": getattr(aircraft, "target_node", None),
            "clearance_direct_node": getattr(getattr(aircraft, "clearance", None), "direct_node", None),
            "hold_active": release.get("hold_active"),
            "approach_entry_node": release.get("approach_entry_node"),
            "reservation_state": [
                {"node": node, "status": self.approach_reservation_status.get(node, "active")}
                for node, owner in getattr(self, "approach_reservations", {}).items()
                if owner is aircraft
            ],
        })
        del self.ai_decision_log[50:]

    def _restore_shared_waypoint_speeds(self, aircraft_list):

        for aircraft in aircraft_list:
            if hasattr(aircraft, "_sequence_speed_ceiling"):
                del aircraft._sequence_speed_ceiling
            applied_altitude = getattr(aircraft, "_separation_applied_target_altitude", None)
            if applied_altitude is not None:
                if getattr(aircraft, "target_altitude_ft", None) == applied_altitude:
                    original_altitude = getattr(aircraft, "_separation_original_target_altitude", None)
                    if original_altitude is not None:
                        aircraft.assign_altitude(original_altitude)
                del aircraft._separation_applied_target_altitude
                if hasattr(aircraft, "_separation_original_target_altitude"):
                    del aircraft._separation_original_target_altitude
                if getattr(aircraft, "separation_status", None) == "CRITICAL CONFLICT":
                    del aircraft.separation_status

            predictive_target = getattr(aircraft, "_engine_predictive_applied_target_speed", None)
            if predictive_target is not None:
                if getattr(aircraft, "target_speed_kts", None) == predictive_target:
                    aircraft.assign_speed(aircraft._engine_predictive_original_target_speed)
                del aircraft._engine_predictive_applied_target_speed
                del aircraft._engine_predictive_original_target_speed

            applied_target = getattr(
                aircraft,
                "_engine_shared_waypoint_applied_target_speed",
                None
            )
            if applied_target is None:
                continue

            if getattr(aircraft, "target_speed_kts", None) == applied_target:
                aircraft.assign_speed(aircraft._engine_shared_waypoint_original_target_speed)

            del aircraft._engine_shared_waypoint_applied_target_speed
            del aircraft._engine_shared_waypoint_original_target_speed

    def _apply_shared_waypoint_separation(self, aircraft_list):

        shared_waypoint_groups = self.shared_arrival_waypoint_groups
        if not shared_waypoint_groups:
            return

        arrivals = []
        for aircraft in aircraft_list:
            route_id = getattr(aircraft, "arrival_route_id", None)
            if (
                getattr(aircraft, "phase", "") not in ("ARRIVAL", "FINAL")
                or route_id not in self.arrival_routes
                or self.holding_manager.has_active_holding_route(aircraft)
            ):
                continue

            route = self.arrival_routes[route_id]
            if not isinstance(route, dict):
                continue

            try:
                progress = self._route_progress_nm(aircraft, route)
            except (AttributeError, KeyError, TypeError, ValueError):
                continue

            speed = getattr(aircraft, "speed_kts", None)
            target = getattr(aircraft, "target_speed_kts", None)
            if (
                progress is not None
                and speed is not None
                and speed > 0
                and target is not None
                and route.get("waypoints")
            ):
                arrivals.append((aircraft, route_id, route, progress, speed, target))

        if len(arrivals) < 2:
            return

        desired_targets = {}
        for group in shared_waypoint_groups:
            for first_index in range(len(arrivals)):
                first = arrivals[first_index]
                first_occurrences = [
                    occurrence
                    for occurrence in group
                    if occurrence[0] == first[1]
                    and occurrence[2] - first[3] >= -4.5
                ]
                if not first_occurrences:
                    continue

                first_occurrence = min(
                    first_occurrences,
                    key=lambda occurrence: occurrence[2] - first[3]
                )
                first_remaining = first_occurrence[2] - first[3]

                for second_index in range(first_index + 1, len(arrivals)):
                    second = arrivals[second_index]
                    if first[1] == second[1]:
                        continue

                    second_occurrences = [
                        occurrence
                        for occurrence in group
                        if occurrence[0] == second[1]
                        and occurrence[2] - second[3] >= -4.5
                    ]
                    if not second_occurrences:
                        continue

                    second_occurrence = min(
                        second_occurrences,
                        key=lambda occurrence: occurrence[2] - second[3]
                    )
                    second_remaining = second_occurrence[2] - second[3]
                    if max(first_remaining, second_remaining) > self.SEQUENCING_WINDOW_NM:
                        continue

                    if first_remaining <= second_remaining:
                        leader, leader_remaining = first, first_remaining
                        follower, follower_remaining = second, second_remaining
                    else:
                        leader, leader_remaining = second, second_remaining
                        follower, follower_remaining = first, first_remaining

                    if leader_remaining < -4.5 or follower_remaining <= 0:
                        continue

                    gap = follower_remaining - leader_remaining
                    minimum_speed = self._minimum_sequencing_speed(follower[0])
                    if gap >= self.MIN_MERGE_SEPARATION_NM or follower[5] <= minimum_speed:
                        continue

                    adjusted = max(
                        minimum_speed,
                        float(follower[5]) - self.MAX_SEQUENCING_SPEED_DELTA_KTS,
                        leader[4] - (self.MIN_MERGE_SEPARATION_NM - gap) * 12.0
                    )
                    current_target = desired_targets.get(id(follower[0]), follower[5])
                    desired_targets[id(follower[0])] = min(
                        current_target,
                        adjusted
                    )

        for aircraft, _, _, _, _, target in arrivals:
            adjusted = desired_targets.get(id(aircraft), target)
            if adjusted < target:
                if not hasattr(aircraft, "_engine_shared_waypoint_original_target_speed"):
                    aircraft._engine_shared_waypoint_original_target_speed = target
                aircraft.target_speed_kts = max(self._minimum_sequencing_speed(aircraft), adjusted)
                aircraft._sequence_speed_ceiling = aircraft.target_speed_kts
                aircraft._engine_shared_waypoint_applied_target_speed = aircraft.target_speed_kts

    def process_due_departures(self):

        if (getattr(self, "session_mode", "NORMAL") == "TEST"
                or not getattr(self, "normal_generation_allowed", lambda: True)()):
            return []

        active_count = len(self.manager.all())
        departures = self.scheduler.get_due_departures(
            active_aircraft_count=active_count,
            active_capacity=self.traffic_manager.active_wave_capacity,
            current_time=simulation_clock.get_time().timestamp(),
        )

        if not departures:
            self._record_departure_diagnostic(
                getattr(self.scheduler, "last_departure_status", "no_due_aircraft"),
                active_aircraft=active_count,
                active_capacity=min(self.traffic_manager.active_wave_capacity,
                                    getattr(self.scheduler, "MAX_ACTIVE_AIRCRAFT", active_count)),
            )

        accepted = []
        for aircraft_data in departures:

            callsign = aircraft_data["callsign"]

            print(
                f"DEPARTURE DUE: "
                f"{callsign} | "
                f"{aircraft_data['airline']} | "
                f"VABB -> {aircraft_data['destination']}"
            )

            if any(a.callsign == callsign for a in self.manager.all()):
                continue
            flight_plan = aircraft_data.get("flight_plan") or {}
            assigned_route = aircraft_data.get("assigned_route") or {}
            route = self._departure_route_for(
                aircraft_data.get("destination"), flight_plan=flight_plan,
                assigned_route=assigned_route,
            )
            if route is None:
                print(f"DEPARTURE ROUTE UNAVAILABLE: {callsign} -> {aircraft_data['destination']}")
                self._record_departure_diagnostic(
                    "missing_or_incompatible_sid", callsign=callsign,
                    destination=aircraft_data["destination"],
                    aircraft_type=aircraft_data["aircraft_type"],
                )
                continue
            if not route.get("waypoints"):
                self._record_departure_diagnostic("empty_sid_route", callsign=callsign,
                                                  route_id=route.get("route_id"))
                continue
            entry = self.departure_queue.add(aircraft_data, route)
            if entry is None:
                continue
            assigned_airway = (assigned_route.get("airway_id")
                               or flight_plan.get("airway_id"))
            entry["airway_id"] = (
                str(assigned_airway).upper() if assigned_airway else
                self._departure_airway_for(route, aircraft_data.get("destination"))
            )
            assigned_sequence = (assigned_route.get("waypoints")
                                 or flight_plan.get("waypoints"))
            if isinstance(assigned_sequence, list) and assigned_sequence:
                entry["flight_plan_waypoints"] = list(assigned_sequence)
            if (entry["airway_id"] is None and entry.get("flight_plan_waypoints")
                    and len(entry["flight_plan_waypoints"]) > len(route["waypoints"])):
                self._record_departure_diagnostic(
                    "assigned_airway_unavailable", callsign=callsign,
                    route_id=route["route_id"],
                    sid_exit=route["waypoints"][-1].get("name"),
                    destination=aircraft_data.get("destination"),
                )
            self.scheduler.db.mark_departing(callsign)
            accepted.append(entry)
            self._record_departure_diagnostic(
                "departure_queued", callsign=callsign, route_id=route["route_id"],
                aircraft_type=aircraft_data["aircraft_type"],
            )
            print(f"DEPARTURE QUEUED: {callsign} route {route['route_id']}")
        return accepted

    def add_manual_departure(self, aircraft_type, route_id, callsign=None):
        if getattr(self, "session_mode", "NORMAL") != "TEST":
            raise ValueError("Manual departures are only available in TEST sessions")
        if len(self.departure_queue.entries()) >= self.TEST_DEPARTURE_QUEUE_CAPACITY:
            raise ValueError("Test departure queue is full")
        if aircraft_type not in AIRCRAFT_PERFORMANCE:
            raise ValueError("Unknown aircraft type")
        route = self.departure_routes.get(str(route_id))
        if not isinstance(route, dict) or not route.get("waypoints"):
            raise ValueError("Unknown or invalid departure route")
        if str(route.get("runway", self.runway.ident)).upper() != str(self.runway.ident).upper():
            raise ValueError("Departure route is not compatible with the active runway")
        if callsign is None:
            self._departure_call_sequence += 1
            callsign = f"TSTDEP{self._departure_call_sequence:04d}"
        callsign = str(callsign).strip().upper()
        if any(item.callsign == callsign for item in self.manager.all()):
            raise ValueError("Callsign is already active")
        entry = self.departure_queue.add({"callsign": callsign,
                                          "aircraft_type": aircraft_type,
                                          "destination": "VABB"}, route, "MANUAL")
        if entry is None:
            raise ValueError("Callsign is already queued")
        print(f"DEPARTURE QUEUED: {callsign} route {route['route_id']} source=MANUAL")
        return entry

    def _test_departure_batch_size(self):
        sample = self._test_departure_rng.random()
        if sample < 0.28:
            return 0
        if sample < 0.76:
            return self._test_departure_rng.randint(1, 3)
        if sample < 0.96:
            return self._test_departure_rng.randint(4, 7)
        return self._test_departure_rng.randint(8, 12)

    def _next_test_departure_callsign(self):
        active = {str(item.callsign).upper() for item in self.manager.all()}
        queued = {str(item["callsign"]).upper()
                  for item in self.departure_queue.entries()}
        pending = {str(item["callsign"]).upper()
                   for item in self._test_departure_pending}
        while True:
            self._test_departure_sequence += 1
            callsign = f"TSTAUTO{self._test_departure_sequence:05d}"
            if callsign not in active | queued | pending:
                return callsign

    def _new_test_departure_request(self):
        destinations = self.departure_destination_map or {}
        route_options = [
            (destination, self.departure_routes.get(route_id))
            for destination, route_id in destinations.items()
        ]
        route_options = [(destination, route) for destination, route in route_options
                         if isinstance(route, dict) and route.get("waypoints")
                         and str(route.get("runway", self.runway.ident)).upper()
                         == str(self.runway.ident).upper()]
        if not route_options:
            self._record_departure_diagnostic("test_departure_generation_unavailable")
            return None
        destination, route = self._test_departure_rng.choice(route_options)
        aircraft_type = self._test_departure_rng.choice(tuple(AIRCRAFT_PERFORMANCE))
        return {"callsign": self._next_test_departure_callsign(),
                "aircraft_type": aircraft_type, "destination": destination,
                "route_id": route["route_id"]}

    def _admit_test_departures(self):
        while (self._test_departure_pending
               and len(self.departure_queue.entries()) < self.TEST_DEPARTURE_QUEUE_CAPACITY):
            request = self._test_departure_pending[0]
            callsign = str(request["callsign"]).upper()
            active = {str(item.callsign).upper() for item in self.manager.all()}
            queued = {str(item["callsign"]).upper()
                      for item in self.departure_queue.entries()}
            if callsign in active or callsign in queued:
                request["callsign"] = self._next_test_departure_callsign()
            route = self.departure_routes.get(request["route_id"])
            if not isinstance(route, dict) or not route.get("waypoints"):
                # Route data is static for a session; retain the request if it
                # cannot currently be admitted rather than losing it.
                return
            entry = self.departure_queue.add(request, route, source="TEST_AUTO")
            if entry is None:
                request["callsign"] = self._next_test_departure_callsign()
                continue
            self._test_departure_pending.pop(0)
            self._record_departure_diagnostic(
                "test_departure_queued", callsign=entry["callsign"],
                route_id=route["route_id"],
            )

    def _process_test_departure_generation(self, dt):
        if (getattr(self, "session_mode", "NORMAL") != "TEST"
                or not getattr(self, "_test_departure_generation_enabled", False)):
            return
        self._admit_test_departures()
        if self._test_departure_pending:
            return
        elapsed = max(0.0, float(dt))
        self._test_departure_generation_elapsed += elapsed
        if self._test_departure_generation_elapsed < self._test_departure_next_interval:
            return
        self._test_departure_generation_elapsed = 0.0
        minimum, maximum = self._test_departure_interval_range
        self._test_departure_next_interval = self._test_departure_rng.uniform(minimum, maximum)
        for _ in range(self._test_departure_batch_size()):
            request = self._new_test_departure_request()
            if request is not None:
                self._test_departure_pending.append(request)
        self._admit_test_departures()

    def stop_test_departure_generation(self):
        self._test_departure_generation_enabled = False
        self._test_departure_pending.clear()
        self._test_departure_generation_elapsed = 0.0

    def remove_test_departure(self, callsign):
        if getattr(self, "session_mode", "NORMAL") != "TEST":
            raise ValueError("Test session is not active")
        entry = next((item for item in self.departure_queue.entries()
                      if item["callsign"] == str(callsign).upper()), None)
        if entry is None:
            return False
        was_first = self.departure_queue.first() is entry
        removed = self.departure_queue.remove(entry["callsign"])
        aircraft = removed.get("aircraft") if removed else None
        if aircraft is not None:
            self._cancel_tower_departure_handoff(aircraft)
            self.manager.remove(aircraft)
            self.runway_manager.release(aircraft.callsign, self.runway.ident)
        if was_first:
            self._departure_stage_delay = 0.0
        return True

    def _stage_next_departure(self):
        entry = self.departure_queue.first()
        if entry is None or entry.get("aircraft") is not None:
            return
        route = self.departure_routes.get(entry["route_id"])
        if not route or not route.get("waypoints"):
            self.departure_queue.remove(entry["callsign"])
            logging.getLogger(__name__).error("Departure queue entry removed: invalid route %s",
                                              entry["route_id"])
            return
        profile = match_departure_profile(route, entry["aircraft_type"], self.departure_profiles)
        initial = profile[0] if profile else None
        aircraft = spawn_aircraft(entry["callsign"], entry["aircraft_type"],
                                   self.departure_h10["lat"], self.departure_h10["lon"])
        aircraft.phase = "DEPARTURE"
        aircraft.altitude_ft = float(initial.get("alt_ft") if initial and initial.get("alt_ft") is not None else 20)
        aircraft.target_altitude_ft = aircraft.altitude_ft
        aircraft.speed_kts = 0.0
        aircraft.target_speed_kts = 0.0
        aircraft.on_ground = True
        aircraft.state = "HOLDING_AT_H10"
        aircraft.destination = entry.get("destination") or "VABB"
        planned_waypoints = entry.get("flight_plan_waypoints")
        names = [point.get("name", point.get("fix")) if isinstance(point, dict)
                 else str(point) for point in planned_waypoints or []]
        names = [str(name).strip().upper() if isinstance(name, str) else name
                 for name in names]
        sid_names = [point["name"] for point in route["waypoints"]]
        sid_names = [str(name).strip().upper() for name in sid_names]
        if names and names[:len(sid_names)] != sid_names:
            self._record_departure_diagnostic(
                "flight_plan_sid_mismatch", callsign=entry["callsign"],
                route_id=route["route_id"],
            )
            self.departure_queue.remove(entry["callsign"])
            return
        if not names:
            names = list(sid_names)
        if any(not isinstance(name, str) or name not in self.graph.nodes for name in names):
            missing = next((name for name in names
                            if not isinstance(name, str) or name not in self.graph.nodes), None)
            self._record_departure_diagnostic(
                "missing_departure_waypoint", callsign=entry["callsign"],
                route_id=route["route_id"], waypoint=missing,
            )
            self.departure_queue.remove(entry["callsign"])
            return
        aircraft.assign_route(names)
        aircraft.departure_waypoints = route["waypoints"]
        aircraft.departure_route_id = route["route_id"]
        aircraft.assigned_airway_id = (entry.get("airway_id") or
                                        self._departure_airway_for(
                                            route, entry.get("destination")
                                        ))
        aircraft.flight_plan_cruise_altitude_ft = entry.get("flight_plan_cruise_altitude_ft")
        aircraft.departure_profile = profile
        aircraft.flight_number = entry.get("flight_number")
        aircraft.airline = entry.get("airline")
        aircraft.departure_profile_available = profile is not None
        aircraft.departure_queue_entry_id = entry["entry_id"]
        aircraft.departure_queue_state = "HOLDING_AT_H10"
        aircraft.controller = "Tower"
        aircraft.state = "HOLDING_AT_H10"
        aircraft.on_ground = True
        aircraft.lat = float(self.departure_h10["lat"])
        aircraft.lon = float(self.departure_h10["lon"])
        aircraft.assigned_node = None
        aircraft.target_node = None
        aircraft.assign_speed(0)
        aircraft.departure_queue_state = "HOLDING_AT_H10"
        entry["state"] = "HOLDING_AT_H10"
        entry["taxi_clearance_issued"] = True
        atc_orchestrator.ensure_owner(aircraft, "TOWER")
        if getattr(self, "session_mode", "NORMAL") == "TEST":
            aircraft.test_session_id = self.session_id
            aircraft.test_spawned = True
        entry["aircraft"] = aircraft
        entry["state"] = "HOLDING_AT_H10"
        self.manager.add(aircraft)
        atc_orchestrator.ensure_owner(aircraft, "TOWER")
        logging.getLogger(__name__).info("Departure %s staged at H10", aircraft.callsign)

    def _process_departure_queue(self, dt):
        if getattr(self, "departure_queue", None) is None:
            return
        self._departure_stage_delay = max(0.0, getattr(self, "_departure_stage_delay", 0.0)
                                          - max(0.0, float(dt)))
        entry = self.departure_queue.first()
        if entry is None:
            return
        if entry.get("aircraft") is None:
            if self._departure_stage_delay <= 0:
                self._stage_next_departure()
            return
        aircraft = entry["aircraft"]
        if entry["state"] in {"TAXI_TO_HOLD", "HOLDING_AT_H10", "LINE_UP_AUTHORIZED", "AWAITING_TAKEOFF_CLEARANCE"}:
            self._process_tower_departure(entry, aircraft, dt)
            return
        if entry["state"] == "TAKEOFF_AUTHORIZED":
            if (self.runway_manager.owner != aircraft.callsign
                    or not self._tower_takeoff_safe(aircraft)):
                print(f"TOWER CLEARANCE REVOKED: {aircraft.callsign}; runway ownership changed")
                self.instructions.issue(aircraft, "Tower", f"Takeoff clearance revoked runway {self.runway.ident}, runway ownership changed.")
                entry["state"] = "HOLDING_AT_H10"
                aircraft.state = "HOLDING_AT_H10"
                aircraft.departure_queue_state = "HOLDING_AT_H10"
                entry["takeoff_at"] = None
                return
            takeoff_at = entry.get("takeoff_at")
            if takeoff_at is None:
                # An authorized entry without a scheduled takeoff time is not
                # currently counting down. Leave it queued until scheduled.
                return
            entry["takeoff_at"] = float(takeoff_at) - max(0.0, float(dt))
            if entry["takeoff_at"] <= 0:
                if not self.runway_manager.acquire(aircraft.callsign, "DEPARTURE"):
                    entry["state"] = "HOLDING_AT_H10"
                    entry["takeoff_at"] = None
                    aircraft.state = "HOLDING_AT_H10"
                    aircraft.departure_queue_state = "HOLDING_AT_H10"
                    print(f"TOWER CLEARANCE REVOKED: {aircraft.callsign}; runway unavailable")
                    self.instructions.issue(aircraft, "Tower", f"Takeoff clearance revoked runway {self.runway.ident}, runway unavailable.")
                    return
                entry["state"] = "TAKEOFF_ROLL"
                aircraft.state = "TAKEOFF_ROLL"
                aircraft.departure_queue_state = "TAKEOFF_ROLL"
                aircraft.tower_departure_handoff_remaining_s = None
                aircraft.target_node = None
                aircraft.tower_waiting_at_n1_910 = False
                profile = getattr(aircraft, "departure_profile", None)
                aircraft.assign_speed(float(profile[0].get("ias_kt") or 150)
                                      if profile else 150.0)
                print(f"TAKEOFF ROLL: {aircraft.callsign}")

    def _process_tower_departure(self, entry, aircraft, dt):
        """Advance a queued departure by taxi to H10 and validated line-up/takeoff."""
        hold_id = self.taxi_holding_points.get("H10")
        hold_node = self.taxi_graph.nodes.get(hold_id) if self.taxi_graph and hold_id is not None else None
        if entry["state"] == "TAXI_TO_HOLD":
            if hold_node is None:
                entry["last_wait_reason"] = "configured H10 taxi node unavailable"
                aircraft.assign_speed(0)
                return
            target = {"lat": float(hold_node.latitude), "lon": float(hold_node.longitude)}
            if self._distance_nm_between({"lat": aircraft.lat, "lon": aircraft.lon}, target) <= 0.015:
                aircraft.assign_speed(0)
                aircraft.state = "HOLDING_AT_H10"
                aircraft.departure_queue_state = "HOLDING_AT_H10"
                entry["state"] = "HOLDING_AT_H10"
                self.runway_manager.release(aircraft.callsign, self.runway.ident)
                if getattr(self, "session_mode", "NORMAL") != "TEST":
                    self.tower_line_up(aircraft.callsign)
                return
            if not entry.get("taxi_clearance_issued"):
                start = self._nearest_taxi_node(aircraft.lat, aircraft.lon)
                if (start is None or self._distance_nm_between(
                        {"lat": aircraft.lat, "lon": aircraft.lon},
                        {"lat": self.taxi_graph.nodes[start].latitude,
                         "lon": self.taxi_graph.nodes[start].longitude}) > 0.015):
                    entry["last_wait_reason"] = "no taxi edge starts at the aircraft's physical position"
                    aircraft.assign_speed(0)
                    return
                route = self._tower_taxi_route(aircraft, "H10")
                if len(route) < 2:
                    entry["last_wait_reason"] = "no verified connected route to configured H10"
                    aircraft.assign_speed(0)
                    return
                aircraft.taxi_route = route
                aircraft.taxi_index = 0
                entry["taxi_clearance_issued"] = True
                taxiway = "N1" if "N1" in self.taxiway_names else "assigned taxi route"
                self.instructions.issue(aircraft, "Tower", f"Taxi via {taxiway} to holding point H10, hold short runway 27.")
            route = list(getattr(aircraft, "taxi_route", []) or [])
            index = max(0, int(getattr(aircraft, "taxi_index", 0)))
            if len(route) < 2 or index + 1 >= len(route):
                aircraft.assign_speed(0)
                return
            target_node = self.taxi_graph.nodes.get(route[index + 1])
            if target_node is None:
                aircraft.assign_speed(0)
                return
            distance = self._distance_nm_between({"lat": aircraft.lat, "lon": aircraft.lon},
                                                 {"lat": target_node.latitude, "lon": target_node.longitude})
            if distance <= 0.015:
                aircraft.lat, aircraft.lon = float(target_node.latitude), float(target_node.longitude)
                aircraft.taxi_index = index + 1
                aircraft.assigned_node = route[aircraft.taxi_index]
                if aircraft.taxi_index >= len(route) - 1:
                    aircraft.assign_speed(0)
                    aircraft.state = "HOLDING_AT_H10"
                    aircraft.departure_queue_state = "HOLDING_AT_H10"
                    entry["state"] = "HOLDING_AT_H10"
                    return
                index = aircraft.taxi_index
                target_node = self.taxi_graph.nodes.get(route[index + 1])
                if target_node is None:
                    aircraft.assign_speed(0)
                    return
            dx = float(target_node.latitude) - aircraft.lat
            dy = (float(target_node.longitude) - aircraft.lon) * math.cos(math.radians(aircraft.lat))
            aircraft.assign_heading(math.degrees(math.atan2(dy, dx)) % 360)
            aircraft.assign_speed(8)
            aircraft.state = "TAXI"
            aircraft.phase = "GROUND"
            aircraft.on_ground = True
            return

        if entry["state"] == "HOLDING_AT_H10":
            # Keep stopped until a tower operator issues line-up clearance.
            aircraft.assign_speed(0)
            return

        if entry["state"] == "LINE_UP_AUTHORIZED":
            connector = getattr(aircraft, "tower_departure_connector", None)
            if connector:
                self._advance_tower_departure_connector(entry, aircraft, connector)
                return
            route = list(getattr(aircraft, "taxi_route", []) or [])
            index = max(0, int(getattr(aircraft, "taxi_index", 0)))
            if len(route) < 2 or index >= len(route) - 1:
                return
            target_node = self.taxi_graph.nodes.get(route[index + 1])
            if target_node is None:
                return
            distance = self._distance_nm_between({"lat": aircraft.lat, "lon": aircraft.lon},
                                                 {"lat": target_node.latitude, "lon": target_node.longitude})
            if distance <= 0.015:
                aircraft.lat, aircraft.lon = float(target_node.latitude), float(target_node.longitude)
                aircraft.taxi_index = index + 1
                aircraft.assigned_node = route[aircraft.taxi_index]
                if aircraft.taxi_index >= len(route) - 1:
                    aircraft.assign_speed(0)
                    aircraft.state = "LINE_UP"
                    entry["state"] = "AWAITING_TAKEOFF_CLEARANCE"
                    aircraft.departure_queue_state = entry["state"]
                    return
                index = aircraft.taxi_index
                target_node = self.taxi_graph.nodes.get(route[index + 1])
                if target_node is None:
                    aircraft.assign_speed(0)
                    return
            dx = float(target_node.latitude) - aircraft.lat
            dy = (float(target_node.longitude) - aircraft.lon) * math.cos(math.radians(aircraft.lat))
            aircraft.assign_heading(math.degrees(math.atan2(dy, dx)) % 360)
            aircraft.assign_speed(8)
            aircraft.state = "TAXI_TO_RUNWAY"
            aircraft.phase = "GROUND"
            aircraft.on_ground = True
            return

        if entry["state"] == "AWAITING_TAKEOFF_CLEARANCE":
            aircraft.assign_speed(0)
            return

    def _advance_tower_departure_connector(self, entry, aircraft, connector):
        """Move only along verified N1 geometry; stop at its unconnected endpoint."""
        geometry = connector.get("geometry", [])
        index = max(0, int(getattr(aircraft, "tower_departure_connector_index", 0)))
        if not connector.get("enabled") or len(geometry) < 2:
            entry["last_wait_reason"] = "verified N1 connector geometry unavailable"
            aircraft.assign_speed(0)
            return
        if index >= len(geometry):
            entry["last_wait_reason"] = (
                "no verified operational geometry connects source node 910 to RWY27"
            )
            aircraft.assign_speed(0)
            aircraft.state = "LINE_UP"
            aircraft.departure_queue_state = "AWAITING_TAKEOFF_CLEARANCE"
            aircraft.tower_waiting_at_n1_910 = True
            if 910 in (connector.get("source_nodes") or []):
                aircraft.assigned_node = 910
            entry["state"] = "AWAITING_TAKEOFF_CLEARANCE"
            return

        lon, lat = geometry[index]
        target = {"lat": float(lat), "lon": float(lon)}
        distance = self._distance_nm_between(
            {"lat": aircraft.lat, "lon": aircraft.lon}, target)
        if distance <= 0.005:
            aircraft.lat, aircraft.lon = target["lat"], target["lon"]
            index += 1
            aircraft.tower_departure_connector_index = index
            if index >= len(geometry):
                entry["last_wait_reason"] = (
                    "no verified operational geometry connects source node 910 to RWY27"
                )
                aircraft.assign_speed(0)
                aircraft.state = "LINE_UP"
                aircraft.departure_queue_state = "AWAITING_TAKEOFF_CLEARANCE"
                aircraft.tower_waiting_at_n1_910 = True
                if 910 in (connector.get("source_nodes") or []):
                    aircraft.assigned_node = 910
                entry["state"] = "AWAITING_TAKEOFF_CLEARANCE"
                return
            lon, lat = geometry[index]
            target = {"lat": float(lat), "lon": float(lon)}
        dx = target["lat"] - aircraft.lat
        dy = (target["lon"] - aircraft.lon) * math.cos(math.radians(aircraft.lat))
        aircraft.assign_heading(math.degrees(math.atan2(dy, dx)) % 360)
        aircraft.assign_speed(8)
        aircraft.state = "TAXI_TO_RUNWAY"
        aircraft.phase = "GROUND"
        aircraft.on_ground = True
    def _tower_takeoff_safe(self, aircraft):
        """Deterministic last-moment runway occupancy and traffic validation."""
        from app.simulation.tower_runway_prediction import departure_availability

        if self.runway_manager.owner not in (None, aircraft.callsign):
            return False
        if aircraft.state not in {"LINE_UP", "LINE_UP_AUTHORIZED",
                                   "AWAITING_TAKEOFF_CLEARANCE", "TAKEOFF_AUTHORIZED"}:
            return False
        return departure_availability(self, aircraft)["available"]

    def tower_line_up(self, callsign):
        from app.simulation.tower_runway_prediction import departure_availability

        entry = self.departure_queue.first()
        aircraft = entry.get("aircraft") if entry else None
        if not aircraft or entry.get("callsign") != str(callsign).upper():
            return False, "aircraft is not the active departure"
        if entry.get("state") != "HOLDING_AT_H10" or aircraft.state != "HOLDING_AT_H10":
            return False, "aircraft is not stopped at H10"
        if self.runway_manager.owner is not None:
            return False, "runway is occupied"
        if not departure_availability(self, aircraft)["available"]:
            return False, "predicted arrival separation is insufficient"
        if self._distance_nm_between(
                {"lat": aircraft.lat, "lon": aircraft.lon}, self.departure_h10) > 0.015:
            return False, "aircraft is not physically at configured H10"
        runway_node = self.taxi_graph.nodes.get(910) if self.taxi_graph else None
        if runway_node is None:
            return False, "verified runway-entry node 910 unavailable"
        aircraft.lat, aircraft.lon = float(runway_node.latitude), float(runway_node.longitude)
        aircraft.assigned_node = 910
        aircraft.target_node = None
        aircraft.route_index = -1
        aircraft.taxi_route = [910]
        aircraft.taxi_index = 0
        aircraft.tower_departure_connector = None
        aircraft.tower_departure_connector_index = 0
        aircraft.tower_waiting_at_n1_910 = False
        aircraft.assigned_runway = self.runway.ident
        aircraft.clearance.runway = self.runway.ident
        aircraft.clearance.direct_node = None
        aircraft.phase = "GROUND"
        aircraft.on_ground = True
        aircraft.assign_speed(0)
        entry["state"] = "AWAITING_TAKEOFF_CLEARANCE"
        aircraft.departure_queue_state = entry["state"]
        aircraft.state = "LINE_UP"
        self.instructions.issue(aircraft, "Tower", "Line up and wait runway 27.")
        return True, "line-up clearance issued"

    def tower_taxi_clearance(self, callsign, destination="H10"):
        aircraft = next((item for item in self.manager.all()
                         if item.callsign.upper() == str(callsign).upper()), None)
        if aircraft is None or not getattr(aircraft, "on_ground", False):
            return False, "aircraft is not on the ground"
        if self.runway_manager.owner == aircraft.callsign:
            return False, "aircraft still occupies the runway"
        target = str(destination).upper()
        if target not in self.taxi_holding_points:
            return False, "unknown configured holding point"
        route = self._tower_taxi_route(aircraft, target)
        if len(route) < 2:
            return False, "no configured taxi route from the aircraft position"
        start_node = self.taxi_graph.nodes.get(route[0])
        if start_node is None or self._distance_nm_between(
                {"lat": aircraft.lat, "lon": aircraft.lon},
                {"lat": start_node.latitude, "lon": start_node.longitude}) > 0.015:
            return False, "taxi graph does not meet the aircraft's physical position"
        aircraft.taxi_route = route
        aircraft.taxi_index = 0
        aircraft.assigned_node = route[0]
        aircraft.target_node = route[1]
        aircraft.phase = "GROUND"
        aircraft.state = "TAXI"
        aircraft.controller = "Tower"
        aircraft.assign_speed(8)
        if getattr(aircraft, "departure_queue_entry_id", None):
            entry = next((item for item in self.departure_queue.entries()
                          if item.get("callsign") == aircraft.callsign), None)
            if entry:
                entry["state"] = "TAXI_TO_HOLD"
                entry["taxi_clearance_issued"] = True
                aircraft.departure_queue_state = "TAXI_TO_HOLD"
        atc_orchestrator.ensure_owner(aircraft, "TOWER")
        self.instructions.issue(aircraft, "Tower", f"Taxi via assigned airport route to holding point {target}.")
        return True, "taxi clearance issued"

    def tower_takeoff_clearance(self, callsign):
        entry = self.departure_queue.first()
        aircraft = entry.get("aircraft") if entry else None
        if not aircraft or entry.get("callsign") != str(callsign).upper():
            return False, "aircraft is not the active departure"
        if entry.get("state") != "AWAITING_TAKEOFF_CLEARANCE" or aircraft.state not in {
                "LINE_UP", "LINE_UP_AUTHORIZED"}:
            return False, "aircraft is not lined up and stopped"
        if not self._tower_takeoff_safe(aircraft):
            return False, "runway occupancy or traffic check failed"
        runway_node = self.taxi_graph.nodes.get(910) if self.taxi_graph else None
        if runway_node is None or getattr(aircraft, "assigned_node", None) != 910 or self._distance_nm_between(
                {"lat": aircraft.lat, "lon": aircraft.lon},
                {"lat": runway_node.latitude, "lon": runway_node.longitude}) > 0.015:
            return False, "aircraft is not physically at verified runway-entry node 910"
        if not self.runway_manager.authorize(aircraft.callsign):
            return False, "runway is occupied"
        entry["state"] = "TAKEOFF_AUTHORIZED"
        entry["takeoff_at"] = None
        aircraft.state = "TAKEOFF_AUTHORIZED"
        aircraft.departure_queue_state = entry["state"]
        self.instructions.issue(aircraft, "Tower", f"Cleared for takeoff runway 27, SID {entry['route_name']}.")
        # Complete the SID and controller transition before the simulation's
        # next normal aircraft update can advance takeoff physics.
        aircraft.phase = "DEPARTURE"
        aircraft.tower_departure_handoff_remaining_s = 0.0
        profile = getattr(aircraft, "departure_profile", None)
        aircraft.assign_speed(float(profile[0].get("ias_kt") or 150)
                              if profile else 150.0)
        self._advance_tower_departure_handoffs([aircraft], 0)
        entry["state"] = "DEPARTURE_ROUTE_ACTIVE"
        return True, "takeoff clearance issued"

    def _complete_departure_takeoff(self, aircraft):
        if getattr(aircraft, "departure_queue_state", None) not in {
                "TAKEOFF_ROLL", "TAKEOFF_AUTHORIZED", "DEPARTURE_ROUTE_ACTIVE"}:
            return
        self._cancel_tower_departure_handoff(aircraft)
        aircraft.departure_queue_state = "DEPARTED"
        self.departure_queue.remove(aircraft.callsign)
        self._departure_stage_delay = self.DEPARTURE_STAGING_DELAY_SECONDS

    @staticmethod
    def _cancel_tower_departure_handoff(aircraft):
        aircraft.tower_departure_handoff_remaining_s = None

    def _advance_tower_departure_handoffs(self, aircraft_list, dt):
        """Transfer a cleared departure directly from node 910 to its assigned SID."""
        elapsed = max(0.0, float(dt))
        active_ids = {id(aircraft) for aircraft in self.manager.all()}
        for aircraft in aircraft_list:
            remaining = getattr(aircraft, "tower_departure_handoff_remaining_s", None)
            if remaining is None:
                continue
            if id(aircraft) not in active_ids or aircraft.phase != "DEPARTURE":
                self._cancel_tower_departure_handoff(aircraft)
                continue
            remaining = max(0.0, float(remaining) - elapsed)
            aircraft.tower_departure_handoff_remaining_s = remaining
            if remaining > 1e-9:
                continue
            route_id = getattr(aircraft, "departure_route_id", None)
            sid_route = (self.departure_routes.get(str(route_id))
                         or self.departure_routes.get(route_id))
            sid = list((sid_route or {}).get("waypoints", []) or [])
            sid_names = [str(point.get("name", "")).strip().upper()
                         for point in sid if isinstance(point, dict)]
            if (not sid or len(sid_names) != len(sid)
                    or any(not name for name in sid_names)):
                logging.getLogger(__name__).error(
                    "Departure %s cannot hand off: assigned SID route %s is unavailable or invalid",
                    aircraft.callsign, route_id,
                )
                continue
            # Reinitialize guidance with the aircraft's actual assigned SID,
            # then make node 910 the captured origin so the first SID fix is
            # the active target. Keep physical position and ground state intact.
            aircraft.assign_route(sid_names)
            aircraft.departure_waypoints = sid
            aircraft.departure_route_id = sid_route.get("route_id", route_id)
            aircraft.route_index = -1
            aircraft.assigned_node = 910
            aircraft.target_node = sid_names[0]
            aircraft.clearance.direct_node = sid_names[0]
            aircraft._guidance_previous_position = None
            aircraft._guidance_previous_target = None
            first_fix = sid[0]
            altitude = (first_fix or {}).get("altitude", {})
            feet = altitude.get("feet")
            if feet is not None:
                feet = float(feet)
                constraint_type = altitude.get("type")
                current_target = float(getattr(aircraft, "target_altitude_ft", 0) or 0)
                if constraint_type == "AT_OR_ABOVE":
                    aircraft.assign_altitude(max(current_target, feet))
                elif constraint_type == "AT_OR_BELOW":
                    aircraft.assign_altitude(min(current_target, feet) if current_target > 0 else feet)
                elif constraint_type in {"AT", "EXACTLY"}:
                    aircraft.assign_altitude(feet)
            speed = (first_fix or {}).get("speed", {})
            if speed.get("type") == "MAX" and speed.get("knots") is not None:
                aircraft.assign_speed(min(float(aircraft.target_speed_kts),
                                          float(speed["knots"])))
            elif speed.get("type") == "AT" and speed.get("knots") is not None:
                aircraft.assign_speed(float(speed["knots"]))
            if self.runway_manager.owner == aircraft.callsign:
                self.runway_manager.release(aircraft.callsign, self.runway.ident)
            elif self.runway_manager.owner is not None:
                logging.getLogger(__name__).error(
                    "Departure %s reached SID handoff while runway owner is %s",
                    aircraft.callsign, self.runway_manager.owner,
                )
            aircraft.departure_queue_state = "DEPARTURE_ROUTE_ACTIVE"
            aircraft.state = "DEPARTURE_ROUTE_ACTIVE"
            aircraft.phase = "DEPARTURE"

            current_owner = atc_orchestrator.owner(aircraft)
            if current_owner == "TOWER":
                handoff = atc_orchestrator.handoff(
                    aircraft, "DEPARTURE", "takeoff clearance; direct SID transition",
                    traffic_context=[{"callsign": item.callsign, "phase": item.phase,
                                      "state": item.state} for item in self.manager.all()
                                     if item is not aircraft])
                if not handoff.get("accepted"):
                    logging.getLogger(__name__).error("Departure handoff rejected for %s: %s",
                                                      aircraft.callsign, handoff.get("reason"))
                    continue
            elif current_owner != "DEPARTURE":
                # This is an active Tower departure; repair a stale registry
                # owner so the inspector, controller registry, and radio agree.
                atc_orchestrator.release(aircraft)
                atc_orchestrator.ensure_owner(aircraft, "DEPARTURE")
                logging.getLogger(__name__).warning(
                    "Reconciled stale ATC owner during departure handoff for %s",
                    aircraft.callsign,
                )
            aircraft.controller = "Departure"
            aircraft.atc_owner = "DEPARTURE"
            from app.simulation.atc_communication import atc_communication
            aircraft.communication_frequency = "DEPARTURE"
            if not getattr(aircraft, "tower_departure_handoff_transmitted", False):
                atc_communication.record_handoff(aircraft, "TOWER", "DEPARTURE")
                aircraft.tower_departure_handoff_transmitted = True
            aircraft.tower_departure_handoff_completed = True
            self._cancel_tower_departure_handoff(aircraft)

    def _tower_taxi_route(self, aircraft, destination):
        if self.taxi_graph is None:
            return []
        from app.airport.routing.astar import AStar
        start = self._nearest_taxi_node(aircraft.lat, aircraft.lon)
        if destination == "H10":
            goal = self.taxi_holding_points.get("H10")
        else:
            goal = 910 if 910 in self.taxi_graph.nodes else None
            if goal is None:
                return []
        if start is None or goal is None:
            return []
        route = AStar(self.taxi_graph).search(start, goal)
        if len(route) < 2:
            return []
        endpoint = self.taxi_graph.nodes.get(route[-1])
        if endpoint is None or (destination != "H10" and route[-1] != 910):
            return []
        return route

    def _nearest_taxi_node(self, lat, lon):
        if self.taxi_graph is None or not self.taxi_graph.nodes:
            return None
        return min(self.taxi_graph.nodes.values(), key=lambda node: self._distance_nm_between(
            {"lat": lat, "lon": lon}, {"lat": node.latitude, "lon": node.longitude})).id

    def _command_vertical_rate_to_fix(self, aircraft, fix, *, fit_climb_speed=False):
        remaining_nm = self._distance_nm_between(
            {"lat": aircraft.lat, "lon": aircraft.lon}, fix
        )
        difference_ft = aircraft.target_altitude_ft - aircraft.altitude_ft
        if fit_climb_speed and difference_ft > 0:
            climb_limit = max(CLIMB_RATE_FPM, getattr(aircraft, "departure_max_climb_rate_fpm", 0))
            minutes = difference_ft / climb_limit
            aircraft.assign_speed(min(aircraft.target_speed_kts, 60 * remaining_nm / minutes))
        aircraft.target_vertical_speed_fpm = (
            difference_ft * aircraft.speed_kts / (60 * max(remaining_nm, 0.01))
        )

    def _handle_departure_route_end(self, aircraft):
        """Transition a SID completion onto its assigned verified airway."""
        if getattr(aircraft, "departure_route_complete", False):
            return
        sid = self.departure_routes.get(getattr(aircraft, "departure_route_id", None), {})
        airway_id = getattr(aircraft, "assigned_airway_id", None)
        if not airway_id:
            airway_id = self._departure_airway_for(sid, getattr(aircraft, "destination", None))
            aircraft.assigned_airway_id = airway_id
        airway = self.navigable_airways.get(str(airway_id).upper()) if airway_id else None
        sid_endpoint = sid.get("waypoints", [{}])[-1] if sid.get("waypoints") else {}
        sid_fix = str(sid_endpoint.get("name", "")).upper()
        if sid_fix == "SAKUN" and aircraft.assigned_node != sid_fix:
            return
        candidate = self._departure_airway_sequence(sid, airway) if airway else None
        has_sid_route = bool(getattr(aircraft, "route", None))
        if candidate and has_sid_route:
            sid_names = [point["name"] for point in sid.get("waypoints", [])]
            existing = list(aircraft.route)
            if existing[:len(sid_names)] == sid_names:
                tail = existing[len(sid_names):]
                candidate_names = [point["name"] for point in candidate]
                if tail:
                    if (tail[0] != candidate_names[0]
                            or tail != candidate_names[1:1 + len(tail)]):
                        candidate = None
                    else:
                        candidate = candidate[:len(tail) + 1]
        if getattr(aircraft, "assigned_airway_id", None) and airway is None:
            self._record_departure_diagnostic(
                "invalid_assigned_airway", callsign=aircraft.callsign,
                route_id=getattr(aircraft, "departure_route_id", None),
                airway=airway_id,
            )
            return
        if (airway is not None and getattr(aircraft, "route", None)
                and len(aircraft.route) > len(sid.get("waypoints", []))
                and candidate is None):
            tail = aircraft.route[len(sid.get("waypoints", [])):]
            reason = ("disconnected_airway_entry" if tail and
                      str(tail[0]).upper() != sid_fix else "invalid_airway_sequence")
            self._record_departure_diagnostic(
                reason, callsign=aircraft.callsign,
                route_id=getattr(aircraft, "departure_route_id", None),
                airway=airway_id, sid_exit=sid_fix,
            )
            return
        if (airway is None and getattr(aircraft, "route", None)
                and len(aircraft.route) > len(sid.get("waypoints", []))):
            self._record_departure_diagnostic(
                "disconnected_airway_entry", callsign=aircraft.callsign,
                route_id=getattr(aircraft, "departure_route_id", None),
                airway=airway_id, sid_exit=sid_fix,
            )
            return
        if candidate and len(candidate) >= 2:
            names = [point["name"] for point in candidate]
            existing_names = list(getattr(aircraft, "route", []))
            sid_names = [point["name"] for point in sid.get("waypoints", [])]
            assigned_tail = existing_names[len(sid_names):]
            if assigned_tail:
                names = [names[0], *assigned_tail]
            if has_sid_route:
                aircraft.route = (aircraft.route[:len(sid.get("waypoints", []))]
                                  + names[1:])
                aircraft.route_index = len(sid.get("waypoints", [])) - 1
            else:
                aircraft.route = names
                aircraft.route_index = 0
            aircraft.assigned_node = names[0]
            aircraft.target_node = names[1]
            aircraft.clearance.direct_node = names[1]
            aircraft.departure_airway_id = airway["airway"]
            aircraft.departure_airway_endpoint = candidate[-1]["name"]
            aircraft.departure_airway_complete = False
            aircraft.departure_route_complete = True
            aircraft.phase = "DEPARTURE"
            aircraft.controller = "Departure"
            aircraft.clearance.direct_node = aircraft.target_node
            aircraft.assign_heading(self.guidance.navigator.heading_to_node(
                aircraft, aircraft.target_node
            ))
            performance = get_aircraft_performance(aircraft.aircraft_type)
            aircraft.target_vertical_speed_fpm = None
            altitude = None
            ceiling = performance.get("max_cruise_altitude_ft", 39000)
            for source, level in (
                ("existing_clearance", getattr(aircraft.clearance, "cruise_altitude_ft", None)),
                ("flight_plan", getattr(aircraft, "flight_plan_cruise_altitude_ft", None)),
                ("existing_cruise_level", getattr(aircraft, "cruise_altitude_ft", None)),
            ):
                if type(level) in (int, float) and math.isfinite(level) and 0 < level <= ceiling:
                    altitude = level
                    break
            if altitude is None and "cruise_altitude_ft" in performance:
                altitude = self._cruise_flight_level(performance, aircraft.target_heading_deg)
                source = "performance_and_heading"
            if altitude is not None:
                aircraft.cruise_clearance_source = source
                aircraft.clearance.cruise_altitude_ft = altitude
                aircraft.cruise_altitude_ft = altitude
                aircraft.assign_altitude(altitude)
                message = f"Maintain {altitude:g} feet for cruise."
                if sid_fix == "SAKUN":
                    aircraft.departure_intercept_fix = aircraft.target_node
                    self._command_vertical_rate_to_fix(aircraft, candidate[1])
                if "cruise_mach" in performance:
                    aircraft.cruise_mach = performance["cruise_mach"]
                    aircraft.cruise_tas_kts = mach_to_true_airspeed(aircraft.cruise_mach, altitude)
                    aircraft.assign_speed(aircraft.cruise_tas_kts)
                    message += f" Maintain Mach {aircraft.cruise_mach:g}."
                self.instructions.issue(aircraft, "Departure", message)
            else:
                aircraft.cruise_clearance_source = "cruise_profile_unavailable"
                self._record_departure_diagnostic("cruise_profile_unavailable", callsign=aircraft.callsign)
            logging.getLogger(__name__).info(
                "Departure %s transitioned from SID %s to airway %s at %s",
                aircraft.callsign, getattr(aircraft, "departure_route_id", None),
                airway["airway"], sid_fix,
            )
            return
        self._record_departure_diagnostic(
            "sid_airway_handoff_waiting", callsign=aircraft.callsign,
            airway=airway_id, sid_exit=sid_fix,
        )
        logging.getLogger(__name__).warning(
            "Departure %s reached SID end without a valid outbound airway continuation; "
            "connectivity unavailable airway=%s sid_exit=%s",
            aircraft.callsign, airway_id, sid_fix,
        )

    def _departure_airway_sequence(self, route, airway):
        """Return the airway continuation from the SID exit in its flown direction."""
        sid_points = route.get("waypoints", []) if isinstance(route, dict) else []
        airway_points = airway.get("waypoints", []) if isinstance(airway, dict) else []
        if len(sid_points) < 2 or len(airway_points) < 2:
            return None
        endpoint, previous = sid_points[-1], sid_points[-2]
        fix = str(endpoint.get("name", "")).upper()
        inbound = heading_between(
            float(previous["latitude"]), float(previous["longitude"]),
            float(endpoint["latitude"]), float(endpoint["longitude"]),
        )
        options = []
        for points in (airway_points, list(reversed(airway_points))):
            index = next((i for i, point in enumerate(points)
                          if str(point.get("name", "")).upper() == fix), None)
            if index is None or index + 1 >= len(points):
                continue
            next_point = points[index + 1]
            heading = heading_between(
                float(endpoint["latitude"]), float(endpoint["longitude"]),
                float(next_point["lat"]), float(next_point["lon"]),
            )
            difference = abs((heading - inbound + 180) % 360 - 180)
            options.append((difference, points[index:]))
        if not options:
            return None
        difference, sequence = min(options, key=lambda option: option[0])
        if difference > self.MAX_DEPARTURE_AIRWAY_TURN_DEG:
            return None
        # The airway's published order defines its direction. The graph is
        # undirected for unrelated navigation, so validate this ordered leg
        # sequence explicitly rather than traversing the graph.
        return sequence

    def _finish_departure_airway(self, aircraft):
        """Remove a departure only after its assigned airway endpoint is reached."""
        if getattr(aircraft, "departure_airway_complete", False):
            return
        aircraft.departure_airway_complete = True
        airway = self.navigable_airways.get(
            str(getattr(aircraft, "departure_airway_id", "")), {}
        )
        endpoint = (getattr(aircraft, "departure_airway_endpoint", None)
                    or (airway.get("waypoints", [{}])[-1].get("name") if airway else None))
        if not endpoint or str(aircraft.assigned_node).upper() != str(endpoint).upper():
            logging.getLogger(__name__).error(
                "Departure %s has invalid airway completion state airway=%s fix=%s",
                aircraft.callsign, getattr(aircraft, "departure_airway_id", None),
                aircraft.assigned_node,
            )
            aircraft.departure_airway_complete = False
            return
        self.manager.remove(aircraft)
        self.scheduler.aircraft_completed(aircraft.callsign)
        logging.getLogger(__name__).info(
            "Departure %s completed airway %s at %s",
            aircraft.callsign, airway["airway"], endpoint,
        )

    def _record_departure_diagnostic(self, status, **details):
        if not hasattr(self, "departure_diagnostics"):
            self.departure_diagnostics = []
        self.departure_diagnostics.insert(0, {
            "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
            "status": str(status), **details,
        })
        del self.departure_diagnostics[50:]

    def _departure_route_for(self, destination, flight_plan=None, assigned_route=None):
        routes = list(self.departure_routes.values())
        if not routes:
            return None
        flight_plan = flight_plan if isinstance(flight_plan, dict) else {}
        assigned_route = assigned_route if isinstance(assigned_route, dict) else {}
        route_id = (assigned_route.get("sid_id") or assigned_route.get("route_id")
                    or flight_plan.get("sid_id") or flight_plan.get("route_id"))
        if route_id is not None:
            route = self.departure_routes.get(str(route_id))
            if (not isinstance(route, dict) or not route.get("waypoints")
                    or str(route.get("runway", getattr(self.runway, "ident", ""))).upper()
                    != str(getattr(self.runway, "ident", "27")).upper()):
                return None
            return route
        destination = str(destination or "").upper()
        mapped_route_id = getattr(self, "departure_destination_map", {}).get(destination)
        if mapped_route_id:
            route = self.departure_routes.get(str(mapped_route_id))
            if (isinstance(route, dict) and route.get("waypoints")
                    and str(route.get("runway", getattr(self.runway, "ident", ""))).upper()
                    == str(getattr(self.runway, "ident", "27")).upper()):
                return route
            logging.getLogger(__name__).error(
                "Departure destination map references unavailable route destination=%s route=%s",
                destination, mapped_route_id,
            )
            return None
        matching = [r for r in routes if destination in r.get("name", "").upper()
                    or destination == r["waypoints"][-1]["name"].upper()]
        if matching:
            return min(matching, key=lambda route: route["route_id"])
        return None

    @staticmethod
    def _load_destination_airports():
        path = Path(__file__).resolve().parents[1] / "data" / "airports.csv"
        try:
            with path.open(encoding="utf-8-sig", newline="") as file:
                return {
                    str(row.get("iata_code", "")).strip().upper():
                    (float(row["latitude_deg"]), float(row["longitude_deg"]))
                    for row in csv.DictReader(file)
                    if row.get("iata_code") and row.get("latitude_deg") and row.get("longitude_deg")
                }
        except (OSError, ValueError, KeyError, csv.Error):
            return {}

    def _departure_airway_for(self, route, destination):
        """Choose a verified ordered airway continuation aligned with the SID track."""
        sid_points = route.get("waypoints", []) if isinstance(route, dict) else []
        if len(sid_points) < 2:
            logging.getLogger(__name__).warning(
                "Departure airway unavailable route=%s: SID has no inbound leg",
                getattr(route, "get", lambda *_: None)("route_id"),
            )
            return None
        endpoint = sid_points[-1]
        previous = sid_points[-2]
        fix = str(endpoint.get("name", "")).upper()
        try:
            inbound_track = heading_between(
                float(previous["latitude"]), float(previous["longitude"]),
                float(endpoint["latitude"]), float(endpoint["longitude"]),
            )
        except (KeyError, TypeError, ValueError):
            logging.getLogger(__name__).warning(
                "Departure airway unavailable route=%s exit=%s: SID inbound track is unavailable",
                route.get("route_id"), fix,
            )
            return None
        destination_position = getattr(self, "destination_airports", {}).get(
            str(destination or "").upper()
        )
        choices = []
        rejected = []
        for airway_id, airway in getattr(self, "navigable_airways", {}).items():
            sequence = self._departure_airway_sequence(route, airway)
            if not sequence:
                points = airway.get("waypoints", [])
                index = next((i for i, point in enumerate(points)
                              if str(point.get("name", "")).upper() == fix), None)
                if index is None or index + 1 >= len(points):
                    continue
                next_point = points[index + 1]
                airway_heading = heading_between(
                    float(endpoint["latitude"]), float(endpoint["longitude"]),
                    float(next_point["lat"]), float(next_point["lon"]),
                )
                continuity_difference = abs((airway_heading - inbound_track + 180) % 360 - 180)
                rejected.append((airway_id, next_point["name"], continuity_difference))
                continue
            next_point = sequence[1]
            airway_heading = heading_between(
                float(endpoint["latitude"]), float(endpoint["longitude"]),
                float(next_point["lat"]), float(next_point["lon"]),
            )
            continuity_difference = abs((airway_heading - inbound_track + 180) % 360 - 180)
            if continuity_difference > self.MAX_DEPARTURE_AIRWAY_TURN_DEG:
                continue
            destination_difference = 0.0
            if destination_position is not None:
                destination_heading = heading_between(
                    endpoint["latitude"], endpoint["longitude"], *destination_position
                )
                destination_difference = abs(
                    (airway_heading - destination_heading + 180) % 360 - 180
                )
            choices.append((continuity_difference, destination_difference, airway_id))
        if not choices:
            logging.getLogger(__name__).warning(
                "Departure airway connectivity unavailable route=%s exit=%s inbound_track=%.1f "
                "destination=%s rejected_continuations=%s",
                route.get("route_id"), fix, inbound_track, destination,
                rejected,
            )
            return None
        _, _, airway_id = min(choices, key=lambda choice: (choice[0], choice[1], choice[2]))
        return airway_id

    def update(
        self,
        dt=1.0
    ):

        self.spawn_due_arrivals(dt)

        self.process_due_departures()
        self._process_test_departure_generation(dt)
        self._process_departure_queue(dt)
        self._process_cruise_spawns(dt)

        traffic = self.manager.all()
        runway_manager = getattr(self, "runway_manager", None)
        reserved_owner = getattr(runway_manager, "owner", None)
        if (runway_manager is not None and runway_manager.state == "ARRIVAL_RESERVED" and reserved_owner
                and not any(item.callsign == reserved_owner
                            and (getattr(item, "phase", "") == "FINAL"
                                 or getattr(item, "approach_complete", False))
                            for item in traffic)):
            runway_manager.release(reserved_owner, self.runway.ident)
        for aircraft in traffic:
            if (getattr(aircraft, "phase", "") == "FINAL"
                    or getattr(aircraft, "approach_complete", False)):
                if self.runway_manager.owner == aircraft.callsign:
                    if self.runway_manager.state == "ARRIVAL_OCCUPIED":
                        continue
                    from app.simulation.tower_runway_prediction import arrival_reservation_required
                    if arrival_reservation_required(self, aircraft):
                        continue
                    self.runway_manager.release(aircraft.callsign, self.runway.ident)
                current_owner = self.runway_manager.owner
                # Keep a prediction-based reservation only when it protects a
                # queued departure or the arrival has reached APP03.
                from app.simulation.tower_runway_prediction import arrival_reservation_required
                if not arrival_reservation_required(self, aircraft):
                    continue
                if current_owner and self.runway_manager.owner_type == "DEPARTURE":
                    entry = self.departure_queue.first()
                    if entry and entry["callsign"] == current_owner and entry["state"] == "TAKEOFF_AUTHORIZED":
                        self.runway_manager.release(current_owner, self.runway.ident)
                        entry["state"] = "HOLDING_AT_H10"
                        entry["takeoff_at"] = None
                        entry["aircraft"].state = "HOLDING_AT_H10"
                        entry["aircraft"].departure_queue_state = "HOLDING_AT_H10"
                        print(f"TOWER CLEARANCE REVOKED: {current_owner}; arrival has runway priority")
                        self.instructions.issue(entry["aircraft"], "Tower", f"Takeoff clearance revoked runway {self.runway.ident}, arrival has runway priority.")
                        current_owner = None
                if current_owner is None:
                    self.runway_manager.acquire(aircraft.callsign, "ARRIVAL")
        prune_holds = getattr(getattr(self, "holding_manager", None), "prune_inactive_holds", None)
        if callable(prune_holds):
            prune_holds(traffic)
        self._restore_shared_waypoint_speeds(traffic)
        self._apply_shared_waypoint_separation(traffic)
        self._enforce_predictive_separation(traffic)
        self._detect_shared_waypoint_conflicts(traffic)
        apply_arrival_separation(traffic, self.graph)
        self._record_route_following_actions(traffic)

        for aircraft in traffic:
            try:
                if aircraft.phase == "CRUISE":
                    self._advance_cruise_aircraft(aircraft, dt)
                    continue

                if getattr(aircraft, "phase", "") == "GROUND" and getattr(aircraft, "state", "") == "TAXI":
                    if getattr(aircraft, "target_node", None):
                        target = self.graph.nodes.get(str(aircraft.target_node))
                        if target:
                            distance = self._distance_nm_between(
                                {"lat": aircraft.lat, "lon": aircraft.lon}, target)
                            if distance <= 0.015:
                                aircraft.lat, aircraft.lon = float(target["lat"]), float(target["lon"])
                                aircraft.assigned_node = aircraft.target_node
                                aircraft.target_node = None
                                aircraft.taxi_index = int(getattr(aircraft, "taxi_index", 0)) + 1
                                route = list(getattr(aircraft, "taxi_route", []) or [])
                                if aircraft.taxi_index < len(route):
                                    aircraft.target_node = route[aircraft.taxi_index]
                                else:
                                    aircraft.assign_speed(0)
                                    aircraft.state = "HOLDING_AT_H10"
                                    aircraft.departure_queue_state = "HOLDING_AT_H10"
                                    entry = self.departure_queue.first()
                                    if entry and entry.get("aircraft") is aircraft:
                                        entry["state"] = "HOLDING_AT_H10"
                            else:
                                aircraft.assign_heading(self.guidance.navigator.heading_to_node(
                                    aircraft, str(aircraft.target_node)))
                                aircraft.assign_speed(8)
                    else:
                        aircraft.assign_speed(0)
                    continue

                if getattr(aircraft, "phase", "") == "GROUND":
                    continue

                if aircraft.phase == "DEPARTURE":
                    departure_queue_state = getattr(aircraft, "departure_queue_state", None)
                    if departure_queue_state in {"TAXI_TO_HOLD", "HOLDING_AT_H10",
                                                  "LINE_UP_AUTHORIZED", "AWAITING_TAKEOFF_CLEARANCE",
                                                  "TAKEOFF_AUTHORIZED", "QUEUED"}:
                        continue
                    if departure_queue_state == "TAKEOFF_ROLL":
                        if self.runway_manager.owner != aircraft.callsign:
                            self._cancel_tower_departure_handoff(aircraft)
                            aircraft.assign_speed(0)
                            continue
                        self.guidance.update(aircraft, dt)
                        continue
                    self.guidance.update(aircraft, dt)
                    if (aircraft.phase != "DEPARTURE" or aircraft.state == "HOLDING"
                            or self.holding_manager.has_active_holding_route(aircraft)):
                        continue
                    intercept = getattr(aircraft, "departure_intercept_fix", None)
                    if intercept and aircraft.assigned_node == intercept:
                        aircraft.departure_intercept_fix = None
                        aircraft.target_vertical_speed_fpm = None
                    elif intercept and aircraft.target_node == intercept:
                        self._command_vertical_rate_to_fix(aircraft, self.graph.get_node(intercept))
                    if aircraft.target_node is None:
                        if getattr(aircraft, "departure_airway_id", None):
                            self._finish_departure_airway(aircraft)
                        else:
                            self._handle_departure_route_end(aircraft)
                        continue
                    if getattr(aircraft, "departure_airway_id", None):
                        continue
                    self._validate_departure_fix_constraints(aircraft)
                    if getattr(aircraft, "on_ground", False):
                        if aircraft.speed_kts >= 140.0:
                            aircraft.state = "CLIMB"
                            self._complete_departure_takeoff(aircraft)
                        else:
                            aircraft.assign_speed(
                                float((aircraft.departure_profile or [{}])[0].get("ias_kt") or 150)
                                if getattr(aircraft, "departure_profile_available", False)
                                else 150.0
                            )
                            continue
                    profile = getattr(aircraft, "departure_profile", None)
                    row = next((item for item in profile or []
                                if str(item.get("waypoint", "")).upper()
                                == str(aircraft.target_node).upper()), None)
                    if row is not None:
                        altitude = row.get("alt_ft")
                        if altitude is None and row.get("pub_alt_constraint"):
                            published = row["pub_alt_constraint"]
                            if published["operator"] in {"=", "@"}:
                                altitude = published["value"]
                        if isinstance(altitude, (int, float)):
                            constraint = row.get("pub_alt_constraint")
                            if constraint and constraint.get("unit") in {"ft", "feet"}:
                                required = float(constraint["value"])
                                operator = constraint.get("operator")
                                if operator in {"<=", "<"}:
                                    altitude = min(float(altitude), required)
                                elif operator in {">=", ">"}:
                                    altitude = max(float(altitude), required)
                                elif operator in {"=", "@"}:
                                    altitude = required
                            constraints = [item.get("pub_alt_constraint") for item in profile
                                           if item.get("waypoint") == "RWY27"]
                            departure_minimum = next((item["value"] for item in constraints
                                                      if item and item.get("operator") in {">=", ">"}
                                                      and item.get("unit") in {"ft", "feet"}), None)
                            if (str(row.get("waypoint")).upper() == "BB154"
                                    and departure_minimum is not None):
                                aircraft.departure_climbout_minimum_ft = departure_minimum
                            aircraft.assign_altitude(altitude)
                        target_speed = row.get("gs_kt")
                        if isinstance(target_speed, (int, float)) and target_speed > 0:
                            target_altitude = getattr(
                                aircraft, "target_altitude_ft", aircraft.altitude_ft
                            )
                            indicated_speed = row.get("ias_kt")
                            if isinstance(indicated_speed, (int, float)) and indicated_speed > 0:
                                aircraft.departure_target_ias_kts = float(indicated_speed)
                                target_speed = min(
                                    float(target_speed),
                                    indicated_to_true_airspeed(indicated_speed, target_altitude),
                                )
                            aircraft.assign_speed(float(target_speed))
                        speed_limit = departure_speed_limit_gs(
                            row.get("pub_speed_constraint"),
                            getattr(aircraft, "target_altitude_ft", aircraft.altitude_ft),
                        )
                        if speed_limit is not None:
                            aircraft.assign_speed(min(float(aircraft.target_speed_kts), speed_limit))
                        vertical_speed = row.get("vs_fpm")
                        if not isinstance(vertical_speed, (int, float)):
                            climb_gradient = row.get("climb_ft_per_nm")
                            if isinstance(climb_gradient, (int, float)):
                                vertical_speed = float(climb_gradient) * max(
                                    float(getattr(aircraft, "speed_kts", 0)), 0.0
                                ) / 60.0
                        if isinstance(vertical_speed, (int, float)):
                            aircraft.target_vertical_speed_fpm = float(vertical_speed)
                            aircraft.departure_max_climb_rate_fpm = max(
                                1500.0, abs(float(vertical_speed))
                            )
                        if ((aircraft.departure_route_id == "001" or (aircraft.departure_route_id == "004"
                                and aircraft.target_node == "NM562")) and not vertical_speed
                                and aircraft.target_altitude_ft != aircraft.altitude_ft):
                            aircraft.target_vertical_speed_fpm = None
                        if (aircraft.departure_route_id == "001" and aircraft.target_node == "NM517"
                                and row["alt_ft"] is None and altitude > aircraft.altitude_ft):
                            self._command_vertical_rate_to_fix(aircraft, row, fit_climb_speed=True)
                        aircraft.departure_climb_ft_per_nm = row.get("climb_ft_per_nm")
                    else:
                        waypoint = next((p for p in aircraft.departure_waypoints
                                         if p["name"] == aircraft.target_node), None)
                        if waypoint:
                            altitude = waypoint.get("altitude", {})
                            if altitude.get("feet") is not None:
                                aircraft.assign_altitude(altitude["feet"])
                            speed = waypoint.get("speed", {})
                            if speed.get("knots") is not None:
                                aircraft.assign_speed(speed["knots"])
                    if aircraft.target_node == "SAKUN" and aircraft.departure_route_id == "004":
                        fix = aircraft.departure_waypoints[-1]
                        ceiling = fix["project_profile_ceiling_ft"]
                        height = (row or {}).get("alt_ft")
                        altitude = min(height, ceiling) if height is not None else ceiling
                        aircraft.assign_altitude(altitude)
                        self._command_vertical_rate_to_fix(
                            aircraft, {"lat": fix["latitude"], "lon": fix["longitude"]},
                            fit_climb_speed=True,
                        )
                        if row and row.get("pub_speed_constraint"):
                            cap = departure_speed_limit_gs(row["pub_speed_constraint"], altitude)
                            if cap is not None:
                                aircraft.assign_speed(min(aircraft.target_speed_kts, cap))
                    continue

                if getattr(aircraft, "state", "") == "RUNWAY_EXIT":
                    self._advance_arrival_runway_vacate(aircraft, dt)
                    continue

                self.arrival_ai.update(aircraft)
                if getattr(aircraft, "_crossing_leg", None):
                    self.arrival_ai.release_crossing(
                        aircraft, self.holding_manager.has_active_holding_route(aircraft))
                self.guidance.update(aircraft, dt)
                if getattr(aircraft, "_crossing_leg", None):
                    self.arrival_ai.release_crossing(
                        aircraft, self.holding_manager.has_active_holding_route(aircraft))

                if aircraft.phase == "FINAL":
                    self.approach_ai.update(aircraft)

                if getattr(aircraft, "approach_complete", False):
                    if self.runway_manager.owner != aircraft.callsign:
                        if self.runway_manager.owner is None:
                            self.runway_manager.acquire(aircraft.callsign, "ARRIVAL")
                        else:
                            waiting = getattr(aircraft, "_runway_wait_logged", False)
                            if not waiting:
                                logging.getLogger(__name__).info(
                                    "Arrival %s waiting to vacate final route; runway owned by %s",
                                    aircraft.callsign, self.runway_manager.owner,
                                )
                                aircraft._runway_wait_logged = True
                            continue
                    if self.runway_manager.owner == aircraft.callsign:
                        if self._advance_arrival_runway_vacate(aircraft, dt):
                            if aircraft not in self.manager.all():
                                continue
                            if getattr(aircraft, "tower_arrival_at_threshold", False):
                                aircraft.phase = "APPROACH_COMPLETE"
                                aircraft.state = "RUNWAY_EXIT"
                                continue
                        continue
                    continue

            except Exception as error:
                print(f"AIRCRAFT UPDATE ERROR {aircraft.callsign}: {error}")

        # Advance every aircraft that remains active exactly once per tick,
        # after this tick's decisions and clearance changes have been applied.
        for aircraft in list(self.manager.all()):
            try:
                if getattr(aircraft, "_tower_position_integrated", False):
                    aircraft._tower_position_integrated = False
                    continue
                move_aircraft(aircraft, dt)
            except Exception as error:
                print(f"AIRCRAFT MOVEMENT ERROR {aircraft.callsign}: {error}")

        self._advance_tower_departure_handoffs(traffic, dt)

        self._prune_approach_reservations()

    def _validate_departure_fix_constraints(self, aircraft):
        profile = getattr(aircraft, "departure_profile", None)
        if not profile:
            return
        fix = str(getattr(aircraft, "assigned_node", "")).upper()
        if not fix or fix == "RWY27":
            return
        checked = getattr(aircraft, "_validated_departure_fixes", set())
        if fix in checked:
            return
        checked.add(fix)
        aircraft._validated_departure_fixes = checked
        row = next((item for item in profile
                    if str(item.get("waypoint", "")).upper() == fix), None)
        if row is None:
            return
        constraints = []
        if fix == "BB154":
            runway = next((item for item in profile
                           if str(item.get("waypoint", "")).upper() == "RWY27"), None)
            if runway and runway.get("pub_alt_constraint"):
                constraints.append(("altitude", runway["pub_alt_constraint"], "RWY27 climb-out"))
        if row.get("pub_alt_constraint"):
            constraints.append(("altitude", row["pub_alt_constraint"], fix))
        if row.get("pub_speed_constraint"):
            constraints.append(("speed", row["pub_speed_constraint"], fix))
        results = {}
        for kind, constraint, source in constraints:
            value = (float(getattr(aircraft, "altitude_ft", 0) or 0)
                     if kind == "altitude" else true_to_indicated_airspeed(
                         float(getattr(aircraft, "speed_kts", 0) or 0),
                         float(getattr(aircraft, "altitude_ft", 0) or 0),
                     ))
            required = float(constraint["value"])
            operator = constraint.get("operator")
            passed = {
                ">=": value >= required, ">": value > required,
                "<=": value <= required, "<": value < required,
                "=": abs(value - required) <= (100.0 if kind == "altitude" else 1.0),
                "@": abs(value - required) <= (100.0 if kind == "altitude" else 1.0),
            }.get(operator, False)
            key = f"{kind}:{source}"
            results[key] = {"passed": passed, "actual": round(value, 1),
                            "operator": operator, "required": required,
                            "unit": constraint.get("unit")}
            if not passed:
                logging.getLogger(__name__).warning(
                    "Departure published constraint not met callsign=%s route=%s fix=%s source=%s kind=%s actual=%s %s required=%s %s %s",
                    aircraft.callsign, getattr(aircraft, "departure_route_id", None), fix,
                    source, kind, round(value, 1), constraint.get("unit"), operator,
                    required, constraint.get("unit"),
                )
        aircraft.departure_constraint_checks = results
