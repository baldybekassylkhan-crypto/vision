"""Unit tests for Answer Pointer core logic."""

from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path
import random
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

from PIL import Image

# Provide lightweight stub modules if optional runtime packages aren't installed yet.
if "dotenv" not in sys.modules:
    dotenv_stub = types.ModuleType("dotenv")
    dotenv_stub.load_dotenv = lambda *args, **kwargs: False
    sys.modules["dotenv"] = dotenv_stub

import main  # noqa: E402


class ParseVisionResponseTests(unittest.TestCase):
    def test_parses_clean_json(self) -> None:
        raw = (
            '{"found": true, "question": "Capital of France?", '
            '"reasoning": "Paris is the capital of France.", '
            '"answer_text": "Paris", "box_2d": [200, 100, 260, 300]}'
        )
        result = main.parse_vision_response(raw)
        self.assertTrue(result.found)
        self.assertEqual(result.question, "Capital of France?")
        self.assertEqual(result.reasoning, "Paris is the capital of France.")
        self.assertEqual(result.answer_text, "Paris")
        self.assertEqual(result.box_2d, (200.0, 100.0, 260.0, 300.0))

    def test_parses_markdown_fenced_json(self) -> None:
        raw = '```json\n{"found": true, "question": "2+2?", "answer_text": "4", "box_2d": [500, 400, 550, 450]}\n```'
        result = main.parse_vision_response(raw)
        self.assertTrue(result.found)
        self.assertEqual(result.answer_text, "4")
        self.assertEqual(result.box_2d, (500.0, 400.0, 550.0, 450.0))

    def test_handles_not_found(self) -> None:
        raw = '{"found": false, "question": "", "answer_text": "", "box_2d": []}'
        result = main.parse_vision_response(raw)
        self.assertFalse(result.found)
        self.assertIsNone(result.box_2d)

    def test_clamps_and_orders_box(self) -> None:
        raw = '{"found": true, "question": "Q", "answer_text": "A", "box_2d": [900, 1200, -10, 100]}'
        result = main.parse_vision_response(raw)
        self.assertEqual(result.box_2d, (0.0, 100.0, 900.0, 1000.0))

    def test_rejects_malformed_json(self) -> None:
        with self.assertRaises(ValueError):
            main.parse_vision_response("not json at all")


class GeometryTests(unittest.TestCase):
    def test_box_to_screen_point_with_offset_monitor(self) -> None:
        monitor = {"left": -1920, "top": 0, "width": 1920, "height": 1080}
        # Center is (500, 500) -> middle of left monitor (-960, 540)
        x, y = main.box_to_screen_point((400, 400, 600, 600), monitor)
        self.assertEqual((x, y), (-960, 540))

    def test_box_to_screen_point_clamps_inside_monitor(self) -> None:
        monitor = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        x, y = main.box_to_screen_point((1000, 1000, 1000, 1000), monitor)
        self.assertEqual((x, y), (1919, 1079))

    def test_select_active_monitor_picks_cursor_display(self) -> None:
        monitors = [
            {"left": -1920, "top": 0, "width": 3840, "height": 1080},  # virtual
            {"left": 0, "top": 0, "width": 1920, "height": 1080},
            {"left": -1920, "top": 0, "width": 1920, "height": 1080},
        ]
        selected = main.select_active_monitor(monitors, (-500, 300))
        self.assertEqual(selected["left"], -1920)


class AppFlowTests(unittest.TestCase):
    def test_scan_moves_cursor_to_answer_center(self) -> None:
        fake_image = Image.new("RGB", (800, 600), color="white")
        fake_monitor = {"left": 0, "top": 0, "width": 2560, "height": 1440}

        class FakeAnalyzer:
            def analyze(self, image: Image.Image) -> main.VisionResult:
                return main.VisionResult(
                    found=True,
                    question="Test?",
                    answer_text="Option B",
                    box_2d=(250.0, 500.0, 350.0, 700.0),
                )

        config = main.AppConfig(api_key="test-key", show_toast=False)
        app = main.AnswerPointerApp(
            config=config,
            analyzer_factory=lambda cfg: FakeAnalyzer(),
        )

        moved_to: list[tuple[int, int, float]] = []
        with (
            patch.object(
                main,
                "capture_active_screen",
                return_value=(fake_image, fake_monitor),
            ),
            patch.object(
                main,
                "pick_natural_target_point",
                side_effect=lambda box, mon: main.box_to_screen_point(box, mon),
            ),
            patch.object(
                main,
                "move_cursor_smoothly",
                side_effect=lambda x, y, duration: moved_to.append((x, y, duration)),
            ),
        ):
            app._scan_lock.acquire()
            app._run_scan_locked()

        # Center of [250, 500, 350, 700] is (nx=0.6, ny=0.3) -> (1536, 432)
        self.assertEqual(moved_to, [(1536, 432, 0.25)])

    def test_missing_api_key_does_not_crash(self) -> None:
        config = main.AppConfig(api_key="", show_toast=False)
        app = main.AnswerPointerApp(config=config)
        app._scan_lock.acquire()
        app._run_scan_locked()
        # Lock should be released cleanly so later scans can still run.
        self.assertTrue(app._scan_lock.acquire(blocking=False))
        app._scan_lock.release()

    def test_duplicate_trigger_ignored_while_locked(self) -> None:
        config = main.AppConfig(api_key="test-key", show_toast=False)
        app = main.AnswerPointerApp(config=config)
        app._scan_lock.acquire()
        try:
            with patch.object(threading, "Thread") as thread_cls:
                app.trigger_scan()
                thread_cls.assert_not_called()
        finally:
            app._scan_lock.release()

    def test_default_config_disables_toast(self) -> None:
        with patch.dict("os.environ", {"API_KEY": "k"}, clear=True):
            with patch.object(main, "load_dotenv"):
                cfg = main.AppConfig.from_env()
        self.assertFalse(cfg.show_toast)


@dataclass(frozen=True)
class _FakeKey:
    vk: int
    char: str


class HotkeyTrackerTests(unittest.TestCase):
    def _make_tracker(self) -> tuple[main.CtrlShiftHotkeyTracker, list[str]]:
        events: list[str] = []
        tracker = main.CtrlShiftHotkeyTracker(
            ctrl_keys={"ctrl_l"},
            shift_keys={"shift_l"},
            on_scan=lambda: events.append("scan"),
            on_exit=lambda: events.append("exit"),
        )
        return tracker, events

    def test_ctrl_shift_tap_triggers_scan_once_on_release(self) -> None:
        tracker, events = self._make_tracker()
        tracker.on_press("ctrl_l")
        tracker.on_press("shift_l")
        self.assertEqual(events, [])
        tracker.on_release("shift_l")
        self.assertEqual(events, ["scan"])
        tracker.on_release("ctrl_l")
        self.assertEqual(events, ["scan"])

    def test_ctrl_shift_q_exits_without_triggering_scan(self) -> None:
        tracker, events = self._make_tracker()
        q_key = _FakeKey(vk=main.VK_Q, char="q")
        tracker.on_press("ctrl_l")
        tracker.on_press("shift_l")
        result = tracker.on_press(q_key)
        self.assertFalse(result)
        tracker.on_release(q_key)
        tracker.on_release("shift_l")
        tracker.on_release("ctrl_l")
        self.assertEqual(events, ["exit"])

    def test_ctrl_shift_other_key_does_not_trigger_scan(self) -> None:
        tracker, events = self._make_tracker()
        t_key = _FakeKey(vk=0x54, char="t")
        tracker.on_press("ctrl_l")
        tracker.on_press("shift_l")
        tracker.on_press(t_key)
        tracker.on_release(t_key)
        tracker.on_release("shift_l")
        tracker.on_release("ctrl_l")
        self.assertEqual(events, [])


class NaturalMovementTests(unittest.TestCase):
    def test_generate_human_path_ends_at_target_and_curves(self) -> None:
        rng = random.Random(42)
        path = main.generate_human_path(100, 100, 900, 500, steps=40, rng=rng)
        self.assertEqual(len(path), 40)
        self.assertEqual(path[-1], (900, 500))

        # Check at least one intermediate point deviates from the straight line.
        max_perp = 0.0
        dx, dy = 800.0, 400.0
        length = math.hypot(dx, dy)
        for px, py in path[:-1]:
            perp = abs((px - 100) * (-dy) + (py - 100) * dx) / length
            max_perp = max(max_perp, perp)
        self.assertGreater(max_perp, 2.0)

    def test_compute_natural_duration_scales_with_distance(self) -> None:
        short = main.compute_natural_duration(80.0, 0.25, rng=random.Random(1))
        long_ = main.compute_natural_duration(1200.0, 0.25, rng=random.Random(1))
        self.assertGreater(long_, short)
        self.assertEqual(main.compute_natural_duration(500.0, 0.0), 0.0)

    def test_pick_natural_target_point_stays_inside_box(self) -> None:
        monitor = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        box = (400.0, 300.0, 460.0, 500.0)
        rng = random.Random(7)
        for _ in range(25):
            x, y = main.pick_natural_target_point(box, monitor, rng=rng)
            self.assertTrue(576 <= x <= 960)
            self.assertTrue(432 <= y <= 497)


class VisionPipelineTests(unittest.TestCase):
    def test_encode_image_png_bytes_produces_valid_png(self) -> None:
        img = Image.new("RGB", (64, 32), color="blue")
        data = main.encode_image_png_bytes(img)
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_gemini_analyzer_falls_back_on_503(self) -> None:
        analyzer = main.GeminiVisionAnalyzer(
            api_key="test-key",
            model="gemini-3.5-flash",
            timeout_seconds=10.0,
            thinking_budget=1024,
        )
        calls: list[str] = []

        def fake_generate(model: str, contents: object, config: object) -> object:
            calls.append(model)
            if model == "gemini-3.5-flash":
                raise RuntimeError("503 UNAVAILABLE")
            return types.SimpleNamespace(
                text='{"found": true, "question": "Q", "reasoning": "R", "answer_text": "A", "box_2d": [10, 10, 20, 20]}'
            )

        analyzer._client = types.SimpleNamespace(
            models=types.SimpleNamespace(generate_content=fake_generate)
        )
        res = analyzer.analyze(Image.new("RGB", (100, 100), "white"))
        self.assertEqual(calls, ["gemini-3.5-flash", "gemini-3.5-flash-lite"])
        self.assertEqual(res.answer_text, "A")
        self.assertEqual(res.reasoning, "R")

    def test_save_env_config_creates_and_updates_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            example = tmp_dir / ".env.example"
            example.write_text("PROVIDER=gemini\nAPI_KEY=your_api_key_here\nSHOW_TOAST=false\n", encoding="utf-8")
            env_file = tmp_dir / ".env"

            with patch.dict("os.environ", {}, clear=True):
                main.save_env_config("openai", "sk-test-123", env_path=env_file, example_path=example)
                content = env_file.read_text(encoding="utf-8")
                self.assertIn("PROVIDER=openai", content)
                self.assertIn("API_KEY=sk-test-123", content)
                self.assertIn("SHOW_TOAST=false", content)
                self.assertEqual(os.environ.get("API_KEY"), "sk-test-123")


if __name__ == "__main__":
    unittest.main()
