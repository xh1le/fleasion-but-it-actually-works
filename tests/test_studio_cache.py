"""Roblox Studio gets an asset cache of its own."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from fleasion.utils import studio_cache
from fleasion.utils.studio_cache import (
    SEPARATE_CACHE_FLAGS,
    separate_studio_cache,
    studio_shares_cache,
)

windows_only = pytest.mark.skipif(sys.platform != 'win32', reason='Windows file information')


@pytest.fixture
def studio(tmp_path: Path) -> Path:
    """Return the folder of an installed Studio, next to a player."""
    versions = tmp_path / 'isolated-localappdata' / 'Roblox' / 'Versions'
    for name, exe in (('studio', 'RobloxStudioBeta.exe'), ('player', 'RobloxPlayerBeta.exe')):
        (versions / name).mkdir(parents=True)
        (versions / name / exe).touch()
    return versions / 'studio'


def _flag_file(folder: Path) -> Path:
    return folder / 'ClientSettings' / 'ClientAppSettings.json'


def _open_studio(monkeypatch: pytest.MonkeyPatch, folder: Path, pid: int) -> None:
    monkeypatch.setattr(
        studio_cache, '_running_studios', lambda: {pid: folder / 'RobloxStudioBeta.exe'}
    )


def test_only_studio_gets_the_settings(studio: Path) -> None:
    assert separate_studio_cache(True) == [studio]
    assert json.loads(_flag_file(studio).read_text(encoding='utf-8')) == SEPARATE_CACHE_FLAGS
    assert not (studio.parent / 'player' / 'ClientSettings').exists()
    # Nothing is written again while the settings are in place
    assert separate_studio_cache(True) == []


def test_turning_it_off_leaves_nothing_behind(studio: Path) -> None:
    separate_studio_cache(True)

    assert separate_studio_cache(False) == [studio]
    assert not (studio / 'ClientSettings').exists()
    assert separate_studio_cache(False) == []


def test_other_flags_are_kept(studio: Path) -> None:
    own = {'FFlagOwn': 'True'}
    _flag_file(studio).parent.mkdir()
    _flag_file(studio).write_text(json.dumps(own), encoding='utf-8')

    separate_studio_cache(True)
    assert json.loads(_flag_file(studio).read_text(encoding='utf-8')) == own | SEPARATE_CACHE_FLAGS
    separate_studio_cache(False)
    assert json.loads(_flag_file(studio).read_text(encoding='utf-8')) == own


def test_unreadable_flag_file_is_left_alone(studio: Path) -> None:
    _flag_file(studio).parent.mkdir()
    _flag_file(studio).write_text('not json', encoding='utf-8')

    assert separate_studio_cache(True) == []
    assert _flag_file(studio).read_text(encoding='utf-8') == 'not json'


@windows_only
def test_studio_without_the_settings_shares_the_cache(
    studio: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not studio_shares_cache()
    _open_studio(monkeypatch, studio, os.getpid())
    assert studio_shares_cache()


@windows_only
def test_studio_opened_before_the_settings_still_shares_the_cache(
    studio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / 'isolated-storage' / 'rbx-storage.db'
    database.parent.mkdir()
    database.touch()
    separate_studio_cache(True)
    _open_studio(monkeypatch, studio, os.getpid())

    # This process stands in for Studio and holds the player's cache open
    for suffix in ('', '-shm'):
        with Path(f'{database}{suffix}').open('wb'):
            assert studio_shares_cache()
    assert not studio_shares_cache()


@windows_only
def test_unknown_file_users_count_as_shared(studio: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    separate_studio_cache(True)
    _open_studio(monkeypatch, studio, os.getpid())
    def unknown(_path: Path) -> None:
        return None

    monkeypatch.setattr(studio_cache, '_processes_using', unknown)
    assert studio_shares_cache()
