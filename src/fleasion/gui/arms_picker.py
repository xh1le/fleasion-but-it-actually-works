"""Picker for the first-person arms: ready-made looks, and settings for one's own."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QColor, QIcon, QPixmap, QWheelEvent
from PyQt6.QtWidgets import (
    QColorDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from ..cache.arms import (
    CHOICES,
    CUSTOM,
    HIDDEN,
    MAX_SIZE,
    MIN_SIZE,
    NORMAL,
    OWN_COLOR,
    PRESETS,
    RAINBOW,
    ArmsChoice,
    Look,
)
from ..localization import tr

if TYPE_CHECKING:
    from ..config.manager import ConfigManager

_PICK = 'pick'
# A drag passes many values, and each one saved makes the arms be redrawn
_SAVE_DELAY_MS = 400


def arm_labels() -> dict[str, str]:
    """Return the name shown for each choice."""
    return {
        NORMAL: tr('modifications.arms.normal'),
        HIDDEN: tr('modifications.arms.hidden'),
        'rainbow_clear': tr('modifications.arms.rainbow_clear'),
        'outline': tr('modifications.arms.outline'),
        'rainbow_outline': tr('modifications.arms.rainbow_outline'),
        'rainbow': tr('modifications.arms.rainbow'),
        'clear': tr('modifications.arms.clear'),
        'white': tr('modifications.arms.white'),
        'slim': tr('modifications.arms.slim'),
        CUSTOM: tr('modifications.arms.custom'),
    }


class QuietSlider(QSlider):
    """A slider that leaves the mouse wheel to the page it is on."""

    def __init__(self, low: int, high: int, parent: QWidget | None = None) -> None:
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.setRange(low, high)

    def wheelEvent(self, e: QWheelEvent | None) -> None:
        """Let the page scroll."""
        if e is not None:
            e.ignore()


class ArmsPicker(QWidget):
    """A dropdown of looks for the first-person arms; custom shows its settings below."""

    def __init__(self, config: ConfigManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # That module uses this one
        from .modifications_tab import DropdownComboBox

        self._config = config
        self._choice = config.arms
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(_SAVE_DELAY_MS)
        self._save_timer.timeout.connect(self.save)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self._presets = DropdownComboBox()
        self._presets.setToolTip(tr('modifications.arms.hint'))
        labels = arm_labels()
        for name in (*CHOICES, CUSTOM):
            self._presets.addItem(labels[name], name)
        self._presets.activated.connect(self._on_preset)
        row = QHBoxLayout()
        row.addWidget(self._presets)
        row.addStretch()
        layout.addLayout(row)

        self._controls = QWidget()
        grid = QGridLayout(self._controls)
        grid.setContentsMargins(0, 4, 0, 0)
        grid.setColumnStretch(4, 1)
        grid.setHorizontalSpacing(10)
        self._style = DropdownComboBox()
        self._style.addItem(tr('modifications.arms.style_solid'), 'solid')
        self._style.addItem(tr('modifications.arms.style_see_through'), 'see_through')
        self._style.addItem(tr('modifications.arms.style_outline'), 'outline')
        self._style.activated.connect(lambda: self._adjust(style=self._style.currentData()))
        self._color = DropdownComboBox()
        self._color.addItem(tr('modifications.arms.color_own'), OWN_COLOR)
        self._color.addItem(tr('modifications.arms.rainbow'), RAINBOW)
        self._color.addItem(tr('modifications.arms.color_pick'), _PICK)
        self._color.activated.connect(self._on_color)
        self._size = QuietSlider(MIN_SIZE, MAX_SIZE)
        self._size.valueChanged.connect(lambda value: self._adjust(size=value))
        self._strength = QuietSlider(1, 100)
        self._strength.valueChanged.connect(lambda value: self._adjust(strength=value))
        for slider in (self._size, self._strength):
            slider.setFixedWidth(260)
        self._strength_label = QLabel()
        grid.addWidget(QLabel(tr('modifications.arms.style')), 0, 0)
        grid.addWidget(self._style, 0, 1)
        grid.addWidget(QLabel(tr('modifications.arms.size')), 0, 2)
        grid.addWidget(self._size, 0, 3)
        grid.addWidget(QLabel(tr('modifications.arms.color')), 1, 0)
        grid.addWidget(self._color, 1, 1)
        grid.addWidget(self._strength_label, 1, 2)
        grid.addWidget(self._strength, 1, 3)
        layout.addWidget(self._controls)
        self._show_choice()

    def _show_choice(self) -> None:
        """Bring the dropdown and the settings in line with the choice."""
        look = self._choice.look
        # Choosing in code does not send activated
        self._presets.setCurrentIndex(self._presets.findData(self._choice.name))
        self._controls.setVisible(self._choice.name == CUSTOM)
        self._style.setCurrentIndex(self._style.findData(look.style))
        known = self._color.findData(look.color)
        picked = self._color.findData(_PICK)
        self._color.setCurrentIndex(known if known >= 0 else picked)
        swatch = QIcon()
        if known < 0:
            pixmap = QPixmap(16, 16)
            pixmap.fill(QColor(look.color))
            swatch = QIcon(pixmap)
        self._color.setItemIcon(picked, swatch)
        for slider, value in ((self._size, look.size), (self._strength, look.strength)):
            slider.blockSignals(True)
            slider.setValue(value)
            slider.blockSignals(False)
        varies = look.style != 'solid'
        self._strength.setVisible(varies)
        self._strength_label.setVisible(varies)
        self._strength_label.setText(
            tr('modifications.arms.line_width')
            if look.style == 'outline'
            else tr('modifications.arms.solidity')
        )

    def _on_preset(self) -> None:
        name = str(self._presets.currentData())
        if name == self._choice.name:
            return
        # Custom starts from the look chosen before it
        look = self._choice.look if name == CUSTOM else PRESETS.get(name, Look())
        self._choice = ArmsChoice(name, look)
        self._show_choice()
        self.save()

    def _on_color(self) -> None:
        color = self._color.currentData()
        if color == _PICK:
            look = self._choice.look
            start = QColor(look.color if look.color.startswith('#') else '#ff4fa3')
            picked = QColorDialog.getColor(start, self, tr('modifications.arms.color_pick'))
            if not picked.isValid():
                self._show_choice()
                return
            color = picked.name()
        self._adjust(color=color)

    def _adjust(self, **changes: str | int) -> None:
        self._choice = self._choice.adjusted(**changes)
        self._show_choice()
        self._save_timer.start()

    def save(self) -> None:
        """Store the choice, which makes the running service apply it."""
        self._save_timer.stop()
        if self._config.arms != self._choice:
            self._config.arms = self._choice
