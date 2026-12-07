from types import SimpleNamespace

from app.simulation.departure_queue import DepartureQueue
from app.simulation.engine import SimulationEngine


class ControlledRandom:
    def __init__(self, sample=0.5, batch_size=2):
        self.sample = sample
        self.batch_size = batch_size

    def random(self):
        return self.sample

    def randint(self, _minimum, _maximum):
        return self.batch_size

    @staticmethod
    def uniform(_minimum, _maximum):
        return 1000.0

    @staticmethod
    def choice(items):
        return items[0]


def make_engine(sample=0.5, batch_size=2, mode="TEST"):
    engine = object.__new__(SimulationEngine)
    engine.session_mode = mode
    engine._test_departure_generation_enabled = True
    engine._test_departure_rng = ControlledRandom(sample, batch_size)
    engine._test_departure_pending = []
    engine._test_departure_sequence = 0
    engine._test_departure_generation_elapsed = 0.0
    engine._test_departure_next_interval = 1.0
    engine._test_departure_interval_range = (1000.0, 1000.0)
    engine.manager = SimpleNamespace(aircraft=[], all=lambda: list(engine.manager.aircraft))
    engine.departure_queue = DepartureQueue()
    route = {"route_id": "001", "name": "TEST SID", "runway": "27",
             "waypoints": [{"name": "RWY27"}, {"name": "FIX1"}]}
    engine.departure_routes = {"001": route}
    engine.departure_destination_map = {"DXB": "001"}
    engine.runway = SimpleNamespace(ident="27")
    engine._record_departure_diagnostic = lambda *_args, **_kwargs: None
    return engine


def test_random_empty_interval_can_leave_departure_queue_empty():
    engine = make_engine(sample=0.1)

    engine._process_test_departure_generation(1.0)

    assert engine.departure_queue.entries() == []
    assert engine._test_departure_pending == []


def test_random_small_traffic_batch_is_enqueued():
    engine = make_engine(sample=0.5, batch_size=3)

    engine._process_test_departure_generation(1.0)

    assert len(engine.departure_queue.entries()) == 3
    assert all(entry["source"] == "TEST_AUTO" for entry in engine.departure_queue.entries())


def test_burst_respects_eight_aircraft_capacity_and_retains_overflow():
    engine = make_engine(sample=0.99, batch_size=11)

    engine._process_test_departure_generation(1.0)

    assert len(engine.departure_queue.entries()) == 8
    assert len(engine._test_departure_pending) == 3
    assert len({entry["callsign"] for entry in engine.departure_queue.entries()}) == 8


def test_delayed_aircraft_are_admitted_as_queue_capacity_opens():
    engine = make_engine(sample=0.5, batch_size=2)
    route = engine.departure_routes["001"]
    for index in range(8):
        engine.departure_queue.add({"callsign": f"MANUAL{index}",
                                    "aircraft_type": "A320"}, route)

    engine._process_test_departure_generation(1.0)
    assert len(engine.departure_queue.entries()) == 8
    assert len(engine._test_departure_pending) == 2

    engine.departure_queue.remove("MANUAL0")
    engine.departure_queue.remove("MANUAL1")
    engine._process_test_departure_generation(0.0)

    assert len(engine.departure_queue.entries()) == 8
    assert engine._test_departure_pending == []
    assert sum(entry["source"] == "TEST_AUTO"
               for entry in engine.departure_queue.entries()) == 2


def test_callsigns_are_unique_across_active_queued_and_pending_aircraft():
    engine = make_engine()
    engine.manager.aircraft.append(SimpleNamespace(callsign="TSTAUTO00001"))
    engine.departure_queue.add({"callsign": "TSTAUTO00002", "aircraft_type": "A320"},
                               engine.departure_routes["001"])
    engine._test_departure_pending.append({"callsign": "TSTAUTO00003"})

    request = engine._new_test_departure_request()

    assert request["callsign"] == "TSTAUTO00004"


def test_generation_is_test_mode_only_and_stop_clears_pending_requests():
    engine = make_engine(mode="NORMAL")
    engine._process_test_departure_generation(100.0)
    assert engine.departure_queue.entries() == []

    engine.session_mode = "TEST"
    engine._test_departure_pending.append({"callsign": "TSTAUTO00001"})
    engine.stop_test_departure_generation()
    assert engine._test_departure_generation_enabled is False
    assert engine._test_departure_pending == []
