"""Apply Fleasion asset replacements by editing Roblox's on-disk cache.

This is the client-untouched replacement path for Roblox builds (0.751+) whose
TLS trust is a binary-embedded CA bundle, where the MITM proxy can no longer
intercept asset traffic. Instead of rewriting a live HTTP response, it finds the
entry Roblox already cached for a target asset and swaps in the replacement
bytes, with the RBXH checksum recomputed (see ``rbx_storage``). Roblox serves
the replacement the next time the asset loads (rejoin / respawn).

Roblox names each cache entry after the request that fills it, and those names can
be worked out (``rbx_cache_key``, ``asset_rows``). So replacements are written
straight to the entries an asset will be loaded from, whether or not the game
has ever loaded it, and Roblox finds the replacement already there.

Forms of an asset that cannot be predicted are still found by content once the
game has cached them. The original is downloaded from asset-delivery (with the
user's login and the current place's ``Roblox-Place-Id``, which private game
assets require) and matched against the cache in three ways, strongest first:

1. exact bytes (MD5 + length): raw images, audio, rbxm models;
2. texture ``contentHash``: transcoded KTX2 textures are split into several
   mip-pack entries that all share Roblox's ``contentHash`` metadata key;
3. mesh near-match: the client patches a few header bytes of v7 meshes (LOD
   type, recomputed bounds) before caching, so the cached copy is the download
   with 1-3 bytes changed and the same length.
"""

from __future__ import annotations

import io
import json
import re
import sqlite3
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from ..utils import log_buffer
from ..utils.paths import APP_CACHE_DIR, STORAGE_DB, STORAGE_DB_GDK
from ..utils.roblox_auth import is_roblox_url
from .applied_ledger import AppliedLedger
from .arms import (
    HIDDEN,
    NORMAL,
    PHANTOM_FORCES_ARMS,
    PHANTOM_FORCES_PLACE,
    ArmsChoice,
    look_from_value,
)
from .asset_rows import KIND_HEADS, RAW, AssetRowFinder
from .audio_volume import DEFAULT_VOLUME, change_volume, looks_like_audio
from .index_store import IndexStore
from .rbx_cache_key import TEXTURE_PACK_TYPE_ID, content_entry_id
from .rbx_storage import KTX2_MAGIC, RbxStorage, fingerprint, ktx2_kvd, parse_rbxh
from .replacement_store import ReplacementStore
from .studio_guard import paused_for_studio

if TYPE_CHECKING:
    from collections.abc import Callable

_ASSET_URL = 'https://assetdelivery.roblox.com/v1/asset/?id={id}'

# Base64 contentRepresentationPriorityList asking asset-delivery for an image's
# transcoded KTX2 form. The response is the texture's first mip pack (packIndex
# 0); it carries the same ``contentHash`` as every other pack Roblox cached for
# that texture, which is what we match on. Decodes to:
#   [{"format":"ktx2","majorVersion":"8","fidelity":"/////AE="},
#    {"format":"ktx2","majorVersion":"7rdo","fidelity":"/////AE="}]
_KTX2_PRIORITY_LIST = (
    'W3siZm9ybWF0Ijoia3R4MiIsIm1ham9yVmVyc2lvbiI6IjgiLCJmaWRlbGl0eSI6Ii8vLy8v'
    'QUU9In0seyJmb3JtYXQiOiJrdHgyIiwibWFqb3JWZXJzaW9uIjoiN3JkbyIsImZpZGVsaXR5'
    'IjoiLy8vLy9BRT0ifV0%3D'
)

_IMAGE_MAGICS = (
    (b'\x89PNG\r\n\x1a\n', 'png'),
    (b'\xff\xd8\xff', 'jpeg'),
    (b'GIF87a', 'gif'),
    (b'GIF89a', 'gif'),
    (b'RIFF', 'webp'),  # followed by WEBP; good enough as a sniff
    (b'\xabKTX 20\xbb\r\n\x1a\n', 'ktx2'),
    (b'\xabKTX 11\xbb\r\n\x1a\n', 'ktx'),
)

# Roblox reserves low numbers for asset-type selectors; bare ids below this are
# type/slot wildcards in Fleasion configs, not concrete assets.
_RESERVED_ASSET_TYPE_ID_MAX = 1000
_TEXTUREPACK_KEYS = {TEXTURE_PACK_TYPE_ID, str(TEXTURE_PACK_TYPE_ID), 'TexturePack'}

# Body written over TexturePack slot textures; anything that is not an image
# makes the load fail, as dropping the request from the batch used to
_REMOVED_TEXTURE = b'FLEASION: TexturePack removed\x00'
# CDN hashes of every TexturePack seen on this PC, with their contentHash if known
_PACK_HASH_MAP = APP_CACHE_DIR / 'texturepack_hashes.json'
# TexturePacks shipped with Fleasion, so common maps need no first visit
_KNOWN_PACKS = 'known_texturepacks.txt'
# Cache entries each replaced asset is loaded from
_ASSET_ROWS = APP_CACHE_DIR / 'asset_rows.json'
# What every cache entry holds, so a restart does not read the whole cache
_INDEX_DIR = APP_CACHE_DIR / 'index'
# Downloaded replacement bodies, so a restart does not wait for them again
_REPLACEMENTS_DIR = APP_CACHE_DIR / 'replacements'
# Overwritten entries and their original bodies, for undoing disabled rules
_LEDGER_DIR = APP_CACHE_DIR / 'applied'
_TEXTUREPACK_RULE = 'texturepack:remove'
# Rules whose replacement is a file on this PC
_FILE_MODES = frozenset({'local', 'sky'})

# A 1x1 see-through PNG; empty.tex is black, which hid what is behind a removed image
_CLEAR_PNG = bytes.fromhex(
    '89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d494441'
    '5478da63606060600000000500017aa857500000000049454e44ae426082'
)
# Written for removed assets, by this version or an earlier one
_BLANK_ASSETS = ('empty.mesh', 'empty.ogg', 'empty.mp3', 'empty.tex')
_RGBA_PIXEL_BYTES = 4
_DOWNLOAD_WORKERS = 8
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

_JOIN_RE = re.compile(rb"Joining game '[^']*' place (\d+)")


# --------------------------------------------------------------------------- #
# Current place detection.                                                     #
# --------------------------------------------------------------------------- #


def detect_current_place_id() -> int | None:
    """Return the place the Roblox player most recently joined, from its logs.

    Private game assets (weapon sounds, meshes) only download with the
    ``Roblox-Place-Id`` of a place that uses them.
    """
    logs: list[Path] = []
    for db in (STORAGE_DB, STORAGE_DB_GDK):
        log_dir = Path(db).parent / 'logs'
        try:
            logs.extend(log_dir.glob('*Player*.log'))
        except OSError:
            continue
    try:
        logs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return None
    for path in logs[:4]:
        try:
            with path.open('rb') as handle:
                handle.seek(0, 2)
                size = handle.tell()
                handle.seek(max(0, size - 8 * 1024 * 1024))
                tail = handle.read()
        except OSError:
            continue
        matches = _JOIN_RE.findall(tail)
        if matches:
            return int(matches[-1])
    return None


# --------------------------------------------------------------------------- #
# Blank / converted payloads.                                                  #
# --------------------------------------------------------------------------- #


def _bundled_empty(name: str) -> bytes | None:
    """Read one of Fleasion's bundled silent/empty assets (frozen-build aware)."""
    if getattr(sys, 'frozen', False) and getattr(sys, '_MEIPASS', None):
        base = Path(sys._MEIPASS) / 'fleasion' / 'modifications' / 'bundled'
    else:
        base = Path(__file__).resolve().parent.parent / 'modifications' / 'bundled'
    try:
        return (base / name).read_bytes()
    except OSError:
        return None


def _known_pack_hashes() -> set[str]:
    """Read the TexturePack CDN hashes shipped with Fleasion (frozen-build aware)."""
    if getattr(sys, 'frozen', False) and getattr(sys, '_MEIPASS', None):
        base = Path(sys._MEIPASS) / 'fleasion' / 'cache'
    else:
        base = Path(__file__).resolve().parent
    try:
        return set((base / _KNOWN_PACKS).read_text(encoding='ascii').split())
    except OSError as exc:
        log_buffer.log('Cache', f'Known TexturePack list unreadable: {exc}')
        return set()


_BLANK_CACHE: dict[object, bytes | None] = {}


def _solid_ktx2(rgba: bytes) -> bytes | None:
    """A 1x1 uncompressed RGBA8 KTX2 of one colour (built once per colour)."""
    key = ('ktx2', rgba)
    if key in _BLANK_CACHE:
        return _BLANK_CACHE[key]
    data: bytes | None = None
    try:
        from .tools.rgba_ktx2 import write_rgba8_ktx2

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'solid.ktx2'
            write_rgba8_ktx2(rgba, 1, 1, out)
            data = out.read_bytes()
    except Exception as exc:
        log_buffer.log('Cache', f'Could not build a 1x1 KTX2: {type(exc).__name__}: {exc}')
    _BLANK_CACHE[key] = data
    return data


def _blank_for_body(body: bytes) -> tuple[bytes | None, str]:
    """Pick an empty payload of the same kind as a cached body.

    Returns (payload, kind); payload is None when the kind cannot be blanked
    safely (the entry is then left alone rather than corrupted).
    """
    head = body[:16]
    if head.startswith(b'version '):
        kind, name = 'mesh', 'empty.mesh'
    elif head.startswith(b'OggS'):
        kind, name = 'ogg', 'empty.ogg'
    elif head[:3] == b'ID3' or (len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        kind, name = 'mp3', 'empty.mp3'
    elif head.startswith((b'\x89PNG', b'\xff\xd8\xff')):
        return _CLEAR_PNG, 'png'
    elif head.startswith(KTX2_MAGIC):
        return _solid_ktx2(b'\x00\x00\x00\x00'), 'ktx2'
    else:
        return None, f'unsupported type {head[:4].hex()}'
    if name not in _BLANK_CACHE:
        _BLANK_CACHE[name] = _bundled_empty(name)
    return _BLANK_CACHE[name], kind


def _image_to_ktx2(data: bytes) -> bytes | None:
    """Convert a PNG/JPEG/WebP image to an uncompressed RGBA8 KTX2 with mips."""
    if data[:12] == KTX2_MAGIC:
        return data
    try:
        from PIL import Image

        from .tools.rgba_ktx2 import write_rgba8_ktx2

        with Image.open(io.BytesIO(data)) as img:
            rgba = img.convert('RGBA')
            width, height = rgba.size
            raw = rgba.tobytes()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'replacement.ktx2'
            write_rgba8_ktx2(raw, width, height, out)
            return out.read_bytes()
    except Exception as exc:
        log_buffer.log('Cache', f'Could not convert replacement to KTX2: {type(exc).__name__}: {exc}')
        return None


def _looks_like_image(data: bytes) -> bool:
    head = data[:16]
    for magic, _kind in _IMAGE_MAGICS:
        if head.startswith(magic):
            return True
    return False


def _decompress_cdn_body(data: bytes) -> bytes:
    """Undo the zstd or gzip transfer encoding of a contentdelivery body."""
    try:
        if data[:4] == b'\x28\xb5\x2f\xfd':
            from compression import zstd

            return zstd.decompress(data)
        if data[:2] == b'\x1f\x8b':
            import gzip

            return gzip.decompress(data)
    except Exception:
        return b''
    return data


def _rule_key(orig_id: int, mode: str, value: object, volume: int = DEFAULT_VOLUME) -> str:
    """Identify one rule's effect on one asset, for the applied-entries ledger.

    The volume is part of it, so changing a rule's volume undoes the old write
    and applies the new one.
    """
    key = f'{orig_id}|{mode}|{value}'
    return key if volume == DEFAULT_VOLUME else f'{key}|volume={volume}'


# --------------------------------------------------------------------------- #
# Report.                                                                      #
# --------------------------------------------------------------------------- #


class _UnplaceableError(Exception):
    """No body of the right kind can be made for an entry."""


@dataclass
class ApplyReport:
    applied: list[int] = field(default_factory=list)
    unmatched: list[int] = field(default_factory=list)  # original not in cache
    failed: list[tuple[int, str]] = field(default_factory=list)
    skipped: list[tuple[object, str]] = field(default_factory=list)  # wildcards etc.
    entries_written: int = 0
    texturepack_maps_stripped: int = 0
    restored: int = 0  # entries put back because their rule was turned off
    restore_failed: int = 0  # entries still waiting to be put back
    restore_seconds: float = 0.0
    interrupted: bool = False  # the rules changed or Fleasion closed mid-pass
    place_id: int | None = None

    @property
    def total_applied(self) -> int:
        return len(self.applied)

    def summary(self) -> str:
        text = (
            f'{len(self.applied)} applied, {len(self.unmatched)} not-yet-cached, '
            f'{len(self.failed)} failed, {len(self.skipped)} skipped'
        )
        if self.texturepack_maps_stripped:
            text += f', {self.texturepack_maps_stripped} TexturePack maps stripped'
        if self.restored:
            text += f', {self.restored} restored'
        if self.restore_failed:
            text += f', {self.restore_failed} could not be restored yet'
        if self.interrupted:
            text += ', interrupted'
        if self.place_id:
            text += f' (place {self.place_id})'
        return text


# --------------------------------------------------------------------------- #
# Applier.                                                                     #
# --------------------------------------------------------------------------- #


class CacheApplier:
    """Resolve Fleasion replacement rules and write them into Roblox's cache.

    Parameters
    ----------
    config_manager:
        Provides ``get_all_replacements()`` (the enabled configs' rules).
    cookie_provider:
        Callable returning the ``.ROBLOSECURITY`` value, or None. Downloads of
        private/experience assets need it.
    place_id:
        Fixed ``Roblox-Place-Id`` to send; by default the place the player last
        joined is read from Roblox's logs on every pass.
    """

    def __init__(self, config_manager, cookie_provider=None, *, place_id=None):
        self.config_manager = config_manager
        self._cookie_provider = cookie_provider
        self._place_override = place_id
        self._active_place: int | None = None
        # Successful downloads, keyed by (asset id, ktx2, place).
        self._orig_cache: dict[tuple[int, bool, int | None], bytes] = {}
        # Downloads that failed during the current pass (retried next pass, since
        # the place or login may have changed by then).
        self._failed_this_pass: set[tuple[int, bool, int | None]] = set()
        self._repl_cache: dict[str, bytes] = {}
        # Replacements that failed during the current pass, and those ever logged
        self._repl_failed: set[str] = set()
        self._unreadable_logged: set[str] = set()
        self._downloads = ReplacementStore(_REPLACEMENTS_DIR)
        self._ktx2_conversions: dict[str, bytes | None] = {}
        # Per-store index metadata carried between passes (incremental rebuild).
        self._index_meta: dict[str, dict] = {}
        self._index_store = IndexStore(_INDEX_DIR)
        self._ledger = AppliedLedger(_LEDGER_DIR)
        # Last logged diagnostics, so each pass only logs what changed
        self._strip_note = ''
        self._failure_note = ''
        self._rows = AssetRowFinder(_ASSET_ROWS, self._asset_redirect, self._public_download)
        # Rules of the running pass, and the assets whose known entries it filled
        self._active_rules: set[str] = set()
        self._placed: set[int] = set()
        self._volumes: dict[int, int] = {}
        # Rules of the last pass that undid everything it had to
        self._settled_rules: set[str] | None = None
        self._should_stop: Callable[[], bool] = lambda: False

    # -- cache store discovery ------------------------------------------- #

    @staticmethod
    def storage_targets() -> list[Path]:
        """Return existing rbx-storage DBs (standard and Microsoft-Store/GDK)."""
        targets: list[Path] = []
        for path in (STORAGE_DB, STORAGE_DB_GDK):
            try:
                if Path(path).is_file():
                    targets.append(Path(path))
            except OSError:
                continue
        return targets

    # -- networking ------------------------------------------------------ #

    def _cookie(self) -> str | None:
        if self._cookie_provider is None:
            return None
        try:
            return self._cookie_provider()
        except Exception:
            return None

    @property
    def place_id(self) -> int | None:
        return self._place_override or self._active_place

    def _http_get(
        self,
        url: str,
        *,
        with_place: bool = True,
        with_login: bool = True,
        place_id: int | None = None,
    ) -> tuple[bytes | None, int]:
        import requests

        headers = self._request_headers(
            url, with_place=with_place, with_login=with_login, place_id=place_id
        )
        try:
            sess = requests.Session()
            sess.trust_env = False  # never route this through the dead proxy
            sess.proxies = {}
            resp = sess.get(url, headers=headers, timeout=30, allow_redirects=True)
            if resp.status_code == 200:
                return resp.content, 200
            return None, resp.status_code
        except Exception as exc:
            log_buffer.log('Cache', f'Asset fetch error for {url}: {type(exc).__name__}: {exc}')
            return None, -1

    def _request_headers(
        self, url: str, *, with_place: bool, with_login: bool, place_id: int | None = None
    ) -> dict[str, str]:
        headers = {'User-Agent': 'Roblox/WinInet'}
        # Configs can point at any site, so the login only ever goes to Roblox
        cookie = self._cookie() if with_login and is_roblox_url(url) else None
        if cookie:
            headers['Cookie'] = f'.ROBLOSECURITY={cookie}'
        place_id = place_id or self.place_id
        if with_place and place_id:
            headers['Roblox-Place-Id'] = str(place_id)
        return headers

    def _public_download(self, url: str) -> bytes | None:
        return self._http_get(url, with_place=False, with_login=False)[0]

    def _asset_redirect(self, asset_id: int, priority_list: str) -> tuple[str, int] | None:
        """Return the CDN hash and asset type asset-delivery sends an asset to."""
        import requests

        url = _ASSET_URL.format(id=asset_id)
        if priority_list:
            url += '&contentRepresentationPriorityList=' + priority_list
        try:
            with requests.Session() as sess:
                sess.trust_env = False
                resp = sess.get(
                    url,
                    headers=self._request_headers(
                        url, with_place=True, with_login=True, place_id=self._asset_place(asset_id)
                    ),
                    timeout=30,
                    allow_redirects=False,
                )
        except requests.RequestException as exc:
            log_buffer.log('Cache', f'Asset lookup error for {asset_id}: {type(exc).__name__}')
            return None
        type_id = resp.headers.get('roblox-assettypeid', '')
        if resp.status_code not in _REDIRECT_STATUSES or not type_id.isdecimal():
            return None
        return urlsplit(resp.headers.get('Location', '')).path.rsplit('/', 1)[-1], int(type_id)

    def _asset_place(self, asset_id: int) -> int | None:
        """Return the place an asset has to be asked for as.

        The arms belong to one game, and are chosen before it is ever joined.
        """
        if asset_id in PHANTOM_FORCES_ARMS:
            return self._place_override or PHANTOM_FORCES_PLACE
        return self.place_id

    def _fetch_asset(self, asset_id: int, *, ktx2: bool) -> bytes | None:
        place_id = self._asset_place(asset_id)
        key = (asset_id, ktx2, place_id)
        cached = self._orig_cache.get(key)
        if cached is not None:
            return cached
        if key in self._failed_this_pass:
            return None
        url = _ASSET_URL.format(id=asset_id)
        if ktx2:
            url += '&contentRepresentationPriorityList=' + _KTX2_PRIORITY_LIST
        # The place is only passed on when it differs from the one played last
        other: dict[str, Any] = {} if place_id == self.place_id else {'place_id': place_id}
        data, _status = self._http_get(url, **other)
        if data is None:
            self._failed_this_pass.add(key)
            return None
        self._orig_cache[key] = data
        return data

    def _original_candidate_bodies(self, asset_id: int) -> list[bytes]:
        """Return every representation of the asset Roblox might have cached.

        Images are cached either as the raw file (PNG/WebP) or as transcoded
        KTX2 mip packs, so both forms are fetched; the KTX2 one is used through
        its ``contentHash`` rather than its bytes.
        """
        bodies: list[bytes] = []
        seen: set[tuple[str, int]] = set()

        def _add(data: bytes | None) -> None:
            if not data:
                return
            fp = fingerprint(data)
            if fp not in seen:
                seen.add(fp)
                bodies.append(data)

        plain = self._fetch_asset(asset_id, ktx2=False)
        _add(plain)
        if plain is not None and _looks_like_image(plain):
            _add(self._fetch_asset(asset_id, ktx2=True))
        return bodies

    def _replacement_bytes(self, mode: str, value) -> bytes | None:
        cache_key = f'{mode}:{value}'
        cached = self._repl_cache.get(cache_key)
        if cached is not None:
            return cached
        # One try per pass, not one per asset id that shares it; the next pass
        # tries again, as the connection or the file may be back by then
        if cache_key in self._repl_failed:
            return None
        if mode in _FILE_MODES:
            data = self._read_local(str(value))
        else:
            data = self._downloads.load(cache_key)
            if data is None:
                data = self._download_replacement(mode, value)
                if data:
                    self._downloads.save(cache_key, data)
                else:
                    data = self._downloads.load(cache_key, any_age=True)
        if data is None:
            self._repl_failed.add(cache_key)
        else:
            self._repl_cache[cache_key] = data
        return data

    def _download_replacement(self, mode: str, value) -> bytes | None:
        if mode == 'id':
            data = self._fetch_asset(int(value), ktx2=False)
            return data if data is not None else self._predownloaded(int(value))
        if mode == 'cdn':
            return self._http_get(str(value), with_place=False)[0]
        if mode == 'arms':
            return self._restyled_arm(str(value))
        return None

    def _restyled_arm(self, value: str) -> bytes | None:
        """Redraw one arm mesh; ``value`` is its asset id and the look."""
        asset_id, _, look = value.partition('|')
        original = self._fetch_asset(int(asset_id), ktx2=False)
        if original is None:
            return None
        from .mesh_restyle import restyled_body

        try:
            return restyled_body(original, look_from_value(look))
        except (ValueError, IndexError) as exc:
            log_buffer.log('Cache', f'Could not redraw arm mesh {asset_id}: {exc}')
            return None

    def _read_local(self, path: str) -> bytes | None:
        try:
            return Path(path).read_bytes()
        except OSError as exc:
            if path not in self._unreadable_logged:
                self._unreadable_logged.add(path)
                log_buffer.log('Cache', f'Local replacement unreadable {path}: {exc}')
            return None

    @staticmethod
    def _predownloaded(asset_id: int) -> bytes | None:
        """A private replacement asset Fleasion's proxy pre-downloaded earlier.

        Replacement uploads are often private to their author's game, so they
        cannot be fetched from another place; the old proxy path cached them.
        """
        for suffix in ('.dat', '.bin'):
            path = APP_CACHE_DIR / 'predownloaded' / f'{asset_id}{suffix}'
            try:
                data = path.read_bytes()
            except OSError:
                continue
            if data:
                return data
        return None

    def _body_for_target(self, target_body: bytes, mode: str, replacement: bytes | None):
        """Return (new body, problem) for one matched cache entry."""
        if mode == 'remove':
            body, kind = _blank_for_body(target_body)
            return body, (None if body is not None else f'cannot blank this asset ({kind})')
        assert replacement is not None
        if target_body[:12] == KTX2_MAGIC and _looks_like_image(replacement):
            key = fingerprint(replacement)[0]
            if key not in self._ktx2_conversions:
                self._ktx2_conversions[key] = _image_to_ktx2(replacement)
            converted = self._ktx2_conversions[key]
            if converted is None:
                return None, 'replacement image could not be converted to KTX2'
            return converted, None
        return replacement, None

    # -- rule gathering -------------------------------------------------- #

    def _sky_images(self) -> dict[int, str]:
        """Return the files that replace games' own sky images, if a sky is chosen."""
        name = getattr(self.config_manager, 'custom_sky', '')
        if not name or not getattr(self.config_manager, 'custom_sky_in_games', False):
            return {}
        from ..modifications.sky import game_sky_replacements

        return game_sky_replacements(name)

    def _arm_jobs(self) -> list[tuple[int, str, object]]:
        """Return the jobs for the arms the player picked, none for the normal ones."""
        choice = getattr(self.config_manager, 'arms', None)
        if not isinstance(choice, ArmsChoice) or choice.name == NORMAL:
            return []
        if choice.name == HIDDEN:
            return [(asset_id, 'remove', None) for asset_id in PHANTOM_FORCES_ARMS]
        return [
            (asset_id, 'arms', f'{asset_id}|{choice.value}') for asset_id in PHANTOM_FORCES_ARMS
        ]

    def _concrete_jobs(self):
        """Flatten enabled rules into jobs.

        Returns ``(jobs, skipped, strip_texture_packs)``: jobs are
        (original_id, mode, value) for real asset ids, skipped are (key, reason)
        for selectors this path cannot resolve, and the flag says whether an
        enabled rule removes every TexturePack.
        """
        jobs: list[tuple[int, str, object]] = []
        if not getattr(self.config_manager, 'proxy_features_enabled', True):
            # Proxy features off: no rule applies, so every replacement is undone
            return jobs, [], False
        if paused_for_studio(self.config_manager):
            # Studio reads the same cache, so nothing may be replaced meanwhile
            return jobs, [], False
        replacements, removals, cdn, local = self.config_manager.get_all_replacements()
        get_volumes = getattr(self.config_manager, 'get_replacement_volumes', None)
        self._volumes = get_volumes() if callable(get_volumes) else {}
        skipped: list[tuple[object, str]] = []
        strip_texture_packs = False
        # Picked by the player, so they win over what a config does to a sky or the arms
        sky = self._sky_images()
        jobs.extend((asset_id, 'sky', path) for asset_id, path in sky.items())
        arms = self._arm_jobs()
        jobs.extend(arms)
        picked = sky.keys() | {asset_id for asset_id, _, _ in arms}

        def _is_concrete(key) -> bool:
            return isinstance(key, int) and key > _RESERVED_ASSET_TYPE_ID_MAX

        def _is_picked(key) -> bool:
            return isinstance(key, int) and key in picked

        for key, target in replacements.items():
            if _is_picked(key):
                continue
            if _is_concrete(key):
                jobs.append((key, 'id', int(target)))
            else:
                skipped.append((key, 'type/slot selector'))
        for key, url in cdn.items():
            if _is_picked(key):
                continue
            if _is_concrete(key):
                jobs.append((key, 'cdn', url))
            else:
                skipped.append((key, 'type/slot selector'))
        for key, path in local.items():
            if _is_picked(key):
                continue
            if _is_concrete(key):
                jobs.append((key, 'local', path))
            else:
                skipped.append((key, 'type/slot selector'))
        for key in removals:
            if _is_picked(key):
                continue
            if _is_concrete(key):
                jobs.append((key, 'remove', None))
            elif key in _TEXTUREPACK_KEYS:
                strip_texture_packs = True
            else:
                skipped.append((key, 'type/slot selector removal'))
        return jobs, skipped, strip_texture_packs

    # -- apply ------------------------------------------------------------ #

    def apply(self, should_stop: Callable[[], bool] | None = None) -> ApplyReport:
        """Apply all enabled rules to every available cache store.

        ``should_stop`` is polled during the slow parts; once it returns True
        the pass ends early with everything written so far recorded.
        """
        self._should_stop = should_stop or (lambda: False)
        report = ApplyReport()
        jobs, skipped, strip_texture_packs = self._concrete_jobs()
        report.skipped.extend(skipped)
        active_rules = {self._job_rule(orig, mode, value) for orig, mode, value in jobs}
        if strip_texture_packs:
            active_rules.add(_TEXTUREPACK_RULE)
        self._active_rules = active_rules
        self._placed = set()
        idle = not active_rules
        if idle and self._ledger.is_empty() and self._settled_rules == active_rules:
            return report

        targets = self.storage_targets()
        if not targets:
            for orig, _mode, _value in jobs:
                report.failed.append((orig, 'no rbx-storage cache found'))
            return report

        stores = self._open_stores(targets)
        if not stores:
            for orig, _mode, _value in jobs:
                report.unmatched.append(orig)
            return report
        try:
            # Undo first, so a rule that now targets the same entry rewrites it
            # and before indexing, which reads the whole cache and can take minutes
            self._undo_disabled(stores, active_rules, report)
            if idle:
                return report

            self._active_place = detect_current_place_id()
            self._failed_this_pass = set()
            self._repl_failed = set()
            report.place_id = self.place_id
            # Entries known by name come first: they need no index, and the game may
            # be about to load them
            if strip_texture_packs:
                self._strip_all(stores, self._strip_known_packs, report)
            self._place_known_rows(jobs, stores, report)
            if self._should_stop():
                report.interrupted = True
                return report
            for store in stores:
                key = self._ledger.store_key(store.db_path)
                if key not in self._index_meta:
                    self._index_meta[key] = self._index_store.load(key)
                self._index_meta[key] = store.build_index(self._index_meta[key], self._should_stop)
                self._index_store.save(key, self._index_meta[key])
            if strip_texture_packs:
                self._strip_all(stores, self._strip_related_packs, report)
            for orig_id, mode, value in jobs:
                if self._should_stop():
                    report.interrupted = True
                    return report
                try:
                    self._apply_one(orig_id, mode, value, stores, report)
                except Exception as exc:
                    report.failed.append((orig_id, f'{type(exc).__name__}: {exc}'))
        finally:
            for store in stores:
                store.close()
            self._ledger.save()
            self._log_pass(report, idle=idle)
        return report

    def undo_all(self) -> ApplyReport:
        """Clear everything Fleasion wrote out of the cache, for when it closes.

        Nothing keeps the replacements up to date after that, and Studio reads the
        same cache, so both have to get their own assets again.
        """
        report = ApplyReport()
        for key, meta in self._index_meta.items():
            self._index_store.save(key, meta, force=True)
        if self._ledger.is_empty():
            return report
        stores = self._open_stores(self.storage_targets())
        try:
            self._undo_disabled(stores, set(), report)
        finally:
            for store in stores:
                store.close()
            self._ledger.save()
        self._log_pass(report, idle=True)
        return report

    @staticmethod
    def _open_stores(targets: list[Path]) -> list[RbxStorage]:
        stores: list[RbxStorage] = []
        for path in targets:
            store = RbxStorage(path)
            store.open()
            if store.has_files_table():
                stores.append(store)
            else:
                # Roblox has not created its cache yet (fresh launch)
                store.close()
        return stores

    @staticmethod
    def _strip_all(
        stores: list[RbxStorage], strip: Callable[[RbxStorage], int], report: ApplyReport
    ) -> None:
        for store in stores:
            try:
                report.texturepack_maps_stripped += strip(store)
            except Exception as exc:
                report.failed.append(
                    (TEXTURE_PACK_TYPE_ID, f'TexturePack strip: {type(exc).__name__}: {exc}')
                )

    def _log_pass(self, report: ApplyReport, *, idle: bool) -> None:
        """Log what a pass did; with no rules enabled, only when it undid something."""
        if idle:
            if report.restored:
                log_buffer.log(
                    'Cache',
                    f'Replacements off: cleared {report.restored} replaced assets '
                    f'in {report.restore_seconds:.0f} s; '
                    'rejoin the game or reopen Studio to see the originals',
                )
            if report.restore_failed:
                log_buffer.log(
                    'Cache', f'{report.restore_failed} assets could not be cleared yet, retrying'
                )
            return
        log_buffer.log('Cache', f'Cache apply: {report.summary()}')
        self._log_failure_reasons(report)

    def _log_failure_reasons(self, report: ApplyReport) -> None:
        """Log why assets failed, grouped by reason, when the reasons change."""
        reasons: dict[str, int] = {}
        for _asset, reason in report.failed:
            reasons[reason] = reasons.get(reason, 0) + 1
        ranked = sorted(reasons.items(), key=lambda kv: -kv[1])
        note = '; '.join(f'{count} x {reason}' for reason, count in ranked)
        if note and note != self._failure_note:
            log_buffer.log('Cache', f'Failed: {note}')
        self._failure_note = note

    def _locate(self, store: RbxStorage, candidates: list[bytes]) -> list[str]:
        """Find the cache entries holding an asset, strongest method first."""
        for candidate in candidates:
            entry_id = store.find_entry_for_body(candidate)
            if entry_id is not None:
                return [entry_id]
        for candidate in candidates:
            if candidate[:12] == KTX2_MAGIC:
                content_hash = ktx2_kvd(candidate).get('contentHash')
                if content_hash:
                    ids = store.find_ktx2_by_content_hash(content_hash)
                    if ids:
                        return ids
        for candidate in candidates:
            entry_id = store.find_similar_mesh(candidate)
            if entry_id is not None:
                return [entry_id]
        for candidate in candidates:
            # Re-processed meshes (rebuilt LODs) only share their vertices
            ids = store.find_meshes_by_geometry(candidate)
            if ids:
                return ids
        return []

    def _job_volume(self, orig_id: int, mode: str) -> int:
        return DEFAULT_VOLUME if mode == 'remove' else self._volumes.get(orig_id, DEFAULT_VOLUME)

    def _job_rule(self, orig_id: int, mode: str, value: object) -> str:
        return _rule_key(orig_id, mode, value, self._job_volume(orig_id, mode))

    def _prepared_replacement(
        self, orig_id: int, mode: str, value: object
    ) -> tuple[bytes | None, str | None]:
        """Return (replacement at the rule's volume, problem); removals have neither."""
        if mode == 'remove':
            return None, None
        replacement = self._replacement_bytes(mode, value)
        if replacement is None:
            return None, f'could not resolve replacement ({mode})'
        volume = self._job_volume(orig_id, mode)
        if volume == DEFAULT_VOLUME:
            return replacement, None
        if not looks_like_audio(replacement):
            return None, 'volume only applies to sounds'
        scaled = change_volume(replacement, volume)
        if scaled is None:
            return None, f'could not change sound volume to {volume}%'
        return scaled, None

    def _place_known_rows(
        self, jobs: list[tuple[int, str, object]], stores: list[RbxStorage], report: ApplyReport
    ) -> None:
        """Fill the entries assets will be loaded from, loaded before or not.

        Entries remembered from earlier are filled right away; then Roblox is
        asked for the current ones, and those that are new are filled too.
        """
        self._place_jobs(jobs, stores, report)
        # There is nothing to put in the entries of a rule whose file is missing
        usable = [job for job in jobs if job[1] not in _FILE_MODES or Path(str(job[2])).is_file()]
        changed = self._rows.look_up((orig for orig, _, _ in usable), self._should_stop)
        self._place_jobs([job for job in jobs if job[0] in changed], stores, report)

    def _job_rows(self, orig_id: int, mode: str) -> dict[str, str]:
        """Return the entries a job fills; Roblox loads skies as the plain image only."""
        rows = self._rows.rows(orig_id)
        return {row: kind for row, kind in rows.items() if kind == RAW} if mode == 'sky' else rows

    def _place_jobs(
        self, jobs: list[tuple[int, str, object]], stores: list[RbxStorage], report: ApplyReport
    ) -> None:
        pending: list[tuple[int, str, object]] = []
        for job in jobs:
            if not self._rows.rows(job[0]):
                continue
            if self._already_placed(job, stores):
                self._placed.add(job[0])
            else:
                pending.append(job)
        # Rules can share one replacement, which only has to be downloaded once
        wanted = {
            f'{mode}:{value}': (mode, value) for _orig, mode, value in pending if mode != 'remove'
        }
        with ThreadPoolExecutor(_DOWNLOAD_WORKERS) as pool:
            # Only fills the download cache the loop below reads from
            list(
                pool.map(
                    lambda source: (
                        None if self._should_stop() else self._replacement_bytes(*source)
                    ),
                    wanted.values(),
                )
            )
        for orig_id, mode, value in pending:
            if self._should_stop():
                return
            replacement, problem = self._prepared_replacement(orig_id, mode, value)
            if problem is not None:
                # Reported when the same rule goes through _apply_one
                continue
            rule = self._job_rule(orig_id, mode, value)
            try:
                filled = [
                    self._write_row(store, row, kind, (orig_id, mode, rule), replacement, report)
                    for store in stores
                    for row, kind in self._job_rows(orig_id, mode).items()
                ]
            except (OSError, sqlite3.Error, _UnplaceableError) as exc:
                log_buffer.log('Cache', f'Could not fill the entries of {orig_id}: {exc}')
                continue
            if all(filled):
                self._placed.add(orig_id)

    def _already_placed(self, job: tuple[int, str, object], stores: list[RbxStorage]) -> bool:
        """Return whether every known entry of a job still holds what it wrote there."""
        orig_id, mode, value = job
        if mode == 'local':
            # The file may have been edited since
            return False
        rule = self._job_rule(orig_id, mode, value)
        for store in stores:
            for row in self._job_rows(orig_id, mode):
                rec = self._ledger.record(store.db_path, row)
                blob = store.read_blob(row) if rec is not None and rec.rule == rule else None
                entry = parse_rbxh(blob) if blob else None
                if rec is None or entry is None:
                    return False
                if fingerprint(entry.body) != (rec.written_md5, rec.written_size):
                    return False
                if mode == 'remove' and _blank_for_body(entry.body)[0] != entry.body:
                    # Blanked by a version that used another body
                    return False
        return True

    def _write_row(
        self,
        store: RbxStorage,
        entry_id: str,
        kind: str,
        job: tuple[int, str, str],
        replacement: bytes | None,
        report: ApplyReport,
    ) -> bool:
        """Make one entry hold a job's body; return whether it does.

        ``job`` is (asset id, mode, rule key). A missing entry is added, so the
        game finds it on its first load.
        """
        orig_id, mode, rule = job
        rec = self._ledger.record(store.db_path, entry_id)
        if rec is not None and rec.rule != rule and rec.rule in self._active_rules:
            # Two replaced assets are the same file; the first rule keeps it
            return True
        blob = store.read_blob(entry_id)
        if blob is None and store.is_unreadable(entry_id):
            return False
        entry = parse_rbxh(blob) if blob else None
        ours = (
            entry is not None
            and rec is not None
            and fingerprint(entry.body) == (rec.written_md5, rec.written_size)
        )
        if entry is not None and not ours:
            sample = entry.body
        elif kind in KIND_HEADS:
            sample = KIND_HEADS[kind]
        else:
            saved = self._ledger.backup(store.db_path, entry_id)
            sample = saved or (self._fetch_asset(orig_id, ktx2=False) if mode == 'remove' else b'')
        body, problem = self._body_for_target(sample or b'', mode, replacement)
        if body is None:
            raise _UnplaceableError(problem or 'no body')
        if entry is None:
            # Recorded first, so an entry Fleasion added is always undone
            self._record_write(store, entry_id, rule, body, body)
            store.insert_entries({entry_id: body})
        elif entry.body == body:
            self._record_write(store, entry_id, rule, body, body)
            return True
        elif store.replace_entry_body(entry_id, body):
            self._record_write(store, entry_id, rule, entry.body, body)
        else:
            return False
        report.entries_written += 1
        return True

    def _apply_one(
        self, orig_id: int, mode: str, value: object, stores: list[RbxStorage], report: ApplyReport
    ) -> None:
        """Replace the forms of an asset the game cached that were not predicted."""
        replacement, problem = self._prepared_replacement(orig_id, mode, value)
        if problem is not None:
            report.failed.append((orig_id, problem))
            return
        placed = orig_id in self._placed
        if (
            placed
            and self._rows.is_current(orig_id)
            and (mode == 'sky' or set(self._rows.rows(orig_id).values()) == {RAW})
        ):
            # Sounds and plain images are only ever cached as the uploaded file
            report.applied.append(orig_id)
            return
        candidates = self._original_candidate_bodies(orig_id)
        if not candidates and not placed:
            report.failed.append((orig_id, 'could not download original (private to another place?)'))
            return
        rule = self._job_rule(orig_id, mode, value)

        held = 0
        for store in stores:
            for entry_id in self._locate(store, candidates):
                try:
                    held += self._write_row(
                        store, entry_id, RAW, (orig_id, mode, rule), replacement, report
                    )
                except _UnplaceableError as exc:
                    report.failed.append((orig_id, str(exc)))
                    return
        if held or placed:
            report.applied.append(orig_id)
        else:
            if replacement is not None:
                self._adopt_earlier_write(stores, rule, replacement)
            # Not in the cache (yet): the game has not loaded this asset.
            report.unmatched.append(orig_id)

    def _adopt_earlier_write(self, stores: list[RbxStorage], rule: str, replacement: bytes) -> None:
        """Record an entry this rule replaced before the ledger existed.

        Its original is gone, so turning the rule off drops the entry and Roblox
        downloads the asset again.
        """
        for store in stores:
            entry_id = store.find_entry_for_body(replacement)
            if entry_id is not None and not self._ledger.has(store.db_path, entry_id):
                self._record_write(store, entry_id, rule, replacement, replacement)

    def _strip_known_packs(self, store: RbxStorage) -> int:
        """Make every known TexturePack slot fail to load ("remove TexturePack").

        The proxy used to drop TexturePack assets from the client's batch
        request, so their surfaces fell back to plain materials. The cache does
        the same when a slot texture's body is not an image: Roblox logs the
        load as failed and does not download it again. The slots are those of
        the redirects Roblox cached for asset type 63, on this PC now or
        earlier, and of the list shipped with Fleasion. The entry of a slot
        follows from its CDN hash, so it is filled even before a map loads it.
        """
        links = store.redirect_urls_for_asset_type(TEXTURE_PACK_TYPE_ID)
        seen = self._load_pack_hash_map()
        before = dict(seen)
        for cdn_hash in links:
            seen.setdefault(cdn_hash, '')
        missing: dict[str, bytes] = {}
        broken = 0
        for cdn_hash in sorted(seen.keys() | _known_pack_hashes()):
            if self._should_stop():
                break
            entry_id = content_entry_id(cdn_hash, TEXTURE_PACK_TYPE_ID)
            if entry_id is None:
                continue
            blob = store.read_blob(entry_id)
            entry = parse_rbxh(blob) if blob else None
            if entry is None:
                if not store.is_unreadable(entry_id):
                    missing[entry_id] = _REMOVED_TEXTURE
            elif entry.body != _REMOVED_TEXTURE:
                seen[cdn_hash] = ktx2_kvd(entry.body).get('contentHash', '')
                broken += self._remove_pack(store, entry_id, entry.body)
        if missing:
            # Recorded first, so an entry Fleasion added is always undone
            for entry_id in missing:
                self._ledger.note(
                    store.db_path, entry_id, _TEXTUREPACK_RULE, _REMOVED_TEXTURE, _REMOVED_TEXTURE
                )
            self._ledger.save()
            store.insert_entries(missing)
        if seen != before:
            self._save_pack_hash_map(seen)
        removed = len(store.inline_entries_ending_with(_REMOVED_TEXTURE))
        note = (
            f'TexturePack: {len(links)} map links cached, {broken} loaded textures removed, '
            f'{len(missing)} removed ahead of loading, {removed} removed so far'
        )
        if note != self._strip_note:
            log_buffer.log('Cache', note)
            self._strip_note = note
        return broken + len(missing)

    def _strip_related_packs(self, store: RbxStorage) -> int:
        """Remove cached mip packs that share a texture with a known TexturePack slot."""
        broken = 0
        for content_hash in {value for value in self._load_pack_hash_map().values() if value}:
            if self._should_stop():
                break
            for entry_id in store.find_ktx2_by_content_hash(content_hash):
                blob = store.read_blob(entry_id)
                entry = parse_rbxh(blob) if blob else None
                if entry is not None:
                    broken += self._remove_pack(store, entry_id, entry.body)
        return broken

    def _remove_pack(self, store: RbxStorage, entry_id: str, original: bytes) -> bool:
        if not store.replace_entry_body(entry_id, _REMOVED_TEXTURE):
            return False
        self._record_write(store, entry_id, _TEXTUREPACK_RULE, original, _REMOVED_TEXTURE)
        return True

    def _record_write(
        self, store: RbxStorage, entry_id: str, rule: str, original: bytes, written: bytes
    ) -> None:
        """Record one overwritten entry on disk at once.

        A pass can take minutes; if Fleasion closed before a save at its end,
        nothing would know these entries are replaced and they would stay so.
        """
        self._ledger.note(store.db_path, entry_id, rule, original, written)
        self._ledger.save()

    def _undo_disabled(
        self, stores: list[RbxStorage], active_rules: set[str], report: ApplyReport
    ) -> None:
        """Put back everything whose rule is off, recorded in the ledger or not."""
        rules_changed = active_rules != self._settled_rules
        started = time.monotonic()
        for store in stores:
            try:
                if active_rules:
                    self._restore_disabled(store, active_rules, report)
                else:
                    report.restored += self._clear_recorded(store)
                if rules_changed:
                    report.restored += self._drop_unrecorded(store, active_rules)
            except Exception as exc:
                report.restore_failed += 1
                log_buffer.log(
                    'Cache', f'Restoring disabled rules failed: {type(exc).__name__}: {exc}'
                )
        report.restore_seconds = time.monotonic() - started
        if not report.restore_failed:
            self._settled_rules = active_rules

    def _clear_recorded(self, store: RbxStorage) -> int:
        """Drop every entry Fleasion ever wrote, for when nothing is replaced any more.

        Roblox and Studio share this cache and download the originals again. That
        also gets rid of entries whose saved original was itself a replacement.
        """
        records = self._ledger.records(store.db_path)
        if not records:
            return 0
        dropped = store.delete_entries(records)
        self._ledger.clear(store.db_path)
        return dropped

    def _restore_disabled(
        self, store: RbxStorage, active_rules: set[str], report: ApplyReport
    ) -> None:
        """Undo recorded entries whose rule is no longer enabled.

        An entry is only touched while it still holds the body Fleasion wrote.
        It gets its saved original back, or is dropped when there is none so
        Roblox downloads the asset again. An entry that cannot be read or
        written now keeps its record, so the next pass tries again.
        """
        # Dropped together: a commit for each of thousands takes far too long
        to_drop: list[str] = []
        for entry_id, rec in self._ledger.records(store.db_path).items():
            if rec.rule in active_rules:
                continue
            try:
                blob = store.read_blob(entry_id)
                if blob is None and store.is_unreadable(entry_id):
                    report.restore_failed += 1
                    continue
                entry = parse_rbxh(blob) if blob else None
                written = (rec.written_md5, rec.written_size)
                if entry is not None and fingerprint(entry.body) == written:
                    original = (
                        self._ledger.backup(store.db_path, entry_id) if rec.has_backup else None
                    )
                    if original is None:
                        to_drop.append(entry_id)
                        continue
                    report.restored += int(store.replace_entry_body(entry_id, original))
            except (OSError, sqlite3.Error) as exc:
                report.restore_failed += 1
                log_buffer.log(
                    'Cache', f'Could not restore {entry_id}: {type(exc).__name__}: {exc}'
                )
                continue
            self._ledger.forget(store.db_path, entry_id)
        if not to_drop:
            return
        try:
            report.restored += store.delete_entries(to_drop)
        except sqlite3.Error as exc:
            report.restore_failed += len(to_drop)
            log_buffer.log('Cache', f'Could not drop {len(to_drop)} replaced assets: {exc}')
            return
        for entry_id in to_drop:
            self._ledger.forget(store.db_path, entry_id)

    def _drop_unrecorded(self, store: RbxStorage, active_rules: set[str]) -> int:
        """Drop removed assets that no ledger record covers; return how many.

        Older versions wrote them without a record, or closed before saving it.
        The blank body does not say which asset it replaced, so once any removal
        rule goes off all of them are dropped: Roblox downloads the originals
        again, and rules that are still on blank theirs again.
        """
        tails: list[tuple[bytes, int]] = []
        if _TEXTUREPACK_RULE not in active_rules:
            tails.append((_REMOVED_TEXTURE, 0))
        turned_off = (self._settled_rules or set()) - active_rules
        if any('|remove|' in rule for rule in turned_off) or not any(
            '|remove|' in rule for rule in active_rules
        ):
            tails.append((_CLEAR_PNG, 0))
            tails.extend((body, 0) for name in _BLANK_ASSETS if (body := _bundled_empty(name)))
            solid = _solid_ktx2(bytes(_RGBA_PIXEL_BYTES))
            if solid is not None:
                # Any colour: only the single pixel at the end differs
                tails.append((solid[:-_RGBA_PIXEL_BYTES], _RGBA_PIXEL_BYTES))
        found: set[str] = set()
        for tail, trailing in tails:
            for entry_id in store.inline_entries_ending_with(tail, trailing):
                if self._ledger.has(store.db_path, entry_id):
                    continue
                blob = store.read_blob(entry_id)
                entry = parse_rbxh(blob) if blob else None
                if entry is not None and len(entry.body) == len(tail) + trailing:
                    found.add(entry_id)
        return store.delete_entries(found) if found else 0

    @staticmethod
    def _load_pack_hash_map() -> dict[str, str]:
        try:
            data = json.loads(_PACK_HASH_MAP.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}

    @staticmethod
    def _save_pack_hash_map(known: dict[str, str]) -> None:
        try:
            _PACK_HASH_MAP.parent.mkdir(parents=True, exist_ok=True)
            _PACK_HASH_MAP.write_text(json.dumps(known, indent=0, sort_keys=True), encoding='utf-8')
        except OSError as exc:
            log_buffer.log('Cache', f'Could not save TexturePack hash map: {exc}')
