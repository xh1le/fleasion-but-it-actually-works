"""The arms picker and the brighten controls in the Modifications tab."""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtWidgets import QApplication

from fleasion.cache.arms import CUSTOM, HIDDEN, PRESETS, ArmsChoice
from fleasion.gui import brighten_controls
from fleasion.gui.arms_picker import ArmsPicker
from fleasion.gui.brighten_controls import BrightenControls


@pytest.fixture
def config() -> SimpleNamespace:
    _app = QApplication.instance() or QApplication([])
    return SimpleNamespace(arms=ArmsChoice(), brighten_enabled=False, brighten_strength=40)


def _pick(picker: ArmsPicker, name: str) -> None:
    picker._presets.setCurrentIndex(picker._presets.findData(name))
    picker._on_preset()


def test_arms_are_picked_and_adjusted(config: SimpleNamespace) -> None:
    picker = ArmsPicker(config)  # type: ignore[arg-type]
    assert picker._presets.currentData() == ''
    assert picker._controls.isHidden()

    _pick(picker, 'outline')
    assert config.arms == ArmsChoice('outline', PRESETS['outline'])
    assert picker._controls.isHidden()

    # Custom starts from the preset and shows the settings
    _pick(picker, CUSTOM)
    assert config.arms == ArmsChoice(CUSTOM, PRESETS['outline'])
    assert not picker._controls.isHidden()
    picker._size.setValue(130)
    picker._size.setValue(100)
    picker.save()
    assert config.arms.name == CUSTOM
    assert not picker._controls.isHidden()

    _pick(picker, HIDDEN)
    assert config.arms == ArmsChoice(HIDDEN)
    assert picker._controls.isHidden()

    _pick(picker, '')
    assert config.arms == ArmsChoice()
    picker.deleteLater()


def test_brighten_controls(config: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    refused = {'now': False}
    monkeypatch.setattr(brighten_controls, 'screen_refused', lambda: refused['now'])
    controls = BrightenControls(config)  # type: ignore[arg-type]
    assert not controls._strength.isEnabled()

    controls._enabled.setChecked(True)
    controls._strength.setValue(75)
    assert config.brighten_enabled
    assert config.brighten_strength == 75
    assert controls._percent.text() == '75%'
    assert controls._refused.isHidden()

    refused['now'] = True
    controls.refresh()
    assert not controls._refused.isHidden()
    controls.deleteLater()
