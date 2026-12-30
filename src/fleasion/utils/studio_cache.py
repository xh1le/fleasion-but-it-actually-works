"""Give Roblox Studio an asset cache of its own.

Studio and the player keep their assets in the same ``rbx-storage.db``. Two of
Roblox's own settings pick the folder of that cache, and Studio reads them from
the ``ClientAppSettings.json`` next to its exe. With them set, Studio's cache
moves to ``%TEMP%\\Roblox`` and the player's stays where it is, so the
replacements in the player's cache never reach Studio.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import sys
from pathlib import Path
from typing import cast

from .logging import log_buffer
from .paths import LOCAL_APPDATA, ROBLOX_STUDIO_PROCESS, STORAGE_DB

# 1, which Roblox sends to everyone, is LocalAppData and 0 the temp folder
SEPARATE_CACHE_FLAGS = {
    'FIntRbxStorageDBLocation': '0',
    'FIntRbxStorageFCLocation': '0',
}

_CLIENT_SETTINGS = Path('ClientSettings') / 'ClientAppSettings.json'
_PROGRAM_FILES = tuple(
    Path(folder)
    for variable in ('ProgramFiles(x86)', 'ProgramFiles')
    if (folder := os.environ.get(variable))
)

_FILE_READ_ATTRIBUTES = 0x80
_FILE_SHARE_ALL = 0x7
_OPEN_EXISTING = 3
_FILE_PROCESS_IDS_USING_FILE = 47
_MAX_PROCESSES = 1024

# Folders already reported as not writable
_reported: set[Path] = set()


def separate_studio_cache(enabled: bool) -> list[Path]:
    """Turn Studio's own cache on or off in every Studio install.

    Studio reads the settings when it starts, so an open one changes with its
    next start. Other flags in the file stay as they are.

    Parameters
    ----------
    enabled : bool
        Whether Studio gets a cache of its own.

    Returns
    -------
    list[Path]
        The Studio folders that were changed.
    """
    changed: list[Path] = []
    for folder in _studio_folders():
        try:
            if _set_flags(folder / _CLIENT_SETTINGS, enabled):
                changed.append(folder)
        except (OSError, ValueError) as exc:
            if folder not in _reported:
                _reported.add(folder)
                log_buffer.log('Studio', f'Could not change the settings in {folder}: {exc}')
    if changed:
        state = 'its own cache' if enabled else 'the same cache as the player again'
        names = ', '.join(folder.name for folder in changed)
        log_buffer.log('Studio', f'Studio uses {state} from its next start ({names})')
    return changed


def studio_shares_cache() -> bool:
    """Return whether an open Studio uses the player's cache."""
    if sys.platform != 'win32':
        from . import is_studio_running

        return is_studio_running()
    studios = _running_studios()
    if not studios:
        return False
    if any(exe is None or not _is_separate(exe.parent) for exe in studios.values()):
        return True
    # The settings may be newer than the open Studio, so look at what it really uses
    users: set[int] = set()
    for suffix in ('', '-wal', '-shm'):
        pids = _processes_using(Path(f'{STORAGE_DB}{suffix}'))
        if pids is None:
            return True
        users |= pids
    return not users.isdisjoint(studios)


def _running_studios() -> dict[int, Path | None]:
    """Return the exe path of every open Studio by process id."""
    if sys.platform != 'win32':
        return {}
    from .platform_windows import running_studio_exes

    return running_studio_exes()


def _studio_folders() -> list[Path]:
    """Return the folders of all Studio installs, the open ones included."""
    from .roblox_launchers import find_launchers

    roots = [LOCAL_APPDATA / 'Roblox' / 'Versions']
    roots.extend(folder / 'Roblox' / 'Versions' for folder in _PROGRAM_FILES)
    roots.extend(launcher.root / 'Versions' for launcher in find_launchers(scan_installs=False))
    folders = {exe.parent for exe in _running_studios().values() if exe is not None}
    for root in roots:
        with contextlib.suppress(OSError):
            folders.update(
                folder for folder in root.iterdir() if (folder / ROBLOX_STUDIO_PROCESS).is_file()
            )
    return sorted(folders)


def _read_flags(path: Path) -> dict[str, object]:
    """Return the flags in *path*, raising ValueError when it is not a flag file."""
    try:
        text = path.read_text(encoding='utf-8-sig')
    except FileNotFoundError:
        return {}
    if not text.strip():
        return {}
    flags: object = json.loads(text)
    if not isinstance(flags, dict):
        raise ValueError('ClientAppSettings.json does not hold a list of flags')
    return cast('dict[str, object]', flags)


def _is_separate(folder: Path) -> bool:
    try:
        flags = _read_flags(folder / _CLIENT_SETTINGS)
    except (OSError, ValueError):
        return False
    return all(flags.get(name) == value for name, value in SEPARATE_CACHE_FLAGS.items())


def _set_flags(path: Path, enabled: bool) -> bool:
    """Put the cache settings into *path* or take them out; return whether it changed."""
    flags = _read_flags(path)
    wanted = {name: value for name, value in flags.items() if name not in SEPARATE_CACHE_FLAGS}
    if enabled:
        wanted.update(SEPARATE_CACHE_FLAGS)
    if wanted == flags:
        return False
    if not wanted:
        path.unlink()
        with contextlib.suppress(OSError):
            path.parent.rmdir()
        return True
    path.parent.mkdir(exist_ok=True)
    temporary = path.with_name(f'.{path.name}.fleasion-{os.getpid()}.tmp')
    try:
        temporary.write_text(json.dumps(wanted, indent=2), encoding='utf-8')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return True


def _processes_using(path: Path) -> set[int] | None:
    """Return the ids of the processes that have *path* open, None when unknown."""
    if sys.platform != 'win32':
        return None
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    ntdll = ctypes.WinDLL('ntdll')
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    ntdll.NtQueryInformationFile.argtypes = (
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.ULONG,
        ctypes.c_int,
    )
    ntdll.NtQueryInformationFile.restype = ctypes.c_long

    handle = kernel32.CreateFileW(
        str(path), _FILE_READ_ATTRIBUTES, _FILE_SHARE_ALL, None, _OPEN_EXISTING, 0, None
    )
    if handle == wintypes.HANDLE(-1).value:
        # Only a missing file is certainly not in use
        return None if path.exists() else set()
    try:
        # The count fills the first slot, the process ids follow
        slots = (ctypes.c_size_t * (_MAX_PROCESSES + 1))()
        status_block = (ctypes.c_size_t * 2)()
        status = ntdll.NtQueryInformationFile(
            handle,
            ctypes.byref(status_block),
            ctypes.byref(slots),
            ctypes.sizeof(slots),
            _FILE_PROCESS_IDS_USING_FILE,
        )
        if status != 0:
            return None
        count = slots[0] & 0xFFFFFFFF
        return set(slots[1 : count + 1])
    finally:
        kernel32.CloseHandle(handle)
