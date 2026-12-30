"""Turning replacements off has to clear every replaced cache entry."""

from __future__ import annotations

import json
import sqlite3
import struct
import time
from typing import TYPE_CHECKING

import pytest

from fleasion.cache import arms, cache_applier, cache_service, mesh_restyle, studio_guard
from fleasion.cache.rbx_storage import MAGIC, RbxStorage, parse_rbxh, rbxh_checksum
from mesh_samples import example_arm

if TYPE_CHECKING:
    from pathlib import Path

ORIGINAL = b'original asset ' * 4
LARGE_ORIGINAL = b'large original ' * 1000
REPLACEMENT = b'replacement asset'
ASSET_ID = 5000
# The fixture replaces this
_REAL_REPLACEMENT = cache_applier.CacheApplier._replacement_bytes


class _Config:
    def __init__(self) -> None:
        self.proxy_features_enabled = True
        self.replacements: dict[int | str, int] = {}
        self.removals: set[int | str] = set()

    def get_all_replacements(self):
        return dict(self.replacements), set(self.removals), {}, {}


def _entry_id(number: int) -> str:
    return f'{number:032x}'


def _blob(body: bytes) -> bytes:
    return (
        MAGIC
        + struct.pack('<II', 1, 0)
        + struct.pack('<BIIIIII', 0, 200, 0, 0, len(body), rbxh_checksum(body), 0)
        + body
    )


def _body(db: Path, entry_id: str) -> bytes | None:
    with RbxStorage(db) as store:
        blob = store.read_blob(entry_id)
    entry = parse_rbxh(blob) if blob else None
    return entry.body if entry else None


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An rbx-storage database holding one small and one large original."""
    db = tmp_path / 'rbx-storage.db'
    con = sqlite3.connect(db)
    con.execute(
        'CREATE TABLE files (id BLOB PRIMARY KEY NOT NULL, content BLOB, '
        'size INTEGER DEFAULT 0 NOT NULL, hits INTEGER DEFAULT 0 NOT NULL, '
        'atime INTEGER DEFAULT 0 NOT NULL, category INTEGER DEFAULT 0 NOT NULL, '
        'score INTEGER DEFAULT 0 NOT NULL, ttl INTEGER DEFAULT 0 NOT NULL)'
    )
    con.commit()
    con.close()
    _add(db, 1, ORIGINAL)
    _add(db, 2, LARGE_ORIGINAL)
    monkeypatch.setattr(cache_applier, '_LEDGER_DIR', tmp_path / 'applied')
    monkeypatch.setattr(cache_applier, '_ASSET_ROWS', tmp_path / 'asset_rows.json')
    monkeypatch.setattr(cache_applier, 'detect_current_place_id', lambda: None)
    # These assets are only found by content
    monkeypatch.setattr(cache_applier.CacheApplier, '_asset_redirect', lambda *_args: None)
    monkeypatch.setattr(cache_applier.CacheApplier, 'storage_targets', staticmethod(lambda: [db]))
    monkeypatch.setattr(
        cache_applier.CacheApplier,
        '_original_candidate_bodies',
        lambda _self, asset_id: [ORIGINAL if asset_id == ASSET_ID else LARGE_ORIGINAL],
    )
    monkeypatch.setattr(
        cache_applier.CacheApplier, '_replacement_bytes', lambda _self, _mode, _value: REPLACEMENT
    )
    return db


def _add(db: Path, number: int, body: bytes) -> None:
    con = sqlite3.connect(db)
    con.execute('INSERT INTO files (id, size) VALUES (?, 0)', (bytes.fromhex(_entry_id(number)),))
    con.commit()
    con.close()
    with RbxStorage(db) as store:
        store.write_blob(_entry_id(number), _blob(body))


def _replaced(db: Path) -> tuple[_Config, cache_applier.CacheApplier]:
    config = _Config()
    config.replacements = {ASSET_ID: 6000, ASSET_ID + 1: 6000}
    applier = cache_applier.CacheApplier(config)
    applier.apply()
    assert _body(db, _entry_id(1)) == REPLACEMENT
    assert _body(db, _entry_id(2)) == REPLACEMENT
    return config, applier


def test_turning_off_clears_without_reading_the_whole_cache(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _applier = _replaced(cache)
    config.proxy_features_enabled = False

    def no_index(*_args: object) -> dict:
        pytest.fail('Turning off must not wait for the cache index')

    monkeypatch.setattr(RbxStorage, 'build_index', no_index)
    # A fresh applier, as after restarting Fleasion
    report = cache_applier.CacheApplier(config).apply()

    assert report.restored == 2
    # Gone, so Roblox and Studio download the originals again
    assert _body(cache, _entry_id(1)) is None
    assert _body(cache, _entry_id(2)) is None


def test_turning_off_clears_replacements_saved_as_originals(cache: Path, tmp_path: Path) -> None:
    config, _applier = _replaced(cache)
    for backup in (tmp_path / 'applied').rglob('*.bin'):
        backup.write_bytes(b'an older replacement')
    config.proxy_features_enabled = False
    cache_applier.CacheApplier(config).apply()

    assert _body(cache, _entry_id(1)) is None
    assert not list((tmp_path / 'applied').rglob('*.bin'))


def test_turning_one_rule_off_restores_only_its_asset(cache: Path) -> None:
    config, applier = _replaced(cache)
    del config.replacements[ASSET_ID]
    applier.apply()

    assert _body(cache, _entry_id(1)) == ORIGINAL
    assert _body(cache, _entry_id(2)) == REPLACEMENT


def test_clearing_thousands_of_entries_takes_one_commit(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [_entry_id(number) for number in range(100, 5100)]
    with RbxStorage(cache) as store:
        store.insert_entries(dict.fromkeys(ids, REPLACEMENT))
        monkeypatch.setattr(RbxStorage, 'delete_entry', lambda *_args: pytest.fail('one by one'))
        assert store._con is not None
        commits: list[str] = []
        store._con.set_trace_callback(
            lambda sql: commits.append(sql) if sql.startswith('COMMIT') else None
        )
        assert store.delete_entries(ids) == len(ids)
        assert len(commits) == 1
    assert _body(cache, ids[0]) is None
    assert _body(cache, _entry_id(1)) == ORIGINAL


def test_every_write_is_recorded_before_the_pass_ends(
    cache: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _Config()
    config.replacements = {ASSET_ID: 6000, ASSET_ID + 1: 6000}
    applier = cache_applier.CacheApplier(config)
    apply_one = applier._apply_one

    def killed_at_the_second(orig_id: int, *args: object) -> None:
        if orig_id != ASSET_ID:
            saved = json.loads((tmp_path / 'applied' / 'ledger.json').read_text(encoding='utf-8'))
            assert [list(entries) for entries in saved.values()] == [[_entry_id(1)]]
            raise KeyboardInterrupt
        apply_one(orig_id, *args)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(applier, '_apply_one', killed_at_the_second)
    with pytest.raises(KeyboardInterrupt):
        applier.apply()
    assert _body(cache, _entry_id(1)) == REPLACEMENT


def test_unrecorded_removals_are_dropped_when_off(cache: Path) -> None:
    empty_mesh = cache_applier._bundled_empty('empty.mesh')
    solid = cache_applier._solid_ktx2(b'\x80\x80\xff\xff')
    assert empty_mesh is not None
    assert solid is not None
    for number, body in enumerate((cache_applier._REMOVED_TEXTURE, empty_mesh, solid), start=10):
        _add(cache, number, body)
    config = _Config()
    config.removals = {'TexturePack', ASSET_ID}
    applier = cache_applier.CacheApplier(config)
    with RbxStorage(cache) as store:
        # Both kinds are still wanted, so nothing is dropped
        rules = {cache_applier._TEXTUREPACK_RULE, f'{ASSET_ID}|remove|None'}
        assert applier._drop_unrecorded(store, rules) == 0

    config.proxy_features_enabled = False
    assert applier.apply().restored == 3
    assert [_body(cache, _entry_id(n)) for n in (10, 11, 12)] == [None, None, None]
    assert _body(cache, _entry_id(1)) == ORIGINAL


def test_failed_restore_keeps_its_record_and_is_retried(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, applier = _replaced(cache)
    config.proxy_features_enabled = False
    with monkeypatch.context() as patch:

        def locked(*_args: object) -> int:
            raise PermissionError('in use by Roblox')

        patch.setattr(RbxStorage, 'delete_entries', locked)
        report = applier.apply()
        assert (report.restored, report.restore_failed) == (0, 1)

    report = applier.apply()
    assert (report.restored, report.restore_failed) == (2, 0)
    assert _body(cache, _entry_id(1)) is None


def test_turning_off_interrupts_a_running_pass(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _Config()
    # Many slow assets after the first one, like downloads that time out
    config.replacements = {ASSET_ID + n: 6000 for n in range(200)}
    apply_one = cache_applier.CacheApplier._apply_one

    def slow(self: cache_applier.CacheApplier, orig_id: int, *args: object) -> None:
        if orig_id == ASSET_ID:
            apply_one(self, orig_id, *args)  # pyright: ignore[reportArgumentType]
        else:
            time.sleep(0.2)

    monkeypatch.setattr(cache_applier.CacheApplier, '_apply_one', slow)
    service = cache_service.CacheReplacementService(config, poll_interval=1.0)
    service.start()
    try:
        assert _wait_for(cache, REPLACEMENT)
        config.proxy_features_enabled = False
        assert _wait_for(cache, None)
    finally:
        service.stop()


def _wait_for(db: Path, body: bytes | None, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _body(db, _entry_id(1)) == body:
            return True
        time.sleep(0.05)
    return False


def test_turning_one_rule_off_drops_its_assets_together(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    applier = cache_applier.CacheApplier(_Config(), None)
    ids = [_entry_id(number) for number in range(100, 160)]
    for number in range(100, 160):
        _add(cache, number, REPLACEMENT)
    for entry_id in ids:
        applier._ledger.note(
            cache, entry_id, 'off' if entry_id != ids[0] else 'on', b'', REPLACEMENT
        )
    monkeypatch.setattr(RbxStorage, 'delete_entry', lambda *_args: pytest.fail('one by one'))
    monkeypatch.setattr(applier._ledger, 'backup', lambda *_args: None)
    report = cache_applier.ApplyReport()

    with RbxStorage(cache) as store:
        applier._restore_disabled(store, {'on'}, report)

    assert report.restored == len(ids) - 1
    assert _body(cache, ids[0]) == REPLACEMENT
    assert all(_body(cache, entry_id) is None for entry_id in ids[1:])
    assert list(applier._ledger.records(cache)) == ids[:1]
    assert _body(cache, _entry_id(1)) == ORIGINAL


def test_arms_go_into_the_cache_and_come_out_when_studio_opens(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arm = arms.PHANTOM_FORCES_ARMS[0]
    original = mesh_restyle.write_mesh(example_arm())
    _add(cache, 7, original)
    studio = {'open': False}
    monkeypatch.setattr(studio_guard, 'studio_shares_cache', lambda: studio['open'])
    monkeypatch.setattr(arms, 'PHANTOM_FORCES_ARMS', (arm,))
    monkeypatch.setattr(cache_applier, 'PHANTOM_FORCES_ARMS', (arm,))
    monkeypatch.setattr(
        cache_applier.CacheApplier, '_original_candidate_bodies', lambda *_args: [original]
    )
    monkeypatch.setattr(
        cache_applier.CacheApplier, '_fetch_asset', lambda *_args, **_kwargs: original
    )
    monkeypatch.setattr(cache_applier.CacheApplier, '_replacement_bytes', _REAL_REPLACEMENT)
    config = _Config()
    config.arms = arms.ArmsChoice('outline', arms.PRESETS['outline'])  # type: ignore[attr-defined]
    config.keep_studio_unmodified = True  # type: ignore[attr-defined]
    applier = cache_applier.CacheApplier(config, None)

    applier.apply()
    written = _body(cache, _entry_id(7))
    assert written == mesh_restyle.restyled_body(original, arms.PRESETS['outline'])

    config.arms = arms.ArmsChoice('rainbow', arms.PRESETS['rainbow'])  # type: ignore[attr-defined]
    applier.apply()
    written = _body(cache, _entry_id(7))
    assert written == mesh_restyle.restyled_body(original, arms.PRESETS['rainbow'])

    studio['open'] = True
    applier.apply()
    assert _body(cache, _entry_id(7)) in {None, original}
    assert _body(cache, _entry_id(1)) == ORIGINAL
