"""Referee inch controls: continuous frame-by-frame playback.

Covers the controller (`start_inching` and what ends it), the button
block, and how the referee window wires the two together.
"""

from __future__ import annotations

import dataclasses
import unittest
from unittest import mock

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from app.config.settings import AppSettings
from app.core.app_state import UiState
from app.core.models import FeedDefinition, PlaybackMode
from app.core.recording_state import RecordingState
from app.core.replay_state import ReplayState
from app.ui.inch_controls_widget import (
    INCH_RATES,
    InchControlsWidget,
    speed_fraction,
)
from app.ui.main_window import MainWindow
# The module, not the class: a TestCase imported by name is collected again.
from tests import test_playback_controller as controller_tests


_FRAME_NS = 100_000_000  # the 10 fps fixture of StepFramesTests
_CLIP_START = 8_000_000_000
_CLIP_END = 16_000_000_000


class InchingControllerTests(unittest.TestCase):
    """Uses the 0..20 s, 10 fps fixture of `StepFramesTests`.

    Ticks are driven by hand (`_tick`), so nothing depends on wall time
    except the one test that checks the timer really fires.
    """

    @classmethod
    def setUpClass(cls) -> None:
        # A QApplication, not the QCoreApplication the controller tests use:
        # the widget tests below need one and a process gets only one.
        cls._app = QApplication.instance() or QApplication([])

    # Borrow the fixture without re-running StepFramesTests' own cases.
    _FRAME_PERIOD_NS = _FRAME_NS
    setUp = controller_tests.StepFramesTests.setUp
    tearDown = controller_tests.StepFramesTests.tearDown
    _build_controller = controller_tests.StepFramesTests._build_controller
    _force_recording_state = controller_tests.StepFramesTests._force_recording_state
    _enter_paused_at = controller_tests.StepFramesTests._enter_paused_at

    def _tick(self, count: int = 1) -> None:
        for _ in range(count):
            self.controller._on_inch_timer_tick()

    def _position(self) -> int:
        position = self.controller.get_playback_session_time_ns()
        assert position is not None
        return position

    def _assert_running(self, frames_per_second: int) -> None:
        state = self.controller.get_state()
        self.assertEqual(state.inch_frames_per_second, frames_per_second)
        self.assertTrue(self.controller._inch_timer.isActive())
        self.assertEqual(state.current_playback_mode, PlaybackMode.REPLAY)
        self.assertFalse(self.controller._replay_timer.isActive())

    def _assert_not_inching(self) -> None:
        self.assertEqual(self.controller.get_state().inch_frames_per_second, 0)
        self.assertFalse(self.controller._inch_timer.isActive())

    def _assert_held(self) -> None:
        self._assert_not_inching()
        self.assertEqual(self.controller.replay_state.state, ReplayState.PAUSED)
        self.assertEqual(
            self.controller.get_state().current_playback_mode, PlaybackMode.PAUSED
        )

    # -- running ---------------------------------------------------------

    def test_forward_steps_at_once_then_one_frame_per_tick(self) -> None:
        self._enter_paused_at(10_000_000_000)
        self.controller.start_inching(3)
        self._assert_running(3)
        self.assertEqual(self._position(), 10_000_000_000 + _FRAME_NS)
        self._tick(4)
        self.assertEqual(self._position(), 10_000_000_000 + 5 * _FRAME_NS)
        self._assert_running(3)

    def test_backward_retreats_one_frame_per_tick(self) -> None:
        self._enter_paused_at(10_000_000_000)
        self.controller.start_inching(-5)
        self._tick(2)
        self.assertEqual(self._position(), 10_000_000_000 - 3 * _FRAME_NS)
        self._assert_running(-5)
        self.assertIn("Inching -5 frames/s", self.status_messages)

    def test_the_tick_rate_is_the_button_rate(self) -> None:
        self._enter_paused_at(10_000_000_000)
        for rate in INCH_RATES:
            for fps in (rate, -rate):
                self.controller.start_inching(fps)
                self.assertEqual(self.controller._inch_timer.interval(), round(1000 / rate))

    def test_the_timer_drives_it(self) -> None:
        self._enter_paused_at(10_000_000_000)
        self.controller.start_inching(10)
        QTest.qWait(500)
        self.controller.pause_playback()
        # 1 at once + about 5 ticks; generous either way for a busy machine.
        frames = round((self._position() - 10_000_000_000) / _FRAME_NS)
        self.assertGreaterEqual(frames, 4)
        self.assertLessEqual(frames, 8)

    def test_another_rate_takes_over(self) -> None:
        self._enter_paused_at(10_000_000_000)
        self.controller.start_inching(8)
        self.controller.start_inching(-3)
        self._assert_running(-3)
        self.assertEqual(self._position(), 10_000_000_000)  # +1 then -1

    def test_pressing_the_running_rate_again_changes_nothing(self) -> None:
        self._enter_paused_at(10_000_000_000)
        self.controller.start_inching(8)
        before = self._position()
        self.controller.start_inching(8)
        self.assertEqual(self._position(), before)
        self._assert_running(8)

    def test_starting_from_1x_replay_stops_the_replay_clock(self) -> None:
        self._force_recording_state()
        self.controller.rewind_configured_seconds()
        self.assertTrue(self.controller._replay_timer.isActive())
        self.controller.start_inching(3)
        self._assert_running(3)

    def test_zero_does_nothing(self) -> None:
        self._enter_paused_at(10_000_000_000)
        self.controller.start_inching(0)
        self._assert_not_inching()
        self.assertEqual(self._position(), 10_000_000_000)

    # -- ends of the play -------------------------------------------------

    def test_holds_at_the_end_of_the_play(self) -> None:
        self._enter_paused_at(_CLIP_END - 3 * _FRAME_NS)
        self.controller.set_clip_bounds(_CLIP_START, _CLIP_END)
        self.controller.start_inching(10)
        self._tick(10)
        self.assertEqual(self._position(), _CLIP_END)
        self._assert_held()
        self.assertIn("Held at end of play (challenge)", self.status_messages)

    def test_holds_at_the_start_of_the_play(self) -> None:
        self._enter_paused_at(_CLIP_START + 3 * _FRAME_NS)
        self.controller.set_clip_bounds(_CLIP_START, _CLIP_END)
        self.controller.start_inching(-10)
        self._tick(10)
        self.assertEqual(self._position(), _CLIP_START)
        self._assert_held()
        self.assertIn("Held at start of play (challenge)", self.status_messages)

    def test_backward_at_the_start_of_the_play_never_starts(self) -> None:
        self._force_recording_state()
        self.controller.replay_current_play(_CLIP_START, _CLIP_END)
        self.controller.start_inching(-3)
        self.assertEqual(self._position(), _CLIP_START)
        self._assert_held()

    def test_forward_from_the_start_of_the_play_runs(self) -> None:
        self._force_recording_state()
        self.controller.replay_current_play(_CLIP_START, _CLIP_END)
        self.controller.start_inching(3)
        self.assertEqual(self._position(), _CLIP_START + _FRAME_NS)
        self._assert_running(3)

    def test_holds_at_the_start_of_the_recording(self) -> None:
        self._enter_paused_at(2 * _FRAME_NS)
        self.controller.start_inching(-10)
        self._tick(5)
        self.assertEqual(self._position(), 0)
        self._assert_held()

    def test_forward_waits_at_the_live_edge(self) -> None:
        # No fence: reaching the newest recorded frame is not the end of
        # anything, more is on its way.
        self._enter_paused_at(20_000_000_000 - 2 * _FRAME_NS)
        self.controller.start_inching(8)
        self._tick(6)
        self.assertEqual(self._position(), 20_000_000_000)
        self._assert_running(8)

    # -- every other control ends it --------------------------------------

    def test_other_transport_controls_end_it(self) -> None:
        actions = {
            "pause": lambda c: c.pause_playback(),
            "rewind": lambda c: c.rewind_configured_seconds(),
            "2x": lambda c: c.set_playback_rate(2.0),
            "half": lambda c: c.set_playback_rate(0.5),
            "step button": lambda c: c.step_frames_button(1),
            "seek": lambda c: c.seek_to_session_time(12_000_000_000),
            "play selector": lambda c: c.replay_current_play(_CLIP_START, _CLIP_END),
            "jump to live": lambda c: c.jump_to_live(),
            "source lost": lambda c: c.set_source_lost(),
        }
        self._force_recording_state()
        for name, action in actions.items():
            with self.subTest(action=name):
                self.controller.jump_to_live()
                self.controller.set_source_connected()
                self.controller.clear_clip_bounds()
                self._enter_paused_at(10_000_000_000)
                self.controller.start_inching(3)
                self._assert_running(3)
                action(self.controller)
                self._assert_not_inching()
                before = self.controller.get_playback_session_time_ns()
                self._tick()  # a tick left in the queue must do nothing
                self.assertEqual(self.controller.get_playback_session_time_ns(), before)

    def test_a_seek_bar_drag_leaves_it_stopped(self) -> None:
        self._enter_paused_at(10_000_000_000)
        self.controller.start_inching(3)
        self.controller.begin_jog()
        self.controller.seek_to_session_time(12_000_000_000)
        self.controller.end_jog()
        self._assert_held()

    def test_the_recording_stopping_ends_it(self) -> None:
        self._enter_paused_at(10_000_000_000)
        self.controller.start_inching(3)
        self.recording_manager.recording_state.force(RecordingState.NOT_RECORDING)
        self.controller.refresh_recording_state()
        self._assert_not_inching()

    def test_shutdown_ends_it(self) -> None:
        self._enter_paused_at(10_000_000_000)
        self.controller.start_inching(3)
        self.controller.shutdown()
        self.assertFalse(self.controller._inch_timer.isActive())
        self.controller.start_inching(5)
        self.assertFalse(self.controller._inch_timer.isActive())

    # -- gating ------------------------------------------------------------

    def test_refused_when_not_recording(self) -> None:
        self.controller.start_inching(3)
        self._assert_not_inching()
        self.assertIsNone(self.controller.get_playback_session_time_ns())

    def test_refused_on_the_live_only_output(self) -> None:
        live_only = self._build_controller(live_only=True)
        try:
            live_only.start_inching(3)
            self.assertFalse(live_only._inch_timer.isActive())
        finally:
            live_only.shutdown()


class InchControlsWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.widget = InchControlsWidget(button_height=72, recording_fps=30.0)
        self.addCleanup(self.widget.deleteLater)

    def test_minus_on_the_left_plus_on_the_right_one_row_per_rate(self) -> None:
        layout = self.widget.layout()
        expected = ((2, 15), (3, 10), (5, 6), (8, 4), (10, 3))
        for row, (rate, denominator) in enumerate(expected, start=1):
            left = layout.itemAtPosition(row, 0).widget()
            right = layout.itemAtPosition(row, 1).widget()
            self.assertEqual(
                (left.text(), right.text()),
                (f"−{rate} (1/{denominator}x)", f"+{rate} (1/{denominator}x)"),
            )

    def test_the_fraction_follows_the_recording_frame_rate(self) -> None:
        self.assertEqual(speed_fraction(2, 60.0), "(1/30x)")
        self.assertEqual(speed_fraction(-10, 60.0), "(1/6x)")
        self.assertEqual(speed_fraction(2, 29.97), "(1/15x)")
        self.assertEqual(speed_fraction(10, 10.0), "(1x)")

    def test_the_fraction_is_subdued_in_every_state(self) -> None:
        button = self.widget.button(5)
        for enabled, active in ((False, False), (True, False), (True, True)):
            with self.subTest(enabled=enabled, active=active):
                button.setEnabled(enabled)
                button.set_active(active)
                rate, fraction = button.text_color(), button.fraction_color()
                self.assertEqual(fraction.rgb(), rate.rgb())
                self.assertLess(fraction.alpha(), rate.alpha())

    def test_each_button_asks_for_its_signed_rate(self) -> None:
        asked: list[int] = []
        self.widget.inch_requested.connect(asked.append)
        self.widget.set_transport_enabled(True)
        expected = [fps for rate in INCH_RATES for fps in (-rate, rate)]
        for fps in expected:
            self.widget.button(fps).click()
        self.assertEqual(asked, expected)

    def test_disabled_until_enabled(self) -> None:
        self.assertFalse(any(b.isEnabled() for b in self.widget.buttons()))
        self.widget.set_transport_enabled(True)
        self.assertTrue(all(b.isEnabled() for b in self.widget.buttons()))

    def test_only_the_running_rate_is_lit(self) -> None:
        self.widget.set_active_inch(-8)
        self.assertEqual(
            [fps for fps in (-8, 8, -3) if self.widget.button(fps).is_active()], [-8]
        )
        self.widget.set_active_inch(0)
        self.assertFalse(any(b.is_active() for b in self.widget.buttons()))


class RefereeWindowInchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def _window(self, role: str = "referee") -> MainWindow:
        controller = mock.Mock()
        controller.get_state.return_value = UiState()
        renderer = mock.Mock()
        renderer.widgets_by_feed_id = {}
        feeds = [
            FeedDefinition(feed_id=f"feed_{i}", display_name=str(i), source_kind="synthetic")
            for i in range(3)
        ]
        window = MainWindow(
            settings=AppSettings(),
            controller=controller,
            output_renderer=renderer,
            feeds=feeds,
            controls_role=role,
            live_only_window=(role == "operator"),
            show_diagnostics=False,
        )
        self.addCleanup(window.deleteLater)
        return window

    def test_only_the_referee_window_has_the_block(self) -> None:
        self.assertIsNotNone(self._window("referee").inch_controls)
        self.assertIsNone(self._window("operator").inch_controls)

    def test_the_scrub_wheel_is_gone(self) -> None:
        self.assertFalse(hasattr(self._window(), "jog_wheel"))

    def test_a_button_starts_inching(self) -> None:
        window = self._window()
        window._set_referee_transport_enabled(True)
        window.inch_controls.button(-10).click()
        window._controller.start_inching.assert_called_once_with(-10)

    @staticmethod
    def _stopped_clock_state(inch_frames_per_second: int) -> UiState:
        """The playback rate is 0 while inching, as it is when paused."""
        state = UiState(inch_frames_per_second=inch_frames_per_second)
        state.playback_overlay = dataclasses.replace(
            state.playback_overlay, playback_rate=0.0
        )
        return state

    def test_state_lights_the_running_rate_and_offers_pause(self) -> None:
        window = self._window()
        window._render_state(self._stopped_clock_state(5))
        self.assertTrue(window.inch_controls.button(5).is_active())
        self.assertIn("Pause", window.referee_controls.pause_button.text())
        window._render_state(self._stopped_clock_state(0))
        self.assertFalse(window.inch_controls.button(5).is_active())
        self.assertIn("Play", window.referee_controls.pause_button.text())

    def test_the_pause_button_pauses_rather_than_plays_while_inching(self) -> None:
        window = self._window()
        window._controller.get_state.return_value = self._stopped_clock_state(5)
        window._on_pause_button_pressed()
        window._controller.pause_playback.assert_called_once_with()
        window._controller.set_playback_rate.assert_not_called()

    def test_every_button_fits_the_default_and_a_short_window(self) -> None:
        for height in (720, 860, 1040):
            with self.subTest(height=height):
                window = self._window()
                window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
                window.resize(1280, height)
                window.show()
                QApplication.processEvents()
                self.assertEqual(window.height(), height)
                buttons = window.inch_controls.buttons() + [
                    window.referee_controls.pause_button,
                    window.referee_controls.step_back_button,
                ]
                for button in buttons:
                    self.assertGreaterEqual(button.height(), 40)
                    self.assertLessEqual(button.height(), 72)
                    self.assertTrue(button.parentWidget().rect().contains(button.geometry()))
                rail = window.inch_controls.parentWidget()
                self.assertLessEqual(window._status_bar.geometry().bottom(), rail.height())
                self.assertLessEqual(
                    window.referee_controls.geometry().bottom(),
                    window.inch_controls.geometry().top(),
                )
                window.close()


if __name__ == "__main__":
    unittest.main()
