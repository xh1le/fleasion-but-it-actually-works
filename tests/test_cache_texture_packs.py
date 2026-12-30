"""TexturePack removal has to work with whichever Roblox CDN a PC is given."""

from __future__ import annotations

import sqlite3
import struct
from typing import TYPE_CHECKING

import pytest

from fleasion.cache import cache_applier
from fleasion.cache.rbx_cache_key import content_entry_id
from fleasion.cache.rbx_storage import (
    KTX2_MAGIC,
    MAGIC,
    REDIRECT_CATEGORY,
    RbxStorage,
    parse_rbxh,
    rbxh_checksum,
)
from fleasion.utils import platform_windows
from fleasion.utils.roblox_auth import is_roblox_url

if TYPE_CHECKING:
    from pathlib import Path

HASH = 'b72ef262c9002d369825b73184c6bce0'
# On the shipped list, never loaded on this PC
UNSEEN = '0123456789abcdef0123456789abcdef'
RELATED_ROW = '02' * 16
CDN_URLS = [
    f'https://contentdelivery.roblox.com/v1/bytes/sc0/{HASH}?__token__=a&encoding=zstd',
    f'https://fts.rbxcdn.com/v2/sc2/{HASH}?encoding=zstd&version=1&__token__=a&Expires=1',
    f'https://sc6.rbxcdn.com/{HASH}?__token__=a&Expires=1&Signature=b',
]


class _Config:
    proxy_features_enabled = True

    def get_all_replacements(self):
        return {}, {'TexturePack'}, {}, {}


def _ktx2(content_hash: str, pixels: bytes) -> bytes:
    item = b'contentHash\x00' + content_hash.encode() + b'\x00'
    kvd = struct.pack('<I', len(item)) + item
    header = KTX2_MAGIC + bytes(44) + struct.pack('<II', 80, len(kvd)) + bytes(16)
    return header + kvd + pixels


def _blob(url: str, status: int, headers: bytes, body: bytes) -> bytes:
    return (
        MAGIC
        + struct.pack('<II', 2, len(url))
        + url.encode()
        + struct.pack('<BI', 0, status)
        + struct.pack('<IIIII', len(headers), 0, len(body), rbxh_checksum(body), 0)
        + headers
        + body
    )


def _cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str) -> Path:
    texture_row = content_entry_id(HASH, 63)
    assert texture_row is not None
    db = tmp_path / 'rbx-storage.db'
    con = sqlite3.connect(db)
    con.execute(
        'CREATE TABLE files (id BLOB PRIMARY KEY NOT NULL, content BLOB, '
        'size INTEGER DEFAULT 0 NOT NULL, hits INTEGER DEFAULT 0 NOT NULL, '
        'atime INTEGER DEFAULT 0 NOT NULL, category INTEGER DEFAULT 0 NOT NULL, '
        'score INTEGER DEFAULT 0 NOT NULL, ttl INTEGER DEFAULT 0 NOT NULL)'
    )
    redirect = _blob(url, 302, b'roblox-assettypeid: 63\r\n', b'')
    texture = _blob('', 200, b'', _ktx2('abc', b'cached mip pack'))
    for entry_id, blob, category in (
        ('00' * 16, redirect, REDIRECT_CATEGORY),
        (texture_row, texture, 10),
        # Another mip pack of it, whose redirect is gone
        (RELATED_ROW, texture, 10),
    ):
        con.execute(
            'INSERT INTO files (id, content, size, category) VALUES (?, ?, ?, ?)',
            (bytes.fromhex(entry_id), blob, len(blob), category),
        )
    con.commit()
    con.close()
    monkeypatch.setattr(cache_applier, '_LEDGER_DIR', tmp_path / 'applied')
    monkeypatch.setattr(cache_applier, '_PACK_HASH_MAP', tmp_path / 'texturepack_hashes.json')
    monkeypatch.setattr(cache_applier, '_ASSET_ROWS', tmp_path / 'asset_rows.json')
    monkeypatch.setattr(cache_applier, '_known_pack_hashes', lambda: {UNSEEN})
    monkeypatch.setattr(cache_applier, 'detect_current_place_id', lambda: None)
    monkeypatch.setattr(cache_applier.CacheApplier, 'storage_targets', staticmethod(lambda: [db]))
    return db


def _body(db: Path, entry_id: str | None) -> bytes | None:
    assert entry_id is not None
    with RbxStorage(db) as store:
        entry = parse_rbxh(store.read_blob(entry_id) or b'')
    return entry.body if entry is not None else None


@pytest.mark.parametrize('url', CDN_URLS)
def test_packs_are_removed_whichever_cdn_serves_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    db = _cache(tmp_path, monkeypatch, url)
    # Older versions saved a link they could not read as a blank value
    (tmp_path / 'texturepack_hashes.json').write_text(f'{{"{HASH}": ""}}', encoding='utf-8')

    def no_download(_self: object, asked_url: str, **_options: object) -> tuple[None, int]:
        pytest.fail(f'Signed links expire, so none may be needed: {asked_url}')

    monkeypatch.setattr(cache_applier.CacheApplier, '_http_get', no_download)
    applier = cache_applier.CacheApplier(_Config())
    report = applier.apply()

    rows = [content_entry_id(HASH, 63), RELATED_ROW, content_entry_id(UNSEEN, 63)]
    assert report.texturepack_maps_stripped == len(rows)
    assert [_body(db, row) for row in rows] == [cache_applier._REMOVED_TEXTURE] * len(rows)
    assert applier.apply().texturepack_maps_stripped == 0


def test_packs_seen_before_are_removed_from_an_emptied_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _cache(tmp_path, monkeypatch, CDN_URLS[0])
    config = _Config()
    cache_applier.CacheApplier(config).apply()
    with sqlite3.connect(db) as con:
        con.execute('DELETE FROM files')
    con.close()

    cache_applier.CacheApplier(config).apply()
    assert _body(db, content_entry_id(HASH, 63)) == cache_applier._REMOVED_TEXTURE

    config.proxy_features_enabled = False
    applier = cache_applier.CacheApplier(config)
    applier.apply()
    # Nothing was cached under it before, so Roblox has to download it again
    assert _body(db, content_entry_id(UNSEEN, 63)) is None


def test_shipped_pack_list_is_usable() -> None:
    hashes = cache_applier._known_pack_hashes()
    assert hashes
    assert all(content_entry_id(cdn_hash, 63) for cdn_hash in hashes)


@pytest.mark.parametrize(
    ('url', 'expected'),
    [
        ('https://assetdelivery.roblox.com/v1/asset/?id=1', True),
        ('https://www.roblox.com/', True),
        ('http://assetdelivery.roblox.com/v1/asset/?id=1', False),
        ('https://github.com/someone/dump/raw/main/a.png', False),
        ('https://roblox.com.example.net/a', False),
        ('https://notroblox.com/a', False),
        ('https://example.net/?u=roblox.com', False),
    ],
)
def test_login_only_goes_to_roblox(
    monkeypatch: pytest.MonkeyPatch, url: str, expected: bool
) -> None:
    import requests

    sent: list[dict[str, str]] = []

    class _Response:
        status_code = 404

    def get(_self: object, _url: str, *, headers: dict[str, str], **_options: object) -> _Response:
        sent.append(headers)
        return _Response()

    monkeypatch.setattr(requests.Session, 'get', get)
    applier = cache_applier.CacheApplier(_Config(), lambda: 'secret')
    applier._http_get(url)

    assert is_roblox_url(url) is expected
    assert ('Cookie' in sent[0]) is expected


@pytest.mark.skipif(not hasattr(platform_windows, 'delete_cache'), reason='Windows only')
@pytest.mark.parametrize('locked', [True, False])
def test_clearing_the_cache_keeps_records_that_are_still_needed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, locked: bool
) -> None:
    from fleasion.utils import paths

    db = tmp_path / 'Roblox' / 'rbx-storage.db'
    db.parent.mkdir()
    db.touch()
    own = tmp_path / 'own'
    (own / 'applied').mkdir(parents=True)
    (own / 'texturepack_hashes.json').write_text('{}', encoding='utf-8')
    (own / 'asset_rows.json').write_text('{}', encoding='utf-8')
    (own / 'model.obj').touch()
    monkeypatch.setattr(paths, 'APP_CACHE_DIR', own)
    monkeypatch.setattr(platform_windows, 'STORAGE_DB', db)
    monkeypatch.setattr(platform_windows, 'STORAGE_DB_GDK', db)
    monkeypatch.setattr(platform_windows, 'is_roblox_running', lambda: False)
    monkeypatch.setattr(platform_windows, 'is_studio_running', lambda: False)
    if locked:
        monkeypatch.setattr(platform_windows, '_delete_storage_family', lambda *_args: None)

    platform_windows.delete_cache()

    assert (own / 'applied').exists() is locked
    assert (own / 'texturepack_hashes.json').exists()
    assert (own / 'asset_rows.json').exists()
    assert not (own / 'model.obj').exists()
