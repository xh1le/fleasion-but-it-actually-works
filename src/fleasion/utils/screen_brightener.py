"""Brighten dark areas of the screen while Roblox is the window in front.

Roblox offers no way to change a game's lighting from outside, so this changes
the brightness curve of the monitor instead: black and white stay, what lies
between gets lighter. Nothing of Roblox is touched. Windows only.
"""

from __future__ import annotations

import ctypes
import json
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

from . import log_buffer
from .paths import CONFIG_DIR, ROBLOX_PROCESS

if TYPE_CHECKING:
    from collections.abc import Callable

    type Ramp = tuple[int, ...]

_POLL_SECONDS = 0.4
_LEVELS = 256
_CHANNELS = 3
_FULL = 65535
# Exponent at full strength; Windows refuses curves much steeper than this
_STRONGEST = 2.6
# Original curves of changed monitors, to put back if Fleasion was killed
_RESTORE_FILE = CONFIG_DIR / 'screen_curves.json'


# Set while a monitor does not accept a brighter curve, for the window to say so
_refused = threading.Event()


def screen_refused() -> bool:
    """Return whether the monitor did not accept a brighter curve."""
    return _refused.is_set()


class BrightenSettings(Protocol):
    """The settings this reads."""

    @property
    def brighten_enabled(self) -> bool: ...

    @property
    def brighten_strength(self) -> int: ...


def brightened(level: float, strength: int) -> float:
    """Return how light a level from 0 to 1 gets at a strength from 0 to 100."""
    exponent = 1 + (_STRONGEST - 1) * min(max(strength, 0), 100) / 100
    return min(max(level, 0.0), 1.0) ** (1 / exponent)


def brightened_ramp(original: Ramp, strength: int) -> Ramp:
    """Return a monitor's own curve with dark levels made lighter."""
    ramp: list[int] = []
    for channel in range(_CHANNELS):
        own = original[channel * _LEVELS : (channel + 1) * _LEVELS]
        for level in range(_LEVELS):
            place = brightened(level / (_LEVELS - 1), strength) * (_LEVELS - 1)
            below = min(int(place), _LEVELS - 2)
            value = own[below] + (own[below + 1] - own[below]) * (place - below)
            # Windows rejects the whole curve when one step is further off than this
            ramp.append(min(round(value), level * 257 + 32000, _FULL))
    return tuple(ramp)


class _Screen:
    """The Windows calls: which monitor Roblox is in front on, and its curve."""

    def __init__(self) -> None:
        from ctypes import wintypes

        windll = cast('Any', ctypes).windll
        self._user32 = windll.LoadLibrary('user32')
        self._gdi32 = windll.LoadLibrary('gdi32')
        self._user32.GetForegroundWindow.restype = wintypes.HWND
        self._user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        self._user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        self._user32.MonitorFromWindow.restype = wintypes.HMONITOR
        self._user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.c_void_p]
        self._gdi32.CreateDCW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            ctypes.c_void_p,
        ]
        self._gdi32.CreateDCW.restype = wintypes.HDC
        self._gdi32.DeleteDC.argtypes = [wintypes.HDC]
        self._gdi32.GetDeviceGammaRamp.argtypes = [wintypes.HDC, ctypes.c_void_p]
        self._gdi32.SetDeviceGammaRamp.argtypes = [wintypes.HDC, ctypes.c_void_p]

        class MonitorInfo(ctypes.Structure):
            _fields_ = (
                ('size', wintypes.DWORD),
                ('monitor', wintypes.RECT),
                ('work', wintypes.RECT),
                ('flags', wintypes.DWORD),
                ('device', wintypes.WCHAR * 32),
            )

        self._info_type = MonitorInfo
        self._dword = wintypes.DWORD
        # Process names do not change, and asking for one is the slow part
        self._last_process: tuple[int, bool] = (0, False)

    def monitor(self, window: int | None = None) -> str:
        """Return the device name of the monitor a window is on, by default the main one."""
        nearest, primary = 2, 1
        handle = self._user32.MonitorFromWindow(window, nearest if window else primary)
        info = self._info_type()
        info.size = ctypes.sizeof(info)
        if not handle or not self._user32.GetMonitorInfoW(handle, ctypes.byref(info)):
            return ''
        return str(info.device)

    def roblox_monitor(self) -> str:
        """Return the monitor Roblox is in front on, or an empty string."""
        window = self._user32.GetForegroundWindow()
        if not window:
            return ''
        pid = self._dword()
        self._user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
        if pid.value != self._last_process[0]:
            self._last_process = (pid.value, _is_roblox(pid.value))
        return self.monitor(window) if self._last_process[1] else ''

    def read(self, device: str) -> Ramp | None:
        """Return a monitor's curve."""
        curve = (ctypes.c_uint16 * (_LEVELS * _CHANNELS))()
        return tuple(curve) if self._call('GetDeviceGammaRamp', device, curve) else None

    def write(self, device: str, ramp: Ramp) -> bool:
        """Set a monitor's curve; return whether Windows took it."""
        curve = (ctypes.c_uint16 * (_LEVELS * _CHANNELS))(*ramp)
        return self._call('SetDeviceGammaRamp', device, curve)

    def _call(self, name: str, device: str, curve: object) -> bool:
        context = self._gdi32.CreateDCW(device, device, None, None)
        if not context:
            return False
        try:
            return bool(getattr(self._gdi32, name)(context, ctypes.byref(cast('Any', curve))))
        finally:
            self._gdi32.DeleteDC(context)


def _is_roblox(pid: int) -> bool:
    from .platform_windows import _query_exe_path  # pyright: ignore[reportPrivateUsage]

    path = _query_exe_path(pid)
    return path is not None and Path(path).name.casefold() == ROBLOX_PROCESS.casefold()


class ScreenBrightener:
    """Watches which window is in front and changes its monitor's curve to match."""

    def __init__(
        self, settings: BrightenSettings, make_screen: Callable[[], Any] = _Screen
    ) -> None:
        self._settings = settings
        self._make_screen = make_screen
        self._screen: Any = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        # The brightened monitor, its own curve and the strength in use
        self._active: tuple[str, Ramp, int] | None = None

    def start(self) -> None:
        """Begin watching, on Windows."""
        if sys.platform != 'win32' or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name='FleasionBrighten', daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Put the monitor back and stop watching."""
        thread, self._thread = self._thread, None
        if thread is None:
            return
        self._stop.set()
        thread.join(timeout=3)

    def _run(self) -> None:
        try:
            self._screen = self._make_screen()
            self._recover()
            while not self._stop.is_set():
                self.update()
                self._stop.wait(_POLL_SECONDS)
        except Exception as exc:
            log_buffer.log('Brighten', f'Stopped: {type(exc).__name__}: {exc}')
        finally:
            self._restore()

    def update(self) -> None:
        """Bring the monitor in line with the settings and the window in front."""
        if self._screen is None:
            self._screen = self._make_screen()
        enabled = self._settings.brighten_enabled
        device = self._screen.roblox_monitor() if enabled else ''
        strength = self._settings.brighten_strength
        if self._active is not None and self._active[0] != device:
            self._restore()
        if not device or (self._active is not None and self._active[2] == strength):
            return
        original = self._active[1] if self._active is not None else self._screen.read(device)
        if original is None:
            self._refuse()
            return
        # Written down first, so a killed Fleasion never leaves the screen bright
        self._remember({device: list(original)})
        if self._screen.write(device, brightened_ramp(original, strength)):
            self._active = (device, original, strength)
            _refused.clear()
        else:
            self._remember({})
            self._refuse()

    @staticmethod
    def _refuse() -> None:
        if not _refused.is_set():
            log_buffer.log('Brighten', 'This screen does not allow changing its brightness curve')
        _refused.set()

    def _restore(self) -> None:
        if self._active is None:
            return
        device, original, _strength = self._active
        self._active = None
        if self._screen.write(device, original):
            self._remember({})

    def _recover(self) -> None:
        """Put back what a run that was killed left behind."""
        try:
            saved: Any = json.loads(_RESTORE_FILE.read_text(encoding='utf-8'))
        except OSError, ValueError:
            return
        if isinstance(saved, dict):
            for device, ramp in cast('dict[str, Any]', saved).items():
                if isinstance(ramp, list) and len(cast('list[Any]', ramp)) == _LEVELS * _CHANNELS:
                    self._screen.write(device, tuple(cast('list[int]', ramp)))
        self._remember({})

    @staticmethod
    def _remember(curves: dict[str, list[int]]) -> None:
        try:
            if curves:
                _RESTORE_FILE.write_text(json.dumps(curves), encoding='utf-8')
            else:
                _RESTORE_FILE.unlink(missing_ok=True)
        except OSError as exc:
            log_buffer.log('Brighten', f'Could not save the screen curve: {exc}')
