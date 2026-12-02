"""The "are you sure" popup behind the Post-process & Exit link.

There is no way back once processing starts (recording stops, the feeds
are shut down and the app quits), so the safe choice is the big, default
button and "Process & Quit" is the small one.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.ui import theme

_RETURN_BUTTON_HEIGHT = 110
_PROCEED_BUTTON_HEIGHT = 34
_DIALOG_MIN_WIDTH = 480

_RETURN_BUTTON_STYLE = f"""
QPushButton {{
    background-color: {theme.ACCENT};
    color: #ffffff;
    border: 2px solid {theme.ACCENT};
    border-radius: 10px;
    font-size: 28px;
    font-weight: 700;
}}
QPushButton:focus {{ border-color: #ffffff; }}
QPushButton:pressed {{ background-color: #1857b8; }}
"""


class PostProcessConfirmDialog(QDialog):
    """Ask before Post-process & Exit. Accepted means go ahead."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        recording: bool = False,
        challenge_open: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Post-process & Exit")
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        # Blocks the operator window only: the referee window stays usable
        # while this is up, since nothing has been decided yet.
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.setMinimumWidth(_DIALOG_MIN_WIDTH)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 20)
        layout.setSpacing(14)

        lines = [
            "Process the recordings and quit?",
            "Live video stops while processing runs, and the app closes "
            "when it finishes.",
        ]
        if recording:
            lines.append("A game is still recording. It will be stopped.")
        if challenge_open:
            lines.append(
                "A challenge is still open. Its details have not been saved "
                "and will be lost."
            )
        self.message_label = QLabel("\n\n".join(lines), self)
        self.message_label.setWordWrap(True)
        self.message_label.setStyleSheet("font-size: 15px;")
        layout.addWidget(self.message_label)

        self.return_button = QPushButton("Return to game", self)
        self.return_button.setMinimumHeight(_RETURN_BUTTON_HEIGHT)
        self.return_button.setStyleSheet(_RETURN_BUTTON_STYLE)
        self.return_button.setDefault(True)
        self.return_button.clicked.connect(self.reject)
        layout.addWidget(self.return_button)

        # "&&" is how Qt draws a literal ampersand.
        self.proceed_button = QPushButton("Process && Quit", self)
        self.proceed_button.setFixedHeight(_PROCEED_BUTTON_HEIGHT)
        # Never the Enter-key button, even while it has the focus.
        self.proceed_button.setAutoDefault(False)
        self.proceed_button.clicked.connect(self.accept)
        proceed_row = QHBoxLayout()
        proceed_row.addStretch(1)
        proceed_row.addWidget(self.proceed_button)
        # Kept well apart from the big button so a stray tap can't land on it.
        layout.addSpacing(18)
        layout.addLayout(proceed_row)

        self.return_button.setFocus()


def confirm_post_process(
    parent: QWidget, *, recording: bool, challenge_open: bool
) -> bool:
    """Show the popup; True only when the operator picks "Process & Quit".

    Escape, Enter and the title-bar close button all return to the game.
    """
    dialog = PostProcessConfirmDialog(
        parent, recording=recording, challenge_open=challenge_open
    )
    try:
        return dialog.exec() == QDialog.DialogCode.Accepted
    finally:
        dialog.deleteLater()
