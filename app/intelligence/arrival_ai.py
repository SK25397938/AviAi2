import json
import math

from app.config.separation import MIN_HORIZONTAL_SEPARATION_NM
from app.intelligence.aircraft_state import ActiveClearance
from app.intelligence.mistral.controller import groq_controller
from app.simulation.physics import CLIMB_RATE_FPM, star_descent_limit
from app.intelligence.descent_manager import DescentManager
from app.intelligence.speed_manager import SpeedManager
from app.intelligence.instruction_manager import instruction_manager


class ArrivalAI:

    CROSSING_BANDS_FT = {
        "UKETU": (12000, 18000), "DOBVU": (15000, 18000),
        "VELKO": (12000, 18000), "AKTOD": (16000, 18000),
    }

    def __init__(self, instructions=instruction_manager, traffic=tuple):
        self.instructions = instructions
        self.traffic = traffic

        self.descent = DescentManager()

        self.speed = SpeedManager()

    def release_crossing(self, aircraft, holding):
        leg = getattr(aircraft, "_crossing_leg", None)
        if leg is None:
            return
        current = (getattr(aircraft, "arrival_route_id", None), aircraft.route_index,
                   aircraft.target_node)
        if (leg == current and not holding and aircraft.phase == "ARRIVAL"
                and aircraft.state != "HOLDING"):
            return
        groq_controller.cancel_operational_decision(aircraft._crossing_request)
        aircraft._crossing_leg = None
        aircraft.crossing_clearance = None
        if aircraft.active_clearance.event == "STAR_CROSSING":
            aircraft.complete_clearance()

    def crossing_altitude(self, aircraft, route_profiles, distance_nm):
        """Called only on the active, non-holding STAR leg after guidance validation."""
        fix = aircraft.target_node
        profile = route_profiles.get(fix)
        if not isinstance(profile, dict) or not math.isfinite(distance_nm) or distance_nm <= 0:
            return None
        band = self.CROSSING_BANDS_FT.get(fix)
        restriction = profile.get("altitude")
        if restriction is None and (band is None or profile.get("alt_basis") == "published"):
            return None
        low, high = band or (0, math.inf)
        if isinstance(restriction, dict):
            kind, feet = restriction.get("type", "AT"), restriction.get("feet")
        else:
            kind, feet = "AT", restriction
        if restriction is not None and (kind not in {"AT", "AT_OR_ABOVE", "AT_OR_BELOW"}
                or type(feet) not in (int, float) or not math.isfinite(feet) or feet <= 0):
            return None
        if feet is not None:
            if kind in {"AT", "AT_OR_ABOVE"}:
                low = max(low, feet)
            if kind in {"AT", "AT_OR_BELOW"}:
                high = min(high, feet)
        if low > high:
            self.instructions.issue(aircraft, "Arrival",
                f"Cross {fix} per published {kind} {feet:g} feet. Project band conflicts.")
            return None
        leg = (aircraft.arrival_route_id, aircraft.route_index, fix)
        if getattr(aircraft, "_crossing_leg", None) != leg:
            self.release_crossing(aircraft, holding=False)
            aircraft._crossing_leg = leg
            aircraft._crossing_request = object()
        issued = getattr(aircraft, "crossing_clearance", None)
        if issued and issued["fix"] == fix and low <= issued["altitude_ft"] <= high:
            return issued["altitude_ft"]

        speed = max(1, aircraft.speed_kts)
        minutes = distance_nm * 60 / speed
        descent_limit = star_descent_limit(aircraft)
        # Explicit STAR rate commands slew at 180 fpm/s. Allow for the
        # initial ramp when testing whether a level is reachable on this leg.
        def reachable(level):
            delta = level - aircraft.altitude_ft
            direction = 1 if delta >= 0 else -1
            limit = CLIMB_RATE_FPM if direction == 1 else descent_limit
            initial = min(limit, direction * aircraft.vertical_speed_fpm)
            seconds = minutes * 60
            ramp = min(seconds, (limit - initial) / 180)
            progress = ((initial + (initial + 180 * ramp)) * ramp / 2
                        + limit * (seconds - ramp)) / 60
            return abs(delta) <= max(0, progress)

        if band is None:
            target = min(high, max(low, aircraft.altitude_ft))
            if not reachable(target):
                return None
            qualifier = {"AT": "at", "AT_OR_ABOVE": "at or above", "AT_OR_BELOW": "at or below"}[kind]
            height = f"FL{int(feet // 100):03d}" if feet % 100 == 0 else f"{feet:g} feet"
            message = f"Cross {fix} {qualifier} {height}."
            return self._issue_crossing(aircraft, fix, target, message, "published_restriction",
                                        "Published STAR waypoint restriction")

        levels = range(math.ceil(low / 1000) * 1000, math.floor(high) + 1, 1000)
        choices = {str(level): level for level in levels
                   if reachable(level)}
        traffic = []
        for other in self.traffic():
            if other is aircraft or other.on_ground:
                continue
            separation = math.hypot((other.lat - aircraft.lat) * 60,
                (other.lon - aircraft.lon) * 60 * math.cos(math.radians(aircraft.lat)))
            if other.target_node == fix or separation < MIN_HORIZONTAL_SEPARATION_NM:
                traffic.append({"callsign": other.callsign, "target_fix": other.target_node,
                    "altitude_ft": other.altitude_ft, "target_ft": other.target_altitude_ft,
                    "groundspeed_kt": other.speed_kts, "distance_from_aircraft_nm": round(separation, 1)})
                if (other.target_node == fix and other.target_altitude_ft is not None
                        and separation < MIN_HORIZONTAL_SEPARATION_NM):
                    choices = {key: value for key, value in choices.items()
                               if abs(value - other.target_altitude_ft) >= 1000}
        if not choices:
            return None
        snapshot = {"leg": leg, "allowed": tuple(choices),
                    "traffic": tuple(sorted(t["callsign"] for t in traffic)),
                    "latitude": aircraft.lat, "longitude": aircraft.lon}
        context = {"route": aircraft.route, "fix": fix, "type": aircraft.aircraft_type,
                   "altitude_ft": aircraft.altitude_ft, "groundspeed_kt": speed,
                   "remaining_nm": distance_nm, "descent_limit_fpm": descent_limit,
                   "climb_limit_fpm": CLIMB_RATE_FPM, "profile": profile, "traffic": traffic,
                   "downstream_profiles": [route_profiles.get(name) for name in
                                           aircraft.route[aircraft.route_index + 1:]]}
        prompt = ("Act as Arrival ATC. Select a reachable crossing altitude in feet for this "
                  "STAR leg considering the profile and traffic. Return JSON with string "
                  f"fields choice and reason. Allowed choices: {list(choices)}. {json.dumps(context)}")
        decision = groq_controller.operational_choice(
            aircraft._crossing_request, prompt, choices, snapshot,
            min(choices, key=lambda k: abs(choices[k] - aircraft.altitude_ft)))
        level = choices.get(decision["choice"])
        if decision.get("status") == "pending" or level is None:
            return None
        message = f"Cross {fix} at FL{level // 100}."
        return self._issue_crossing(aircraft, fix, level, message, decision["source"], decision["reason"])

    def _issue_crossing(self, aircraft, fix, level, message, source, reason):
        self.instructions.issue(aircraft, "Arrival", message, decision_source=source)
        aircraft.assign_clearance(ActiveClearance(event="STAR_CROSSING", controller="Arrival",
                                                  instruction=message, altitude_ft=level))
        aircraft.crossing_clearance = {"fix": fix, "altitude_ft": level,
                                      "controller": "Arrival", "reason": reason, "decision_source": source}
        return level

    def determine_phase(
        self,
        distance_nm
    ):

        if distance_nm > 20:

            return "ARRIVAL"

        if distance_nm > 12:

            return "INITIAL_APPROACH"

        if distance_nm > 5:

            return "INTERMEDIATE"

        return "FINAL"

    def update(
        self,
        aircraft
    ):

        if not aircraft.route:

            return

        if aircraft.phase == "FINAL":

            return

        remaining = (

            len(

                aircraft.route

            )

            -

            aircraft.route_index

        )

        distance_nm = remaining

        aircraft.recommended_altitude = (

            self.descent.target_altitude(

                distance_nm

            )

        )

        aircraft.recommended_speed = (

            self.speed.target_speed(

                distance_nm

            )

        )

        if not hasattr(

            aircraft,

            "last_instruction"

        ):

            aircraft.last_instruction = ""

        if aircraft.last_instruction == "":

            self.instructions.issue(

                aircraft,

                "Arrival",

                "Follow assigned arrival route; approach clearance is assessed at the route trigger."

            )
