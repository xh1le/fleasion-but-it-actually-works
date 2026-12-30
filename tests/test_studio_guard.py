"""Replacements stay out of the cache while an open Studio shares it."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from fleasion.cache import cache_applier, cache_service, studio_guard
from fleasion.cache.cache_applier import CacheApplier
from fleasion.cache.cache_service import CacheReplacementService
from fleasion.utils import platform_windows, studio_cache


class _Config:
    proxy_features_enabled = True
    uses_cache_injection = True
    keep_studio_unmodified = True

    def get_all_replacements(self):
        return {}, {4242424242}, {}, {}


@pytest.fixture
def studio(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(running=True)
    monkeypatch.setattr(studio_guard, 'studio_shares_cache', lambda: state.running)
    return state


def test_nothing_is_replaced_while_studio_is_open(studio: SimpleNamespace) -> None:
    config = _Config()
    applier = CacheApplier.__new__(CacheApplier)
    applier.config_manager = config  # type: ignore[assignment]

    assert applier._concrete_jobs()[0] == []

    config.keep_studio_unmodified = False
    assert len(applier._concrete_jobs()[0]) == 1

    config.keep_studio_unmodified = True
    studio.running = False
    assert len(applier._concrete_jobs()[0]) == 1


def test_opening_studio_starts_a_new_pass(studio: SimpleNamespace) -> None:
    service = CacheReplacementService.__new__(CacheReplacementService)
    service._config_manager = _Config()

    while_open = service._rules_signature()
    studio.running = False

    assert service._rules_signature() != while_open


def test_cache_is_not_deleted_under_studio(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail('nothing may be closed or deleted')

    monkeypatch.setattr(platform_windows, 'is_studio_running', lambda: True)
    monkeypatch.setattr(studio_cache, 'studio_shares_cache', lambda: True)
    monkeypatch.setattr(platform_windows, 'is_roblox_running', forbidden)
    monkeypatch.setattr(platform_windows, 'terminate_roblox', forbidden)

    assert platform_windows.delete_cache()[-1] == 'Cache deletion aborted'


def test_service_gives_studio_its_own_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[bool] = []
    monkeypatch.setattr(cache_service, 'separate_studio_cache', calls.append)
    service = CacheReplacementService.__new__(CacheReplacementService)
    config = _Config()
    service._config_manager = config

    service._separate_studio()
    config.keep_studio_unmodified = False
    service._separate_studio()

    assert calls == [True, False]


def test_both_modules_share_one_check() -> None:
    assert cache_applier.paused_for_studio is cache_service.paused_for_studio
