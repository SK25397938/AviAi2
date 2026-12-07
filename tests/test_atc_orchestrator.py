import time
from types import SimpleNamespace

from app.simulation.atc_orchestrator import ATCOrchestrator


def aircraft(callsign="AC1", controller="Arrival"):
    return SimpleNamespace(callsign=callsign, controller=controller,
                           phase="FINAL", state="APPROACH_COMPLETE", lat=19.0, lon=72.8,
                           route=["RWY27"], route_index=0,
                           clearance=SimpleNamespace(runway="27", altitude_ft=0,
                                                     speed_kts=120, direct_node=None))


def test_arrival_to_tower_handoff_transfers_owner_once_with_context():
    coordinator = ATCOrchestrator(provider=SimpleNamespace(decide=lambda _payload: None))
    plane = aircraft()
    assert coordinator.ensure_owner(plane) == "ARRIVAL"
    result = coordinator.handoff(plane, "TOWER", "reached runway exit", [{"callsign": "DEP1"}])
    assert result["accepted"]
    assert result["previous_controller"] == "ARRIVAL"
    assert result["next_controller"] == "TOWER"
    assert result["aircraft_state"]["route"] == ["RWY27"]
    assert result["traffic_context"] == [{"callsign": "DEP1"}]
    duplicate = coordinator.handoff(plane, "TOWER", "duplicate")
    assert duplicate["duplicate"]
    assert len(coordinator.snapshot([plane])["handoffs"]) == 1


def test_rejected_handoff_does_not_change_owner():
    coordinator = ATCOrchestrator(provider=SimpleNamespace(decide=lambda _payload: None))
    plane = aircraft()
    result = coordinator.handoff(plane, "DEPARTURE", "unsupported direct transfer")
    assert not result["accepted"]
    assert coordinator.owner(plane) == "ARRIVAL"


def test_tower_to_departure_handoff_occurs_once():
    coordinator = ATCOrchestrator(provider=SimpleNamespace(decide=lambda _payload: None))
    plane = aircraft(controller="Tower")
    assert coordinator.ensure_owner(plane) == "TOWER"
    result = coordinator.handoff(plane, "DEPARTURE", "airborne")
    assert result["accepted"]
    assert coordinator.owner(plane) == "DEPARTURE"
    assert not coordinator.handoff(plane, "DEPARTURE", "duplicate") ["accepted"]


def test_gemini_failure_uses_fallback_without_blocking():
    class BrokenProvider:
        def decide(self, _payload):
            raise RuntimeError("provider unavailable")

    coordinator = ATCOrchestrator(provider=BrokenProvider())
    assert coordinator.recommend("tower-event-1", {"event": "test"}, {"choice": "WAIT"}) == {"choice": "WAIT"}
    deadline = time.monotonic() + 1
    while coordinator._pending and time.monotonic() < deadline:
        time.sleep(0.01)
    assert "tower-event-1" not in coordinator._pending

