import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ond_probe.live_hub import LiveTelemetryHub, _artifact_file
from ond_probe.nl_agent import InterventionQueue


class LiveControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_taps_belong_to_the_current_live_run(self):
        hub = LiveTelemetryHub()
        hub.bind_loop(asyncio.get_running_loop())
        queue = InterventionQueue()
        self.enterContext(patch("ond_probe.nl_agent.GLOBAL_INTERVENTION_QUEUE", queue))
        release = asyncio.Event()

        async def run(params):
            hub.emit("status", {"running": True, "suite": params["suite"]})
            await release.wait()

        hub.set_runner_callback(run)
        params = {"suite": "nl", "goal": "시트 열기"}
        tap = {"kind": "tap", "nx": .25, "ny": .75}
        self.assertFalse(hub.intervene(tap)[0])
        queue.request_finish()
        hub.last_frame = {"source": "cdp"}
        self.assertTrue(hub.trigger_run(params)[0])
        await asyncio.sleep(0)
        self.assertFalse(queue.should_finish())
        self.assertFalse(hub.intervene(tap)[0])
        hub.emit("frame", {"source": "cdp"})
        with self.assertRaises(ValueError):
            hub.intervene({**tap, "nx": 1.1})
        self.assertTrue(hub.intervene(tap)[0])
        self.assertFalse(hub.intervene(tap)[0])
        self.assertEqual(queue.pop_next()["ny"], .75)
        self.assertTrue(hub.intervene({"kind": "finish"})[0])
        self.assertFalse(hub.intervene(tap)[0])
        release.set()
        await hub._run_task
        self.assertFalse(hub.intervene(tap)[0])

    def test_viewer_serves_only_public_assets(self):
        with TemporaryDirectory() as tmp, patch("ond_probe.live_hub.REPLAYS_DIR", Path(tmp)):
            folder = Path(tmp) / "test"
            folder.mkdir()
            for filename in ("index.html", "metadata.json"):
                (folder / filename).touch()
            self.assertEqual(_artifact_file("/replays/test/index.html")[0], folder / "index.html")
            self.assertIsNone(_artifact_file("/replays/test/metadata.json"))
            self.assertIsNone(_artifact_file("/replays/test/../test/index.html"))
