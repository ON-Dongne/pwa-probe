import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from ond_probe.ax_engine import AXBox, AXNodeInfo
from ond_probe.mbt_runner import lint_model, model_edges
from ond_probe.nl_agent import (
    InterventionQueue, NaturalLanguageAgentRunner, parse_korean_goal, resolve_point_to_ax_query,
)


class AgentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        offline = patch.dict(os.environ, {"OND_PROBE_LLM_API_KEY": ""})
        offline.start()
        self.addCleanup(offline.stop)
        self.session = SimpleNamespace(
            page=AsyncMock(url="http://localhost/alerts/1"), cdp=AsyncMock(), base_url="http://localhost"
        )
        self.queue = InterventionQueue()
        self.recorder = AsyncMock()
        self.runner = NaturalLanguageAgentRunner(
            self.session, intervention_queue=self.queue, recorder=self.recorder,
        )
        self.runner.ax = AsyncMock()
        self.runner._emit_vitals = AsyncMock()

    def test_112_route_and_auth(self):
        parsed = parse_korean_goal("비로그인으로 112 시트 열어봐")
        self.assertEqual(parsed["initial_path"], "/alerts/1")
        self.assertTrue(parsed["clear_auth"])
        self.assertEqual(parsed["milestones"][0]["expect_dialog"], "112 신고 안전 안내")
        explicit = parse_korean_goal("로그인 상태 /alerts/25 112 시트 열어봐")
        self.assertEqual(explicit["initial_path"], "/alerts/25")
        self.assertFalse(explicit["clear_auth"])

    async def test_records_replay_and_exports_runnable_edge(self):
        ax = self.runner.ax
        button = {"role": "button", "name": "112 신고"}
        dialog = {"role": "dialog", "name": "112 신고 안전 안내"}
        ax.snapshot.return_value = [AXNodeInfo("1", 1, **button)]
        ax.dump_pretty.side_effect = [[button], [dialog]]
        ax.click.return_value = {**button, "box": {"cx": 42, "cy": 82}}
        result = await self.runner.run("비로그인으로 112 시트 열어봐", max_steps=1)
        self.assertTrue(result["completed"])
        self.assertEqual(result["agentSteps"], 1)
        self.assertEqual(self.recorder.capture_step_frame.await_count, 2)
        self.assertEqual(self.recorder.capture_step_frame.await_args.kwargs["tap"]["x"], 42)
        model = result["model"]
        self.assertEqual(lint_model(model), [])
        self.assertEqual(len(model_edges(model)), 1)
        edge = next(iter(model["states"][model["initial"]]["on"].values()))
        self.assertIn(dialog, model["states"][edge["target"]]["required_ax"])

    async def test_real_call_link_is_never_a_demo_action(self):
        self.runner.ax.snapshot.return_value = [
            AXNodeInfo("1", 1, "link", "112에 전화하기", ancestors=[("dialog", "112 신고 안전 안내")])
        ]
        self.runner.ax.dump_pretty.return_value = [{"role": "dialog", "name": "112 신고 안전 안내"}]
        result = await self.runner.run("112 시연용 차단 눌러줘")
        self.assertFalse(result["completed"])
        self.runner.ax.click.assert_not_awaited()

    async def test_human_step_advances_goal_and_keeps_exact_ax_name(self):
        button = {"role": "button", "name": "도움·안내"}
        self.queue.enqueue_ax_click(button, note="Bearer secret-token-123")
        ax = self.runner.ax
        ax.query_all.return_value = [AXNodeInfo("1", 1, **button)]
        ax.dump_pretty.side_effect = [[button], []]
        ax.click.return_value = button
        result = await self.runner.run("도움·안내 버튼 눌러줘")
        self.assertTrue(result["completed"])
        self.assertEqual(result["humanSteps"], 1)
        self.assertEqual(result["agentSteps"], 0)
        self.assertNotIn("secret-token-123", json.dumps(result))
        model = result["model"]
        edge = next(iter(model["states"][model["initial"]]["on"].values()))
        self.assertEqual(edge["action"]["name"], "도움·안내")
        ax.snapshot.assert_not_awaited()

    async def test_viewer_tap_resolves_to_scoped_ax_action(self):
        self.session.cdp.send.side_effect = [
            {"cssVisualViewport": {"clientWidth": 400, "clientHeight": 800}},
            {}, {"backendNodeId": 42},
        ]
        with patch("ond_probe.nl_agent.PureAXEngine", return_value=AsyncMock()) as engine:
            engine.return_value.snapshot.return_value = [
                AXNodeInfo("1", 42, "button", "닫기", ancestors=[("dialog", "안내")]),
            ]
            engine.return_value.get_box.return_value = AXBox(80, 380, 120, 420)
            action, hit = await resolve_point_to_ax_query(self.session, .25, .5)
        self.assertEqual((hit["x"], hit["y"]), (100, 400))
        self.assertEqual(action["within"], {"role": "dialog", "name": "안내"})
        self.assertEqual(action["name"], "닫기")

    async def test_incomplete_goal_does_not_write_model(self):
        self.runner.ax.snapshot.return_value = []
        self.runner.ax.dump_pretty.return_value = []
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "unfinished.json"
            result = await self.runner.run("비로그인으로 112 시트 열어봐", save_model_path=path)
            self.assertFalse(result["completed"])
            self.assertIsNone(result["savedModelPath"])
            self.assertFalse(path.exists())

    async def test_goal_cannot_succeed_without_input(self):
        with self.assertRaises(ValueError):
            await self.runner.run("  ")
        self.session.page.goto.assert_not_awaited()

    async def test_splash_occlusion_retries_only_before_click_dispatch(self):
        action = {"role": "button", "name": "112 신고"}
        self.runner.ax.click.side_effect = [RuntimeError("다른 레이어에 가려져 있습니다."), action]
        self.assertEqual(await self.runner._click_when_ready(action), action)
        self.assertEqual(self.runner.ax.click.await_count, 2)
        self.runner.ax.click.side_effect = RuntimeError("dispatch error")
        with self.assertRaisesRegex(RuntimeError, "dispatch error"):
            await self.runner._click_when_ready(action)
        self.assertEqual(self.runner.ax.click.await_count, 3)
