"""Offline Windows benchmark: python -m tests.benchmark_trajectory_prediction."""
import ctypes
import hashlib
import json
import random
import statistics
import time
from concurrent.futures import ProcessPoolExecutor
from unittest.mock import patch

from app.simulation import trajectory_prediction as tp
from app.simulation.trajectory_prediction import FleetInput, PredictionCoordinator, capture, predict


def measure(fleet):
    from ctypes import wintypes
    class Memory(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in
            ("peak_ws", "ws", "peak_paged", "paged", "peak_nonpaged", "nonpaged", "swap", "peak_swap")]
    # Time the actual worker entry point and its one final encoding call separately.
    encoder = tp.encode
    def timed_encode(value):
        nonlocal encode_ms
        begin = time.perf_counter()
        data = encoder(value)
        encode_ms = 1000 * (time.perf_counter() - begin)
        return data
    encode_ms = 0
    with patch.object(tp, "encode", timed_encode):
        start, cpu = time.perf_counter(), time.process_time()
        result = predict(fleet)
        elapsed = time.perf_counter() - start
    cpu = time.process_time() - cpu
    mem = Memory()
    mem.cb = ctypes.sizeof(mem)
    if not ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.c_void_p(-1),
                                                   ctypes.byref(mem), mem.cb):
        raise ctypes.WinError()
    return dict(wall_ms=elapsed*1000, rollout_ms=elapsed*1000-encode_ms,
                encode_ms=encode_ms, cpu_ms=cpu*1000, peak_mib=mem.peak_ws/2**20,
                size_bytes=len(result), sha256=hashlib.sha256(result).hexdigest())


def make_fleet(size, mixed):
    from app.simulation.engine import SimulationEngine
    from app.simulation.spawn import spawn_aircraft
    random.seed(42)
    engine = SimulationEngine(session_mode="TEST", session_id="benchmark")
    if mixed:
        engine.add_manual_departure("A320", "001")
        for _ in range(180):
            engine.update(1)
            if any(not ac.on_ground for ac in engine.manager.all()):
                break
        assert any(ac.phase == "DEPARTURE" and not ac.on_ground for ac in engine.manager.all())
        for route, fix in [("001", "AKTIV"), ("003", "EXOLU"), ("010", "DARMI"),
                           ("011", "ERVIS"), ("012", "GUNDI")]:
            engine.spawn_test_aircraft("ARR"+route, "A320", fix, route)
        holder = engine.spawn_test_aircraft("HOLD", "A320", "GUTMU", "002")
        holder.route_index = holder.route.index("GUTMU")
        holder.target_node = holder.assigned_node
        held = engine.holding_manager.apply_holding_route(holder, "H-GUTMU", required_delay_seconds=0)
        assert held["success"], held
        point = engine.approach_ai.approach_points[0]
        final = spawn_aircraft("FINAL", "A320", point["latitude"], point["longitude"])
        final.phase, final.approach_index = "FINAL", 0
        final.approach_instruction_index = None
        final.altitude_ft = final.target_altitude_ft = point["altitude_ft"]
        final.heading_deg = final.target_heading_deg = engine.runway.heading
        final.target_node = point["id"]
        engine.manager.add(final)
    for i in range(size - len(engine.manager.all())):
        engine.spawn_cruising_aircraft("V1", direction="forward")
    return engine


def benchmark(size, mixed=False):
    engine = make_fleet(size, mixed)
    executor = ProcessPoolExecutor(1)
    coordinator = PredictionCoordinator(executor=executor)
    records = tuple(capture(engine, ac, str(i)) for i, ac in enumerate(engine.manager.all()))
    fleet = FleetInput("benchmark", "test", 1, "T0", records, coordinator.config)
    measured = [executor.submit(measure, fleet).result() for _ in range(3)]
    baseline, enabled, age = [], [], []
    for _ in range(10):
        start = time.perf_counter()
        engine.update(1)
        baseline.append(time.perf_counter() - start)
    boundary = time.perf_counter()
    for i in range(16):
        start = time.perf_counter()
        engine.update(1)
        coordinator.observe(engine, "test", str(i))
        enabled.append(time.perf_counter() - start)
        boundary += .25
        time.sleep(max(0, boundary - time.perf_counter()))
        forecast = coordinator.latest()
        age.append(None if forecast is None else forecast["age_sim_seconds"])
        if forecast is not None:
            assert age[-1] == coordinator.tick - forecast["source_tick"]
    start = time.perf_counter()
    for i in range(8):
        engine.update(1)
        coordinator.observe(engine, "test", str(i+16))
    burst = time.perf_counter() - start
    deadline = time.monotonic()+20
    while coordinator.running and time.monotonic()<deadline:
        time.sleep(.01)
    latest = coordinator.latest()
    coordinator.close()
    print(json.dumps(dict(size=size, mixed=mixed, measurements=measured,
        baseline_mean_max_ms=[statistics.mean(baseline)*1000,max(baseline)*1000],
        enabled_mean_max_ms=[statistics.mean(enabled)*1000,max(enabled)*1000],
        age_at_4x=age, catchup_8_ticks_ms=burst*1000, final_tick=latest["source_tick"] if latest else None)))


if __name__ == "__main__":
    with patch("app.intelligence.mistral.client.generate", return_value=None):
        for size, mixed in [(10, False), (40, False), (40, True)]:
            benchmark(size, mixed)
