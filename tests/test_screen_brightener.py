"""Brightening the screen while Roblox is in front, without touching a real screen."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from fleasion.utils import screen_brightener as brightener
from fleasion.utils.screen_brightener import ScreenBrightener, brightened, brightened_ramp

PLAIN = tuple(level * 257 for level in range(256)) * 3
MAIN, SECOND = r'\\.\DISPLAY1', r'\\.\DISPLAY2'


class _Screen:
    def __init__(self) -> None:
        self.front = ''
        self.curves = {MAIN: PLAIN, SECOND: PLAIN}
        self.accepts = True

    def roblox_monitor(self) -> str:
        return self.front

    def read(self, device: str):
        return self.curves[device]

    def write(self, device: str, ramp) -> bool:
        if self.accepts:
            self.curves[device] = tuple(ramp)
        return self.accepts


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(brightener, '_RESTORE_FILE', tmp_path / 'curves.json')
    brightener._refused.clear()
    screen = _Screen()
    settings = SimpleNamespace(brighten_enabled=True, brighten_strength=60)
    yield ScreenBrightener(settings, lambda: screen), screen, settings
    brightener._refused.clear()


def test_curve_lifts_dark_levels_only() -> None:
    assert brightened(0, 100) == 0
    assert brightened(1, 100) == 1
    assert brightened(0.1, 0) == pytest.approx(0.1)
    assert 0.1 < brightened(0.1, 30) < brightened(0.1, 100)
    ramp = brightened_ramp(PLAIN, 100)
    assert len(ramp) == len(PLAIN)
    assert ramp[0] == 0
    assert ramp[255] == 65535
    assert list(ramp[:256]) == sorted(ramp[:256])
    assert brightened_ramp(PLAIN, 0) == PLAIN


def test_only_while_roblox_is_in_front(setup) -> None:
    watcher, screen, _ = setup
    watcher.update()
    assert screen.curves[MAIN] == PLAIN

    screen.front = MAIN
    watcher.update()
    assert screen.curves[MAIN] == brightened_ramp(PLAIN, 60)
    assert screen.curves[SECOND] == PLAIN

    # Dragged to the other monitor
    screen.front = SECOND
    watcher.update()
    assert screen.curves[MAIN] == PLAIN
    assert screen.curves[SECOND] != PLAIN

    screen.front = ''
    watcher.update()
    assert screen.curves[SECOND] == PLAIN
    assert not brightener._RESTORE_FILE.exists()


def test_strength_starts_from_the_screens_own_curve(setup) -> None:
    watcher, screen, settings = setup
    screen.front = MAIN
    watcher.update()
    settings.brighten_strength = 20
    watcher.update()
    assert screen.curves[MAIN] == brightened_ramp(PLAIN, 20)

    settings.brighten_enabled = False
    watcher.update()
    assert screen.curves[MAIN] == PLAIN


def test_killed_fleasion_is_made_up_for(setup) -> None:
    watcher, screen, settings = setup
    screen.front = MAIN
    watcher.update()
    assert screen.curves[MAIN] != PLAIN

    later = ScreenBrightener(settings, lambda: screen)
    later._screen = screen
    later._recover()

    assert screen.curves[MAIN] == PLAIN
    assert not brightener._RESTORE_FILE.exists()


def test_screen_that_refuses(setup) -> None:
    watcher, screen, _ = setup
    screen.front, screen.accepts = MAIN, False
    watcher.update()
    assert brightener.screen_refused()
    assert not brightener._RESTORE_FILE.exists()

    screen.accepts = True
    watcher.update()
    assert not brightener.screen_refused()


def test_stopping_puts_the_screen_back(setup, monkeypatch: pytest.MonkeyPatch) -> None:
    watcher, screen, _ = setup
    monkeypatch.setattr(brightener.sys, 'platform', 'win32')
    monkeypatch.setattr(brightener, '_POLL_SECONDS', 0.01)
    screen.front = MAIN
    watcher.start()
    for _ in range(300):
        if screen.curves[MAIN] != PLAIN:
            break
        brightener.threading.Event().wait(0.01)
    assert screen.curves[MAIN] != PLAIN

    watcher.stop()

    assert screen.curves[MAIN] == PLAIN
