"""Referee-window "inch" controls: continuous frame-by-frame playback.

Each button plays the play under review one recorded frame at a time, N
frames a second, backward (left column) or forward (right column), until
another video control is used or the playhead reaches the end of the play
in that direction (`PlaybackController.start_inching`). The button that is
running stays lit (`set_active_inch`).

A button is labelled with its frame rate and, subdued, the speed that
works out to against the recording frame rate: "+2 (1/15x)" at 30 fps.

The whole block is gated on the challenge state, like the rest of the
referee transport.
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, QSize, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPaintEvent
from PySide6.QtWidgets import (
    QGridLayout,
    QLabel,
    QStyle,
    QStyleOptionButton,
    QStylePainter,
    QWidget,
)

from app.ui import theme
from app.ui.control_button import ControlButton, set_flexible_height


# Frames per second on offer, one row each, slowest first.
INCH_RATES = (2, 3, 5, 8, 10)
_BUTTON_FONT_PX = 18
_FRACTION_FONT_PX = 13
# How far the fraction is faded toward the button behind it (0..255).
_FRACTION_ALPHA = 150
# Between the rate and the fraction, and either side of the pair.
_LABEL_GAP = 4
_LABEL_MARGIN = 8
_SPACING = 6
_TITLE = "INCH · FRAMES/SEC"
# A true minus sign: the hyphen is too slight next to "+".
_MINUS = "−"


def speed_fraction(frames_per_second: int, recording_fps: float) -> str:
    """The playback speed of an inch rate, to the nearest "1/N"."""
    denominator = max(1, round(recording_fps / abs(frames_per_second)))
    return "(1x)" if denominator == 1 else f"(1/{denominator}x)"


class InchButton(ControlButton):
    """A `ControlButton` whose label ends in a smaller, fainter fraction.

    `QPushButton` draws its text in one font and color, so the label is
    painted here; `text()` still holds the whole of it.
    """

    def __init__(self, rate_text: str, fraction_text: str, parent: QWidget) -> None:
        super().__init__(f"{rate_text} {fraction_text}", parent, font_px=_BUTTON_FONT_PX)
        self.rate_text = rate_text
        self.fraction_text = fraction_text

    def fraction_color(self) -> QColor:
        color = self.text_color()
        color.setAlpha(_FRACTION_ALPHA)
        return color

    def _fonts(self) -> tuple[QFont, QFont]:
        rate_font = QFont(self.font())
        rate_font.setPixelSize(_BUTTON_FONT_PX)
        rate_font.setWeight(QFont.Weight.Bold)
        fraction_font = QFont(self.font())
        fraction_font.setPixelSize(_FRACTION_FONT_PX)
        fraction_font.setWeight(QFont.Weight.Normal)
        return rate_font, fraction_font

    def _label_widths(self) -> tuple[int, int]:
        rate_font, fraction_font = self._fonts()
        return (
            QFontMetrics(rate_font).horizontalAdvance(self.rate_text),
            QFontMetrics(fraction_font).horizontalAdvance(self.fraction_text),
        )

    def sizeHint(self) -> QSize:
        width = sum(self._label_widths()) + _LABEL_GAP + _LABEL_MARGIN
        return QSize(width, super().sizeHint().height())

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QStylePainter(self)
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.text = ""
        # Background and border as the stylesheet draws them for this state.
        painter.drawControl(QStyle.ControlElement.CE_PushButton, option)

        rate_font, fraction_font = self._fonts()
        rate_width, fraction_width = self._label_widths()
        metrics = QFontMetrics(rate_font)
        left = (self.width() - rate_width - _LABEL_GAP - fraction_width) / 2
        # One baseline for both, centred on the larger text.
        baseline = (self.height() + metrics.ascent() - metrics.descent()) / 2
        painter.setFont(rate_font)
        painter.setPen(self.text_color())
        painter.drawText(QPointF(left, baseline), self.rate_text)
        painter.setFont(fraction_font)
        painter.setPen(self.fraction_color())
        painter.drawText(
            QPointF(left + rate_width + _LABEL_GAP, baseline), self.fraction_text
        )


class InchControlsWidget(QWidget):
    """Two columns of rate buttons: backward on the left, forward on the right."""

    # Signed frames per second; negative plays backward.
    inch_requested = Signal(int)

    def __init__(
        self,
        button_height: int,
        *,
        recording_fps: float,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._buttons: dict[int, InchButton] = {}

        self.title_label = QLabel(_TITLE, self)
        self.title_label.setStyleSheet(
            f"QLabel {{ color: {theme.TEXT_MUTED}; font-size: 12px; font-weight: 600;"
            " letter-spacing: 1.5px; }"
        )
        self.title_label.ensurePolished()
        title_height = self.title_label.sizeHint().height()
        self.title_label.setFixedHeight(title_height)

        layout = QGridLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(_SPACING)
        layout.setColumnStretch(0, 1)
        layout.setColumnStretch(1, 1)
        layout.addWidget(self.title_label, 0, 0, 1, 2)
        for row, rate in enumerate(INCH_RATES, start=1):
            for column, frames_per_second in enumerate((-rate, rate)):
                sign = _MINUS if frames_per_second < 0 else "+"
                fraction = speed_fraction(frames_per_second, recording_fps)
                button = InchButton(f"{sign}{rate}", fraction, self)
                set_flexible_height(button, button_height)
                direction = "backward" if frames_per_second < 0 else "forward"
                button.setToolTip(f"Play {direction}, {rate} frames per second")
                button.clicked.connect(
                    lambda _checked=False, fps=frames_per_second: self.inch_requested.emit(fps)
                )
                layout.addWidget(button, row, column)
                self._buttons[frames_per_second] = button
        # No taller than its buttons at full size, so spare height in the
        # rail is not spread between the rows.
        self.setMaximumHeight(
            title_height + len(INCH_RATES) * (button_height + _SPACING)
        )

        # Disabled until a challenge opens, like the rest of the transport.
        self.set_transport_enabled(False)

    def button(self, frames_per_second: int) -> InchButton:
        return self._buttons[frames_per_second]

    def buttons(self) -> list[InchButton]:
        return list(self._buttons.values())

    def set_transport_enabled(self, active: bool) -> None:
        for button in self._buttons.values():
            button.setEnabled(active)

    def set_active_inch(self, frames_per_second: int) -> None:
        """Light the button for the rate now running; 0 lights none."""
        for fps, button in self._buttons.items():
            button.set_active(fps == frames_per_second)
