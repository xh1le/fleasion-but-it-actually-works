"""Repository-wide pytest environment guards."""

import socket
import threading

import pytest


_THREADED_ASYNCIO_MARKER = 'threaded_asyncio'


def _cross_thread_socket_wakeup_failure(
    *,
    socketpair=socket.socketpair,
    thread_factory=threading.Thread,
) -> str | None:
    """Return why a socket wakeup failed, or ``None`` when it works."""
    receiver, sender = socketpair()
    errors: list[BaseException] = []

    def wake() -> None:
        try:
            sender.sendall(b'\0')
        except BaseException as exc:
            errors.append(exc)

    worker = thread_factory(target=wake, name='pytest-sandbox-wakeup-probe', daemon=True)
    try:
        worker.start()
        worker.join(timeout=0.25)
        if worker.is_alive():
            return 'the cross-thread socket send did not finish within 0.25 seconds'
        if errors:
            error = errors[0]
            return f'{type(error).__name__}: {error}'

        receiver.settimeout(0.1)
        try:
            if receiver.recv(1) != b'\0':
                return 'the socketpair received an unexpected wakeup payload'
        except OSError as exc:
            return f'{type(exc).__name__}: {exc}'
        return None
    finally:
        receiver.close()
        sender.close()


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Fail fast when selected async/thread tests would deadlock in a sandbox."""
    guarded_items = [item for item in items if item.get_closest_marker(_THREADED_ASYNCIO_MARKER)]
    if not guarded_items:
        return

    failure = _cross_thread_socket_wakeup_failure()
    if failure is None:
        return

    selected = ', '.join(item.nodeid for item in guarded_items[:3])
    if len(guarded_items) > 3:
        selected += f', and {len(guarded_items) - 3} more'
    pytest.exit(
        'Cross-thread event-loop wakeups are blocked in this environment '
        f'({failure}). The selected test(s) would hang: {selected}. '
        'Rerun pytest outside the restricted sandbox.',
        returncode=2,
    )


@pytest.fixture(autouse=True)
def _isolate_app_files(tmp_path, monkeypatch):
    """Keep tests out of the developer's own Fleasion log and downloads."""
    from fleasion.cache import cache_applier
    from fleasion.utils import logging as app_logging

    logs = tmp_path / 'isolated-logs'
    monkeypatch.setattr(app_logging, 'LOGS_DIR', logs)
    monkeypatch.setattr(app_logging, 'LOG_FILE', logs / 'fleasion.log')
    monkeypatch.setattr(cache_applier, '_REPLACEMENTS_DIR', tmp_path / 'isolated-replacements')
    monkeypatch.setattr(cache_applier, '_INDEX_DIR', tmp_path / 'isolated-index')


@pytest.fixture(autouse=True)
def _isolate_roblox_login_store(tmp_path, monkeypatch):
    """Keep tests from rewriting the developer's real Roblox login.

    Account switching writes ``.ROBLOSECURITY`` into Roblox's own
    ``RobloxCookies.dat``; any test reaching that write with the default path
    would log the developer out. Point every module's copy of the path at a
    scratch file instead.
    """
    import sys

    fake = tmp_path / 'isolated-roblox-login' / 'RobloxCookies.dat'
    for name in ('fleasion.utils.roblox_auth', 'fleasion.gui.rando_stuff_tab'):
        module = sys.modules.get(name)
        if module is None:
            try:
                module = __import__(name, fromlist=['_'])
            except Exception:
                continue
        if hasattr(module, 'ROBLOX_COOKIES_PATH'):
            monkeypatch.setattr(module, 'ROBLOX_COOKIES_PATH', fake)


@pytest.fixture(autouse=True)
def _isolate_roblox_launchers(tmp_path, monkeypatch):
    """Keep tests away from the developer's real custom launchers.

    Writing FastFlags also merges them into Bloxstrap-style launchers' and the
    WEAO web launcher's own settings, and Roblox folder discovery reads the
    custom Roblox path from settings.json. Tests see no launchers and no
    custom path unless they set them up themselves.
    """
    from fleasion.utils import roblox_launchers

    monkeypatch.setattr(roblox_launchers, 'LEDGER_FILE', tmp_path / 'launcher_fflags.json')
    monkeypatch.setattr(roblox_launchers, 'CONFIG_FILE', tmp_path / 'isolated-settings.json')
    monkeypatch.setattr(roblox_launchers, 'LOCAL_APPDATA', tmp_path / 'isolated-localappdata')
    monkeypatch.setattr(roblox_launchers, 'roaming_appdata', lambda: tmp_path / 'isolated-roaming')


@pytest.fixture(autouse=True)
def _isolate_roblox_studio(tmp_path, monkeypatch):
    """Keep tests from changing the settings of the developer's real Roblox Studio."""
    from fleasion.utils import studio_cache

    monkeypatch.setattr(studio_cache, 'LOCAL_APPDATA', tmp_path / 'isolated-localappdata')
    monkeypatch.setattr(studio_cache, 'STORAGE_DB', tmp_path / 'isolated-storage' / 'rbx-storage.db')
    monkeypatch.setattr(studio_cache, '_PROGRAM_FILES', ())
    monkeypatch.setattr(studio_cache, '_running_studios', dict)
    monkeypatch.setattr(studio_cache, '_reported', set())
