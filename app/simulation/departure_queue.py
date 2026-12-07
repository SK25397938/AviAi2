from threading import RLock
from uuid import uuid4


class DepartureQueue:
    def __init__(self):
        self._entries = []
        self._lock = RLock()
        self._sequence = 0

    def add(self, aircraft_data, route, source="SCHEDULED"):
        callsign = str(aircraft_data["callsign"]).strip().upper()
        with self._lock:
            if any(item["callsign"] == callsign for item in self._entries):
                return None
            self._sequence += 1
            entry = {
                "entry_id": uuid4().hex,
                "sequence": self._sequence,
                "callsign": callsign,
                "flight_number": aircraft_data.get("flight_number"),
                "airline": aircraft_data.get("airline"),
                "aircraft_type": aircraft_data["aircraft_type"],
                "destination": aircraft_data.get("destination"),
                "flight_plan_cruise_altitude_ft": aircraft_data.get("flight_plan_cruise_altitude_ft"),
                # Carry the dispatcher-assigned route through staging.  A
                # mutable route object is copied so one aircraft cannot
                # change another aircraft's queued plan.
                "flight_plan": dict(aircraft_data.get("flight_plan") or {}),
                "assigned_route": dict(aircraft_data.get("assigned_route") or {}),
                "route_id": str(route["route_id"]),
                "route_name": route.get("name", str(route["route_id"])),
                "source": source,
                "state": "QUEUED",
                "aircraft": None,
                "takeoff_at": None,
            }
            self._entries.append(entry)
            return entry

    def entries(self):
        with self._lock:
            return list(self._entries)

    def first(self):
        with self._lock:
            return self._entries[0] if self._entries else None

    def remove(self, callsign):
        with self._lock:
            for index, entry in enumerate(self._entries):
                if entry["callsign"] == callsign:
                    return self._entries.pop(index)
        return None

    def clear(self):
        with self._lock:
            self._entries.clear()

    def snapshot(self):
        with self._lock:
            return [
                {key: value for key, value in entry.items() if key != "aircraft"}
                | {"position": index + 1,
                   "at_h10": index == 0 and entry["state"] in {
                       "HOLDING_AT_H10", "AWAITING_CLEARANCE", "TAKEOFF_AUTHORIZED"}}
                for index, entry in enumerate(self._entries)
            ]
