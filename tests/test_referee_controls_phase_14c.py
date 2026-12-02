"""Phase 14.C: referee-window transport rebuild.

Covers the widget-level contract for the rebuilt
`RefereeControlsWidget`:

- Play/Pause is double width, 2x shares a row with Rewind, and the
  fixed slow-motion buttons are gone (the inch buttons cover them).
- Rewind button label reflects `rewind_seconds`.
- Pause label flips between Play and Pause based on `playback_rate`.

Phase 14.F removed the `ScrubberSlider`; the jog wheel that replaced it
has since given way to the inch buttons (`test_inch_controls.py`). The
free-floating play-number badge was later removed (no chrome overlays
the video feed).
"""

from __future__ import annotations

import unittest

from PySide6.QtWidgets import QApplication

from app.ui.referee_controls_widget import RefereeControlsWidget


class _QtTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])


class RefereeControlsButtonSurfaceTests(_QtTestCase):
    def test_slow_motion_buttons_are_gone(self) -> None:
        controls = RefereeControlsWidget(button_height=72)
        for name in ("half_speed", "quarter_speed", "eighth_speed"):
            self.assertFalse(hasattr(controls, f"{name}_button"), name)
            self.assertFalse(hasattr(controls, f"{name}_requested"), name)

    def test_2x_emits_its_signal(self) -> None:
        controls = RefereeControlsWidget(button_height=72)
        emitted: list[str] = []
        controls.speed_2x_requested.connect(lambda: emitted.append("2x"))
        controls.speed_2x_button.clicked.emit()
        self.assertEqual(emitted, ["2x"])

    def test_play_is_double_width_above_2x_and_rewind_then_the_steps(self) -> None:
        controls = RefereeControlsWidget(button_height=72)
        layout = controls.layout()

        def cell(button):
            row, column, _rows, columns = layout.getItemPosition(layout.indexOf(button))
            return row, column, columns

        self.assertEqual(cell(controls.pause_button), (0, 0, 2))
        self.assertEqual(cell(controls.speed_2x_button), (1, 0, 1))
        self.assertEqual(cell(controls.rewind_button), (1, 1, 1))
        self.assertEqual(cell(controls.step_back_button), (2, 0, 1))
        self.assertEqual(cell(controls.step_forward_button), (2, 1, 1))

    def test_rewind_label_uses_configured_seconds(self) -> None:
        # Phase 14.C: the label is built from settings at construction
        # so a future tweak of `[replay] rewind_seconds` shows up in
        # the UI without code changes.
        controls = RefereeControlsWidget(button_height=72, rewind_seconds=5)
        self.assertEqual(controls.rewind_button.text(), "Rewind 5s")
        controls = RefereeControlsWidget(button_height=72, rewind_seconds=10)
        self.assertEqual(controls.rewind_button.text(), "Rewind 10s")

    def test_pause_label_flips_with_rate(self) -> None:
        controls = RefereeControlsWidget(button_height=72)
        # Active playback → Pause.
        controls.set_pause_label_for_rate(1.0)
        self.assertIn("Pause", controls.pause_button.text())
        # Paused (rate==0) → Play.
        controls.set_pause_label_for_rate(0.0)
        self.assertIn("Play", controls.pause_button.text())
        # Slow motion is still "advancing", so Pause.
        controls.set_pause_label_for_rate(0.25)
        self.assertIn("Pause", controls.pause_button.text())

    def test_2x_is_lit_only_at_2x(self) -> None:
        controls = RefereeControlsWidget(button_height=72)
        controls.set_active_rate(2.0)
        self.assertTrue(controls.speed_2x_button.is_active())
        for rate in (1.0, 0.5, 0.0):
            controls.set_active_rate(2.0)
            controls.set_active_rate(rate)
            self.assertFalse(controls.speed_2x_button.is_active(), rate)


if __name__ == "__main__":
    unittest.main()
