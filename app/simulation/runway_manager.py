from threading import RLock


class RunwayManager:
    def __init__(self, runway_ident):
        self.runway_ident = str(runway_ident)
        self.owner = None
        self.owner_type = None
        self.state = "AVAILABLE"
        self._lock = RLock()

    def acquire(self, callsign, owner_type, authorized=False):
        with self._lock:
            if self.owner is not None and self.owner != callsign:
                return False
            self.owner = str(callsign)
            self.owner_type = str(owner_type).upper()
            self.state = ("TAKEOFF_AUTHORIZED" if authorized else
                          "ARRIVAL_RESERVED" if self.owner_type == "ARRIVAL" else
                          f"{self.owner_type}_OCCUPIED")
            return True

    def mark_arrival_occupied(self, callsign):
        """Promote an arrival reservation after it physically enters runway 27."""
        with self._lock:
            if self.owner != str(callsign) or self.owner_type != "ARRIVAL":
                return False
            self.state = "ARRIVAL_OCCUPIED"
            return True

    def authorize(self, callsign):
        with self._lock:
            if self.owner is not None:
                return False
            self.owner = str(callsign)
            self.owner_type = "DEPARTURE"
            self.state = "TAKEOFF_AUTHORIZED"
            return True

    def release(self, callsign, runway_ident=None):
        with self._lock:
            if (str(runway_ident or self.runway_ident) != self.runway_ident
                    or self.owner != str(callsign)):
                return False
            self.owner = None
            self.owner_type = None
            self.state = "AVAILABLE"
            return True

    def snapshot(self):
        with self._lock:
            return {"runway": self.runway_ident, "state": self.state,
                    "owner": self.owner, "owner_type": self.owner_type,
                    "available": self.owner is None}

    def reset(self):
        with self._lock:
            self.owner = None
            self.owner_type = None
            self.state = "AVAILABLE"
