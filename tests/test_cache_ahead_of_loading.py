"""Replacements have to be in the cache before the game first asks for the asset."""

from __future__ import annotations

import base64
import io
import json
import sqlite3
from typing import TYPE_CHECKING
from urllib.parse import unquote

import pytest
from PIL import Image

from fleasion.cache import cache_applier
from fleasion.cache.rbx_cache_key import blake3_block, content_entry_id
from fleasion.cache.rbx_storage import (
    KTX2_MAGIC,
    RbxStorage,
    build_content_blob,
    parse_rbxh,
    rbxh_checksum,
)

if TYPE_CHECKING:
    from pathlib import Path

IMAGE, AUDIO, MESH = 1, 3, 4
SOUND_ID, MESH_ID, IMAGE_ID, TWIN_ID = 5001, 5002, 5003, 5004
NEW_SOUND, NEW_MESH, NEW_IMAGE = 6001, 6002, 6003
MESH_SETTINGS = {
    'applicationSettings': {
        'DFStringMeshLODTranscodeDefaultFormat': 'fmd',
        'DFStringMeshLODTranscodeMajorVersion': '9.9',
    }
}


def _hash(name: str) -> str:
    return name.encode().hex().ljust(32, '0')


def _row(name: str, type_id: int) -> str:
    row = content_entry_id(_hash(name), type_id)
    assert row is not None
    return row


SOUND_ROW = _row('sound', AUDIO)
MESH_ROWS = [_row('mesh', MESH), _row('mesh fmd', MESH)]
IMAGE_ROWS = [_row('image', IMAGE), _row('image 1', IMAGE), _row('image 2', IMAGE)]


class _Config:
    def __init__(self) -> None:
        self.proxy_features_enabled = True
        self.replacements: dict[int | str, int] = {
            SOUND_ID: NEW_SOUND,
            MESH_ID: NEW_MESH,
            IMAGE_ID: NEW_IMAGE,
        }
        self.removals: set[int | str] = set()

    def get_all_replacements(self):
        return dict(self.replacements), set(self.removals), {}, {}


class _Roblox:
    """Asset-delivery with one sound (uploaded twice), one mesh and one texture."""

    def __init__(self) -> None:
        self.asked = 0
        self.bodies = {
            SOUND_ID: b'OggS original sound',
            TWIN_ID: b'OggS original sound',
            MESH_ID: b'version 7.00\noriginal',
            IMAGE_ID: b'\x89PNG\r\n\x1a\noriginal',
            NEW_SOUND: b'OggS new sound',
            NEW_MESH: b'version 7.00\nnew',
            NEW_IMAGE: cache_applier._bundled_empty('empty.tex'),
        }

    def redirect(self, asset_id: int, priority_list: str) -> tuple[str, int] | None:
        self.asked += 1
        wish = json.loads(base64.b64decode(unquote(priority_list)))[0] if priority_list else {}
        if asset_id in {SOUND_ID, TWIN_ID}:
            return _hash('sound'), AUDIO
        if asset_id == MESH_ID:
            split = wish == {'format': 'fmd', 'majorVersion': '9.9', 'fidelity': 'ALL'}
            return _hash('mesh fmd' if split else 'mesh'), MESH
        if asset_id == IMAGE_ID:
            pack = base64.b64decode(wish['fidelity'])[-1] if wish else 0
            return _hash(f'image {pack}' if pack in {1, 2} else 'image'), IMAGE
        return None

    def get(self, url: str) -> tuple[bytes | None, int]:
        if 'clientsettingscdn' in url:
            return json.dumps(MESH_SETTINGS).encode(), 200
        body = self.bodies.get(int(url.split('?id=')[1].split('&')[0]))
        return body, 200 if body else 404


@pytest.fixture
def roblox(monkeypatch: pytest.MonkeyPatch) -> _Roblox:
    server = _Roblox()
    applier = cache_applier.CacheApplier
    monkeypatch.setattr(applier, '_asset_redirect', lambda _s, *args: server.redirect(*args))
    monkeypatch.setattr(applier, '_http_get', lambda _s, url, **_options: server.get(url))
    return server


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The empty cache Roblox makes on its first launch."""
    db = tmp_path / 'rbx-storage.db'
    con = sqlite3.connect(db)
    con.execute(
        'CREATE TABLE files (id BLOB PRIMARY KEY NOT NULL, content BLOB, '
        'size INTEGER DEFAULT 0 NOT NULL, hits INTEGER DEFAULT 0 NOT NULL, '
        'atime INTEGER DEFAULT 0 NOT NULL, category INTEGER DEFAULT 0 NOT NULL, '
        'score INTEGER DEFAULT 0 NOT NULL, ttl INTEGER DEFAULT 0 NOT NULL)'
    )
    con.close()
    monkeypatch.setattr(cache_applier, '_LEDGER_DIR', tmp_path / 'applied')
    monkeypatch.setattr(cache_applier, '_ASSET_ROWS', tmp_path / 'asset_rows.json')
    monkeypatch.setattr(cache_applier, 'detect_current_place_id', lambda: None)
    monkeypatch.setattr(cache_applier.CacheApplier, 'storage_targets', staticmethod(lambda: [db]))
    return db


def _bodies(db: Path) -> dict[str, bytes]:
    with RbxStorage(db) as store:
        return {row: entry.body for row, entry in store.iter_entries()}


def test_key_matches_real_cache_rows() -> None:
    # An audio row Roblox itself wrote
    assert (
        content_entry_id('26177e5829535aba85af67df9f3559db', AUDIO)
        == '4824df1ece830b10dfaa9ba0d4758460'
    )
    assert content_entry_id('26177e5829535aba85af67df9f3559db', 9999) is None
    assert content_entry_id('not a hash', AUDIO) is None


def test_blake3_of_nothing_is_the_published_value() -> None:
    assert blake3_block(b'').hex() == (
        'af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262'
    )


def test_assets_are_replaced_before_they_are_loaded(cache: Path, roblox: _Roblox) -> None:
    report = cache_applier.CacheApplier(_Config()).apply()

    assert sorted(report.applied) == [SOUND_ID, MESH_ID, IMAGE_ID]
    assert not report.unmatched
    bodies = _bodies(cache)
    assert bodies.keys() == {SOUND_ROW, *MESH_ROWS, *IMAGE_ROWS}
    assert bodies[SOUND_ROW] == roblox.bodies[NEW_SOUND]
    assert {bodies[row] for row in MESH_ROWS} == {roblox.bodies[NEW_MESH]}
    # The mip packs are KTX2 textures, the plain image stays a PNG
    assert bodies[IMAGE_ROWS[0]] == roblox.bodies[NEW_IMAGE]
    assert all(bodies[row].startswith(KTX2_MAGIC) for row in IMAGE_ROWS[1:])


def test_added_rows_look_like_the_ones_roblox_writes(cache: Path, roblox: _Roblox) -> None:
    large = b'OggS' + bytes(9000)
    roblox.bodies[NEW_SOUND] = large
    cache_applier.CacheApplier(_Config()).apply()

    with sqlite3.connect(cache) as con:
        row = con.execute(
            'SELECT content, size, category, ttl, atime, score FROM files WHERE id = ?',
            (bytes.fromhex(SOUND_ROW),),
        ).fetchone()
    con.close()
    blob = (cache.with_suffix('') / SOUND_ROW[:2] / SOUND_ROW).read_bytes()
    entry = parse_rbxh(blob)
    assert entry is not None
    assert blob == build_content_blob(large)
    assert row[:4] == (None, len(blob), 10, 0)
    assert row[4] == row[5] > 1_700_000_000_000
    assert (entry.version, entry.url, entry.status, entry.headers) == (2, '', 200, b'')
    assert entry.body_sum == rbxh_checksum(large)


def test_turning_off_takes_added_rows_out_again(cache: Path, roblox: _Roblox) -> None:
    config = _Config()
    with RbxStorage(cache) as store:
        store.insert_entries({SOUND_ROW: roblox.bodies[SOUND_ID] or b''})
    cache_applier.CacheApplier(config).apply()
    config.proxy_features_enabled = False
    report = cache_applier.CacheApplier(config).apply()

    assert report.restored == 6
    # Only the sound had been loaded by the game before
    assert _bodies(cache) == {SOUND_ROW: roblox.bodies[SOUND_ID]}


def test_rows_are_remembered_when_roblox_cannot_be_asked(
    cache: Path, roblox: _Roblox, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_applier.CacheApplier(_Config()).apply()
    before = _bodies(cache)
    with sqlite3.connect(cache) as con:
        con.execute('DELETE FROM files')
    con.close()
    monkeypatch.setattr(roblox, 'redirect', lambda *_args: None)
    cache_applier.CacheApplier(_Config()).apply()

    assert _bodies(cache) == before


def test_later_passes_ask_and_write_nothing_new(cache: Path, roblox: _Roblox) -> None:
    applier = cache_applier.CacheApplier(_Config())
    first = applier.apply()
    asked = roblox.asked
    second = applier.apply()

    assert first.entries_written == 6
    assert second.entries_written == 0
    assert second.applied == first.applied
    assert roblox.asked == asked


@pytest.mark.usefixtures('roblox')
def test_removed_assets_are_blanked_before_they_are_loaded(cache: Path) -> None:
    config = _Config()
    config.replacements = {}
    config.removals = {SOUND_ID, MESH_ID, IMAGE_ID}
    applier = cache_applier.CacheApplier(config)
    assert len(applier.apply().applied) == 3
    assert applier.apply().entries_written == 0

    bodies = _bodies(cache)
    assert bodies[SOUND_ROW] == cache_applier._bundled_empty('empty.ogg')
    assert {bodies[row] for row in MESH_ROWS} == {cache_applier._bundled_empty('empty.mesh')}
    with Image.open(io.BytesIO(bodies[IMAGE_ROWS[0]])) as image:
        # Sights draw removed images in front of the view, so black would hide it
        assert image.convert('RGBA').getpixel((0, 0))[3] == 0


@pytest.mark.usefixtures('roblox')
def test_black_images_of_older_versions_become_see_through(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = b'\x89PNG the original'
    with RbxStorage(cache) as store:
        store.insert_entries({IMAGE_ROWS[0]: original})
    config = _Config()
    config.replacements = {}
    config.removals = {IMAGE_ID}
    clear = cache_applier._CLEAR_PNG
    black = cache_applier._bundled_empty('empty.tex')
    monkeypatch.setattr(cache_applier, '_CLEAR_PNG', black)
    cache_applier.CacheApplier(config).apply()
    assert _bodies(cache)[IMAGE_ROWS[0]] == black

    monkeypatch.setattr(cache_applier, '_CLEAR_PNG', clear)
    applier = cache_applier.CacheApplier(config)
    applier.apply()
    assert _bodies(cache)[IMAGE_ROWS[0]] == clear

    applier.undo_all()
    assert _bodies(cache) == {IMAGE_ROWS[0]: original}


@pytest.mark.parametrize('head', [b'\x89PNG\r\n\x1a\n', b'\xff\xd8\xff\xe0'])
def test_removed_pictures_get_the_see_through_one(head: bytes) -> None:
    assert cache_applier._blank_for_body(head + bytes(20)) == (cache_applier._CLEAR_PNG, 'png')


@pytest.mark.usefixtures('cache')
def test_two_rules_for_the_same_file_do_not_fight(roblox: _Roblox) -> None:
    config = _Config()
    config.replacements = {SOUND_ID: NEW_SOUND, TWIN_ID: NEW_MESH}
    applier = cache_applier.CacheApplier(config)
    assert applier.apply().entries_written == 1
    assert applier.apply().entries_written == 0
    assert roblox.asked
