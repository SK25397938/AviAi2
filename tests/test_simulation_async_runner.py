import asyncio
from types import SimpleNamespace
from unittest.mock import patch
import math
from app.simulation.clock import SimulationClock
from app.simulation.physics import move_aircraft, EARTH_RADIUS_M
import threading
import time
import unittest

from app.simulation.async_runner import SimulationRunner


class SimulationAsyncRunnerTests(unittest.TestCase):
    def test_clock_rates_pause_and_bounded_catchup(self):
        with patch("app.simulation.clock.time.monotonic") as now:
            now.return_value = 0
            clock = SimulationClock()
            clock.start()
            steps = []
            for rate in (1, 2, 4):
                clock.set_speed(rate)
                now.return_value += 2
                before = clock.get_time()
                clock.advance(steps.append)
                self.assertEqual((clock.get_time() - before).total_seconds(), 2 * rate)
            clock.pause()
            now.return_value += 20
            clock.advance(steps.append)
            self.assertEqual(steps, [1.0] * 14)
            clock.resume()
            now.return_value += 1
            clock.advance(steps.append)
            self.assertEqual(steps, [1.0] * 18)

    def test_slow_and_fast_websockets_only_consume_published_snapshots(self):
        from app.api import simulation
        from fastapi import WebSocketDisconnect
        from unittest.mock import AsyncMock, Mock
        async def exercise():
            started, release = asyncio.Event(), asyncio.Event()
            async def slow_send(payload):
                started.set()
                await release.wait()
                raise WebSocketDisconnect()
            slow = SimpleNamespace(accept=AsyncMock(), send_text=AsyncMock(side_effect=slow_send))
            fast = SimpleNamespace(accept=AsyncMock(), send_text=AsyncMock(side_effect=WebSocketDisconnect()))
            with patch.object(simulation, "latest_snapshot", "first"), patch.object(
                    simulation.simulation_world, "update", Mock()) as update:
                task = asyncio.create_task(simulation.simulation_ws(slow))
                await started.wait()
                simulation.latest_snapshot = "second"
                await simulation.simulation_ws(fast)
                release.set()
                await task
                slow.send_text.assert_awaited_once_with("first")
                fast.send_text.assert_awaited_once_with("second")
                update.assert_not_called()
        asyncio.run(exercise())

    def test_actual_groundspeed_and_acceleration(self):
        for speed in (130, 260, 400):
            plane = SimpleNamespace(lat=19, lon=73, heading_deg=0, target_heading_deg=None,
                                    speed_kts=speed, target_speed_kts=speed, target_altitude_ft=None)
            move_aircraft(plane, 1)
            self.assertAlmostEqual(math.radians(plane.lat-19)*EARTH_RADIUS_M/1852, speed/3600, places=6)
            plane.target_speed_kts += 10
            move_aircraft(plane, 1)
            self.assertEqual(plane.speed_kts, speed + 2)

    def test_slow_simulation_tick_does_not_block_the_event_loop(self):
        runner = SimulationRunner()
        heartbeat = []
        started = threading.Event()
        finished = threading.Event()

        def slow_update(_dt):
            started.set()
            time.sleep(0.08)
            finished.set()

        async def exercise():
            tick = asyncio.create_task(runner.update_and_snapshot(
                slow_update, lambda: {"ok": True}, 1
            ))
            await asyncio.to_thread(started.wait)
            await asyncio.sleep(0.005)
            heartbeat.append(not finished.is_set())
            return await tick

        result = asyncio.run(exercise())
        self.assertEqual(result, {"ok": True})
        self.assertEqual(heartbeat, [True], "the event loop must run before the slow update completes")

    def test_simulation_updates_are_serialized(self):
        runner = SimulationRunner()
        active = 0
        maximum = 0

        def update(_dt):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            time.sleep(0.02)
            active -= 1

        async def exercise():
            await asyncio.gather(*[
                runner.update_and_snapshot(update, lambda: {}, 1) for _ in range(4)
            ])

        asyncio.run(exercise())
        self.assertEqual(maximum, 1)


if __name__ == "__main__":
    unittest.main()
