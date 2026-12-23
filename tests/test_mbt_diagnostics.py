"""Exercise MBT diagnostics with a real Chrome AXTree and a network-isolated page."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

from ond_probe.mbt_runner import DeclarativeMBTRunner
from ond_probe.session import open_probe_session
from ond_probe.self_healer import FailureContext, SelfHealingAnalyzer


class MBTDiagnosticsTest(unittest.IsolatedAsyncioTestCase):
    async def test_replay_and_review_copy(self):
        stale = {"role": "button", "name": "수색 종료"}
        model = {
            "id": "diagnostic-test",
            "initial": "home",
            "setup": {"clear_auth": False},
            "states": {
                "home": {
                    "required_ax": [{"role": "heading"}, stale],
                    "on": {"finish": {"target": "done", "action": {**stale, "type": "ax_click"}}},
                },
                "done": {"required_ax": [{"role": "button", "name": "확인"}]},
            },
        }
        html = """<meta charset="utf-8"><meta name="viewport" content="width=device-width">
            <h1>홈</h1><button onclick="this.innerText='확인'">수색 마치기</button>"""
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.enterContext(patch("ond_probe.replay_recorder.REPLAYS_DIR", root / "replays"))
            self.enterContext(patch("ond_probe.self_healer.HEALING_DIR", root / "healing"))
            async with open_probe_session(base_url="https://probe.test") as session:
                await session.page.route("**/*", lambda route: route.fulfill(body=html, content_type="text/html"))
                runner = DeclarativeMBTRunner(session)
                _, metrics, _ = await runner.run_model(model)
                result = metrics["mbt_model"]
                self.assertEqual(result["diagnosticErrors"], [])
                self.assertEqual(result["resultCounts"]["ERROR"], 1)
                self.assertEqual(len(result["replays"]), 2)
                entry = result["replays"][-1]
                with Image.open(root / entry["gifRelPath"]) as gif:
                    self.assertGreaterEqual(gif.n_frames, 2)
                viewer = root / entry["htmlRelPath"]
                self.assertIn(entry["replayId"], viewer.read_text(encoding="utf-8"))
                playback = await session.context.new_page()
                await playback.goto(viewer.as_uri())
                self.assertTrue((await playback.locator("#frame-caption").inner_text()).startswith("[FAIL]"))
                await playback.locator("#btn-prev").click()
                self.assertTrue((await playback.locator("#frame-caption").inner_text()).startswith("[STEP]"))
                await playback.close()
                meta = json.loads(viewer.with_name("metadata.json").read_text(encoding="utf-8"))
                self.assertTrue(meta["frames"][-1]["isFailureFrame"])
                self.assertEqual(meta["failedQuery"]["name"], "수색 종료")
                healing = result["healing"]
                self.assertEqual(healing["appliedCount"], 2)
                self.assertIsNone(healing["verifiedPass"])
                self.assertIn("수색 마치기", (root / healing["mdRelPath"]).read_text(encoding="utf-8"))
                self.assertEqual(model["states"]["home"]["required_ax"][1]["name"], "수색 종료")
                findings, metrics, _ = await runner.run_model_file(root / healing["healedRelPath"])
                self.assertEqual(findings, [])
                self.assertEqual(metrics["mbt_model"]["resultCounts"]["PASS"], 1)
                self.assertEqual(metrics["mbt_model"]["replays"], [])
                self.assertIsNone(metrics["mbt_model"]["healing"])

    def test_unrelated_button_is_not_applied(self):
        query = {"role": "button", "name": "수색 종료"}
        model = {"states": {"home": {"required_ax": [query]}}}
        failure = FailureContext("states.home.required_ax[0]", "home", None, query, "", "/",
                                 [{"role": "button", "name": "회원 탈퇴"}])
        analyzer = SelfHealingAnalyzer()
        proposals = analyzer.analyze([failure], model)
        self.assertEqual(analyzer.apply_proposals(model, proposals), (model, []))

    def test_healing_respects_landmark_and_state(self):
        query = {"role": "button", "name": "수색 종료", "within": {"role": "dialog", "name": "수색"},
                 "states": {"pressed": True}}
        node = {"role": "button", "name": "수색 마치기", "within": query["within"], "states": query["states"]}
        failure = FailureContext("states.home.required_ax[0]", "home", None, query, "", "/", [
            {**node, "within": {"role": "dialog", "name": "확인"}},
            {**node, "states": {"pressed": False}},
            node,
        ])
        ranked = SelfHealingAnalyzer().rank_candidates(failure)
        self.assertEqual([entry["node"] for entry in ranked], [node])
