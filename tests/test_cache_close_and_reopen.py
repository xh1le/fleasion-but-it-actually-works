"""Closing Fleasion clears its replacements, and reopening it is quick."""

from __future__ import annotations

import os
import sqlite3
import struct
import time
from typing import TYPE_CHECKING

import pytest

from fleasion.cache import cache_applier, rbx_storage
from fleasion.cache.cache_service import CacheReplacementService
from fleasion.cache.index_store import IndexStore
from fleasion.cache.rbx_storage import MAGIC, RbxStorage, parse_rbxh, rbxh_checksum
from fleasion.cache.replacement_store import ReplacementStore

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

ORIGINAL = b'original asset ' * 4
REPLACEMENT = b'replacement asset'
ASSET_ID = 5000
ENTRY_ID = f'{1:032x}'
URL = 'https://example.com/sound.ogg'
TIMEOUT = 10.0


class _Config:
    proxy_features_enabled = True

    def get_all_replacements(self):
        return {}, set(), {ASSET_ID: URL}, {}


def _body(db: Path) -> bytes | None:
    with RbxStorage(db) as store:
        blob = store.read_blob(ENTRY_ID)
    entry = parse_rbxh(blob) if blob else None
    return entry.body if entry else None


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db = tmp_path / 'rbx-storage.db'
    con = sqlite3.connect(db)
    con.execute(
        'CREATE TABLE files (id BLOB PRIMARY KEY NOT NULL, content BLOB, '
        'size INTEGER DEFAULT 0 NOT NULL, hits INTEGER DEFAULT 0 NOT NULL, '
        'atime INTEGER DEFAULT 0 NOT NULL, category INTEGER DEFAULT 0 NOT NULL, '
        'score INTEGER DEFAULT 0 NOT NULL, ttl INTEGER DEFAULT 0 NOT NULL)'
    )
    con.execute('INSERT INTO files (id, size) VALUES (?, 0)', (bytes.fromhex(ENTRY_ID),))
    con.commit()
    con.close()
    header = struct.pack('<BIIIIII', 0, 200, 0, 0, len(ORIGINAL), rbxh_checksum(ORIGINAL), 0)
    with RbxStorage(db) as store:
        store.write_blob(ENTRY_ID, MAGIC + struct.pack('<II', 1, 0) + header + ORIGINAL)
    monkeypatch.setattr(cache_applier, '_LEDGER_DIR', tmp_path / 'applied')
    monkeypatch.setattr(cache_applier, '_ASSET_ROWS', tmp_path / 'asset_rows.json')
    monkeypatch.setattr(cache_applier, 'detect_current_place_id', lambda: None)
    applier = cache_applier.CacheApplier
    monkeypatch.setattr(applier, '_asset_redirect', lambda *_args: None)
    monkeypatch.setattr(applier, 'storage_targets', staticmethod(lambda: [db]))
    monkeypatch.setattr(applier, '_original_candidate_bodies', lambda *_args: [ORIGINAL])
    return db


def _serve(monkeypatch: pytest.MonkeyPatch, *answers: bytes | None) -> list[str]:
    """Answer downloads in order, the last one from then on; return the urls asked for."""
    asked: list[str] = []

    def get(_self: object, url: str, **_kwargs: object) -> tuple[bytes | None, int]:
        asked.append(url)
        body = answers[min(len(asked), len(answers)) - 1]
        return body, 200 if body else -1

    monkeypatch.setattr(cache_applier.CacheApplier, '_http_get', get)
    return asked


def test_closing_clears_the_replacements(cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, REPLACEMENT)
    service = CacheReplacementService(_Config())
    service.start()
    deadline = time.monotonic() + TIMEOUT
    while service.last_report is None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert _body(cache) == REPLACEMENT

    service.stop()

    assert not service.running
    assert _body(cache) is None


def test_closing_tries_again_while_the_cache_is_locked(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, REPLACEMENT)
    delete = RbxStorage.delete_entries
    failures = [sqlite3.OperationalError('database is locked')]

    def locked_once(self: RbxStorage, ids: Iterable[str]) -> int:
        if failures:
            raise failures.pop()
        return delete(self, ids)

    monkeypatch.setattr(RbxStorage, 'delete_entries', locked_once)
    service = CacheReplacementService(_Config())
    service.start()
    deadline = time.monotonic() + TIMEOUT
    while service.last_report is None and time.monotonic() < deadline:
        time.sleep(0.02)
    service.stop()

    assert not failures
    assert _body(cache) is None


def test_a_failed_download_is_tried_again_next_pass(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, None, REPLACEMENT)
    applier = cache_applier.CacheApplier(_Config())
    assert applier.apply().failed
    assert _body(cache) == ORIGINAL

    assert not applier.apply().failed
    assert _body(cache) == REPLACEMENT


def test_reopening_downloads_nothing_again(cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _serve(monkeypatch, REPLACEMENT)
    first = cache_applier.CacheApplier(_Config())
    first.apply()
    first.undo_all()
    # Roblox downloads the original again
    with RbxStorage(cache) as store:
        store.insert_entries({ENTRY_ID: ORIGINAL})

    cache_applier.CacheApplier(_Config()).apply()

    assert asked == [URL]
    assert _body(cache) == REPLACEMENT


def test_reopening_reads_only_changed_entries(cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, REPLACEMENT)
    first = cache_applier.CacheApplier(_Config())
    first.apply()
    first.apply()
    # Closed without undoing, so the entry is as the first run left it
    for key, meta in first._index_meta.items():
        first._index_store.save(key, meta, force=True)

    second = cache_applier.CacheApplier(_Config())
    key = second._ledger.store_key(cache)
    meta = second._index_store.load(key)
    monkeypatch.setattr(rbx_storage, 'parse_rbxh', lambda _blob: pytest.fail('read again'))
    with RbxStorage(cache) as store:
        assert store.build_index(meta) == meta
    assert list(meta) == [ENTRY_ID]


def test_old_downloads_only_stand_in_for_failed_ones(tmp_path: Path) -> None:
    store = ReplacementStore(tmp_path)
    store.save('cdn:a', REPLACEMENT)
    assert store.load('cdn:a') == REPLACEMENT
    week_ago = time.time() - 7 * 24 * 60 * 60
    for path in tmp_path.glob('*.bin'):
        os.utime(path, (week_ago, week_ago))

    assert store.load('cdn:a') is None
    assert store.load('cdn:a', any_age=True) == REPLACEMENT


def test_a_damaged_index_is_ignored(tmp_path: Path) -> None:
    (tmp_path / 'db.json').write_text('{"format": 1, "entries": {"a": [1], "b"', encoding='utf-8')
    assert IndexStore(tmp_path).load('db') == {}
    (tmp_path / 'db.json').write_text('{"format": 1, "entries": {"a": [1]}}', encoding='utf-8')
    assert IndexStore(tmp_path).load('db') == {}
