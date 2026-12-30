"""Controls that brighten dark maps by changing the screen while Roblox is in front."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QCheckBox, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from ..localization import tr
from ..utils.screen_brightener import screen_refused
from .arms_picker import QuietSlider

if TYPE_CHECKING:
    from ..config.manager import ConfigManager

_REFRESH_MS = 2000


class BrightenControls(QWidget):
    """A checkbox, how strong it is, and a note when the screen does not allow it."""

    def __init__(self, config: ConfigManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._config = config
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self._enabled = QCheckBox(tr('modifications.light.brighten'))
        self._enabled.setToolTip(tr('modifications.light.brighten_hint'))
        self._enabled.setChecked(config.brighten_enabled)
        self._enabled.toggled.connect(self._on_enabled)
        row.addWidget(self._enabled)
        self._strength = QuietSlider(1, 100)
        self._strength.setFixedWidth(260)
        self._strength.setValue(config.brighten_strength)
        self._strength.setEnabled(config.brighten_enabled)
        self._strength.valueChanged.connect(self._on_strength)
        row.addWidget(self._strength)
        self._percent = QLabel()
        row.addWidget(self._percent)
        row.addStretch()
        layout.addLayout(row)
        self._refused = QLabel(tr('modifications.light.refused'))
        self._refused.setWordWrap(True)
        self._refused.setStyleSheet('color: #e07a00;')
        layout.addWidget(self._refused)

        self._timer = QTimer(self)
        self._timer.setInterval(_REFRESH_MS)
        self._timer.timeout.connect(self.refresh)
        self._timer.start()
        self.refresh()

    def refresh(self) -> None:
        """Show the strength in use, and whether the screen takes it."""
        self._percent.setText(str(self._strength.value()) + tr('replacer.volume.suffix'))
        self._refused.setVisible(self._config.brighten_enabled and screen_refused())

    def _on_enabled(self, checked: bool) -> None:  # ruff: ignore[boolean-type-hint-positional-argument]
        self._config.brighten_enabled = checked
        self._strength.setEnabled(checked)
        self.refresh()

    def _on_strength(self, value: int) -> None:
        self._config.brighten_strength = value
        self.refresh()
