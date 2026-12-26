"""Reader/writer for Roblox's local HTTP asset cache (``rbx-storage``).

Roblox 0.751 verifies TLS against a CA bundle compiled into the client binary,
so the MITM proxy can no longer intercept asset traffic without modifying the
client (which anti-cheat detects). The supported, client-untouched way to swap
an asset is to edit the entry Roblox already wrote to its own on-disk cache and
let it serve the replacement on the next load.

The cache lives in ``rbx-storage.db`` (SQLite). Each row of the ``files`` table
is one cached HTTP response, wrapped in an ``RBXH`` container:

    "RBXH" | u32 version | u32 urlLen | url | u8 flag | u32 httpStatus
           | u32 headerLen | u32 headerSum | u32 bodyLen | u32 bodySum
           | u32 reserved | response-headers | body

All integers are little-endian. ``headerSum``/``bodySum`` are XXH32 (seed
``0x00C4E564``) over the response headers and the body; they are ``0`` when that
section is empty. Roblox re-downloads an entry whose ``bodySum`` does not match
its body, so a replacement must recompute ``bodyLen`` and ``bodySum``.

Rows whose body is at most ``INLINE_MAX`` bytes keep the whole RBXH blob inline
in the ``content`` column; larger ones store it as a file at
``rbx-storage/<first two hex of id>/<id>`` with ``content`` set to NULL. The
``size`` column is the full stored length including the wrapper.

The 16-byte ``id`` of a row is a hash of the request that filled it, which
``rbx_cache_key`` works out, so rows can be written before Roblox downloads the
asset. Rows of requests Fleasion cannot predict are located by content
fingerprint instead (MD5 + length of the body), as rbxcache/ReCache do.
"""

from __future__ import annotations

from .mesh_geometry import mesh_signature, signatures_match
import hashlib
import os
import re
import sqlite3
import struct
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import xxhash

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

# The XXH32 seed Roblox uses for the RBXH header/body checksums. Recovered by
# brute force and verified against a live 0.751 cache (every non-empty
# headerSum and clean bodySum matched).
RBXH_XXH32_SEED = 0x00C4E564

MAGIC = b'RBXH'

# Roblox keeps entries up to this body... (actually full-blob) size inline in
# the DB and spills larger ones to a file. rbxcache uses 7000 as the threshold.
INLINE_MAX = 7000
CONTENT_CATEGORY = 10
REDIRECT_CATEGORY = 11
# Roblox picks the CDN per user and region, e.g. contentdelivery.roblox.com/v1/bytes
# or fts.rbxcdn.com/v2, so any of its hosts counts; the path ends in the content hash
_CDN_URL_RE = re.compile(
    r'https://(?:[a-z0-9-]+\.)+(?:roblox|rbxcdn)\.com/(?:[^?\s]*/)?([^/?\s]+)(?:\?\S*)?',
    re.IGNORECASE,
)

# HTTP status that marks a real cached body (not a redirect/placeholder).
_HTTP_OK = 200
_RBXH_VERSION = 2


_MASK = 0xFFFFFFFF


def xxh32(data: bytes, seed: int = RBXH_XXH32_SEED) -> int:
    """Return the 32-bit XXH32 digest of ``data`` with ``seed``."""
    return xxhash.xxh32_intdigest(data, seed)


def rbxh_checksum(data: bytes) -> int:
    """RBXH header/body checksum: XXH32 with Roblox's seed, 0 for empty data."""
    if not data:
        return 0
    return xxh32(data, RBXH_XXH32_SEED)


# --------------------------------------------------------------------------- #
# RBXH container parsing / rebuilding.                                         #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class RbxhEntry:
    """A parsed RBXH cache blob."""

    version: int
    url: str
    flag: int
    status: int
    header_len: int
    header_sum: int
    body_len: int
    body_sum: int
    reserved: int
    headers: bytes
    body: bytes
    body_offset: int  # where the body starts within the raw blob

    @property
    def has_body(self) -> bool:
        return self.status == _HTTP_OK and self.body_len > 0 and len(self.body) == self.body_len


def parse_rbxh(blob: bytes) -> RbxhEntry | None:
    """Parse a raw RBXH blob, or return None if it is not one / is truncated."""
    if len(blob) < 37 or blob[:4] != MAGIC:
        return None
    try:
        version = struct.unpack_from('<I', blob, 4)[0]
        url_len = struct.unpack_from('<I', blob, 8)[0]
        o = 12 + url_len
        if o + 25 > len(blob):
            return None
        url = blob[12:o].decode('utf-8', 'replace')
        flag = blob[o]
        status = struct.unpack_from('<I', blob, o + 1)[0]
        header_len = struct.unpack_from('<I', blob, o + 5)[0]
        header_sum = struct.unpack_from('<I', blob, o + 9)[0]
        body_len = struct.unpack_from('<I', blob, o + 13)[0]
        body_sum = struct.unpack_from('<I', blob, o + 17)[0]
        reserved = struct.unpack_from('<I', blob, o + 21)[0]
        headers_at = o + 25
        body_at = headers_at + header_len
        if body_at > len(blob):
            return None
        headers = blob[headers_at:body_at]
        body = blob[body_at:]
    except struct.error:
        return None
    return RbxhEntry(
        version=version,
        url=url,
        flag=flag,
        status=status,
        header_len=header_len,
        header_sum=header_sum,
        body_len=body_len,
        body_sum=body_sum,
        reserved=reserved,
        headers=headers,
        body=body,
        body_offset=body_at,
    )


def build_with_new_body(blob: bytes, entry: RbxhEntry, new_body: bytes) -> bytes:
    """Return a copy of ``blob`` with its body replaced and checksum/length fixed.

    The URL, flag, status, response headers and ``headerSum`` are preserved; only
    ``bodyLen``, ``bodySum`` and the body change. ``entry`` must come from
    ``parse_rbxh(blob)``.
    """
    o = 12 + len(entry.url.encode('utf-8', 'replace'))
    # Recompute o robustly from the stored url_len rather than the decoded url,
    # which may differ in length after a lossy 'replace' decode.
    url_len = struct.unpack_from('<I', blob, 8)[0]
    o = 12 + url_len
    out = bytearray(blob[: entry.body_offset])
    struct.pack_into('<I', out, o + 13, len(new_body) & _MASK)  # bodyLen
    struct.pack_into('<I', out, o + 17, rbxh_checksum(new_body))  # bodySum
    return bytes(out) + new_body


def build_content_blob(body: bytes) -> bytes:
    """Wrap a body the way Roblox stores CDN downloads: no URL and no headers."""
    return (
        MAGIC
        + struct.pack('<II', _RBXH_VERSION, 0)
        + struct.pack('<BIIIIII', 0, _HTTP_OK, 0, 0, len(body), rbxh_checksum(body), 0)
        + body
    )


def fingerprint(body: bytes) -> tuple[str, int]:
    """Return the (md5 hex, length) fingerprint used to locate an asset's entry."""
    return hashlib.md5(body).hexdigest(), len(body)


# --------------------------------------------------------------------------- #
# The on-disk cache store.                                                     #
# --------------------------------------------------------------------------- #


KTX2_MAGIC = b'\xabKTX 20\xbb\r\n\x1a\n'


def ktx2_kvd(body: bytes) -> dict[str, str]:
    """Return a KTX2 file's key/value metadata (empty if not KTX2 / malformed).

    Roblox tags every transcoded texture with ``contentHash`` (stable per source
    texture, shared by all of its mip packs), ``packIndex``, ``colorSpace`` and
    average-colour keys.
    """
    if len(body) < 80 or body[:12] != KTX2_MAGIC:
        return {}
    try:
        kvd_offset, kvd_length = struct.unpack_from('<II', body, 56)
    except struct.error:
        return {}
    end = kvd_offset + kvd_length
    if kvd_offset < 80 or end > len(body):
        return {}
    out: dict[str, str] = {}
    pos = kvd_offset
    while pos + 4 <= end:
        n = struct.unpack_from('<I', body, pos)[0]
        pos += 4
        if n <= 0 or pos + n > end:
            break
        item = body[pos : pos + n]
        pos += n + ((-(pos + n)) % 4)
        if b'\x00' in item:
            key, value = item.split(b'\x00', 1)
            out[key.decode('latin-1')] = value.rstrip(b'\x00').decode('latin-1')
    return out


def byte_similarity(a: bytes, b: bytes) -> float:
    """Fraction of identical bytes between two equal-length buffers (0 if unequal)."""
    if len(a) != len(b) or not a:
        return 0.0
    diff = (int.from_bytes(a, 'little') ^ int.from_bytes(b, 'little')).to_bytes(len(a), 'little')
    return diff.count(0) / len(a)


@dataclass(frozen=True, slots=True)
class ReplaceResult:
    matched: bool
    entry_id: str | None = None
    detail: str = ''


class RbxStorage:
    """Read and edit one ``rbx-storage.db`` cache store.

    Not thread-safe; use one instance per thread, or guard externally. Open with
    a context manager so the SQLite connection is always closed.
    """

    def __init__(self, db_path: str | os.PathLike[str]):
        self.db_path = Path(db_path)
        self.blob_dir = self.db_path.with_name(self.db_path.stem)  # "rbx-storage"
        self._con: sqlite3.Connection | None = None
        # Lazy content-fingerprint index: body_len -> {md5: id_hex}
        self._by_size: dict[int, dict[str, str]] | None = None
        # KTX2 textures by Roblox contentHash (all mip packs of one texture).
        self._ktx_by_hash: dict[str, list[str]] = {}
        # Meshes by body length, for near-matching client-processed meshes.
        self._mesh_by_len: dict[int, list[str]] = {}
        self._ktx_info: dict[str, dict[str, str]] = {}
        self._mesh_by_geometry: dict[int, list[tuple[str, tuple[float, ...]]]] = {}

    # -- lifecycle -------------------------------------------------------- #

    def __enter__(self) -> RbxStorage:
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def open(self) -> None:
        if self._con is None:
            # A short busy timeout lets us coexist with Roblox touching the DB.
            self._con = sqlite3.connect(str(self.db_path), timeout=5.0)
            self._con.execute('PRAGMA busy_timeout=5000')

    def close(self) -> None:
        if self._con is not None:
            try:
                self._con.close()
            finally:
                self._con = None

    @property
    def exists(self) -> bool:
        return self.db_path.is_file()

    # -- low-level row access --------------------------------------------- #

    def _blob_path(self, id_hex: str) -> Path:
        return self.blob_dir / id_hex[:2] / id_hex

    def is_unreadable(self, id_hex: str) -> bool:
        """True when an entry's blob file exists but cannot be read right now."""
        return self._blob_path(id_hex).is_file() and self.read_blob(id_hex) is None

    def inline_entries_ending_with(self, tail: bytes, trailing: int = 0) -> list[str]:
        """Ids of inline entries that end with ``tail`` plus ``trailing`` more bytes.

        SQLite does the comparison, so this needs no content index.
        """
        assert self._con is not None
        rows = self._con.execute(
            'SELECT id FROM files WHERE content IS NOT NULL AND substr(content, ?, ?) = ?',
            (-(len(tail) + trailing), len(tail), tail),
        )
        return [bytes(raw_id).hex() for (raw_id,) in rows]

    def read_blob(self, id_hex: str) -> bytes | None:
        """Return the full RBXH blob for an entry id (inline or file-backed)."""
        assert self._con is not None
        row = self._con.execute(
            'SELECT content FROM files WHERE id = ?', (bytes.fromhex(id_hex),)
        ).fetchone()
        if row is None:
            return None
        if row[0] is not None:
            return bytes(row[0])
        try:
            return self._blob_path(id_hex).read_bytes()
        except OSError:
            return None

    def iter_entries(self):
        """Yield (id_hex, RbxhEntry) for every parseable cached response body.

        Reads inline content directly and file-backed blobs from disk. Skips
        rows that are not RBXH, redirects/placeholders, or empty.
        """
        assert self._con is not None
        for raw_id, content, size in self._con.execute('SELECT id, content, size FROM files'):
            id_hex = bytes(raw_id).hex()
            blob = bytes(content) if content is not None else self._read_blob_file(id_hex)
            if not blob:
                continue
            entry = parse_rbxh(blob)
            if entry is None or not entry.has_body:
                continue
            yield id_hex, entry

    def _read_blob_file(self, id_hex: str) -> bytes | None:
        try:
            return self._blob_path(id_hex).read_bytes()
        except OSError:
            return None

    # -- fingerprint index ------------------------------------------------ #

    def has_files_table(self) -> bool:
        """True once Roblox has created its ``files`` table."""
        assert self._con is not None
        row = self._con.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'files'"
        ).fetchone()
        return row is not None

    def build_index(
        self, prior: dict | None = None, should_stop: Callable[[], bool] | None = None
    ) -> dict:
        """Build the indexes used to locate assets by content.

        Returns per-entry metadata; pass it back as ``prior`` on the next call
        (on a fresh instance) to re-read only entries whose stored size or blob
        file changed. Reading a whole multi-hundred-MB cache every pass would
        otherwise thrash the disk while the game is running. ``should_stop`` ends
        the build early; what was read so far is still returned.
        """
        assert self._con is not None
        prior = prior or {}
        meta: dict[str, tuple] = {}
        index: dict[int, dict[str, str]] = {}
        ktx_by_hash: dict[str, list[str]] = {}
        mesh_by_len: dict[int, list[str]] = {}
        mesh_by_geometry: dict[int, list[tuple[str, tuple[float, ...]]]] = {}
        ktx_info: dict[str, dict[str, str]] = {}
        rows = self._con.execute('SELECT id, content IS NULL, size FROM files').fetchall()
        for raw_id, is_file, size in rows:
            id_hex = bytes(raw_id).hex()
            mtime = 0
            if is_file:
                try:
                    mtime = self._blob_path(id_hex).stat().st_mtime_ns
                except OSError:
                    continue
            stamp = (size, mtime)
            cached = prior.get(id_hex)
            if cached is not None and cached[0] == stamp:
                info = cached[1]
            else:
                if should_stop is not None and should_stop():
                    meta = {**prior, **meta}
                    break
                info = None
                blob = self.read_blob(id_hex)
                entry = parse_rbxh(blob) if blob else None
                if entry is not None and entry.has_body:
                    body = entry.body
                    kind = 'other'
                    kvd: dict[str, str] = {}
                    if body[:12] == KTX2_MAGIC:
                        kind = 'ktx2'
                        full = ktx2_kvd(body)
                        kvd = {
                            k: full[k]
                            for k in ('contentHash', 'colorSpace', 'avgRed', 'avgGreen', 'avgBlue')
                            if k in full
                        }
                        kvd['_solid1x1'] = '1' if (
                            int.from_bytes(body[20:24], 'little') == 1
                            and int.from_bytes(body[24:28], 'little') == 1
                        ) else '0'
                    elif body.startswith(b'version '):
                        kind = 'mesh'
                        signature = mesh_signature(body)
                        if signature is not None:
                            kvd = {
                                'nv': str(signature[0]),
                                'ext': ','.join(str(v) for v in signature[1]),
                            }
                    info = (hashlib.md5(body).hexdigest(), entry.body_len, kind, kvd)
            meta[id_hex] = (stamp, info)
            if info is None:
                continue
            md5, body_len, kind, kvd = info
            index.setdefault(body_len, {})[md5] = id_hex
            if kind == 'ktx2':
                ktx_info[id_hex] = kvd
                if kvd.get('contentHash'):
                    ktx_by_hash.setdefault(kvd['contentHash'], []).append(id_hex)
            elif kind == 'mesh':
                mesh_by_len.setdefault(body_len, []).append(id_hex)
                if kvd.get('nv'):
                    extent = tuple(float(v) for v in kvd['ext'].split(','))
                    mesh_by_geometry.setdefault(int(kvd['nv']), []).append((id_hex, extent))
        self._mesh_by_geometry = mesh_by_geometry
        self._by_size = index
        self._ktx_by_hash = ktx_by_hash
        self._mesh_by_len = mesh_by_len
        self._ktx_info = ktx_info
        return meta

    def find_by_fingerprint(self, md5_hex: str, size: int) -> str | None:
        """Return the entry id whose body matches (md5, size), or None."""
        if self._by_size is None:
            self.build_index()
        assert self._by_size is not None
        return self._by_size.get(size, {}).get(md5_hex)

    def find_entry_for_body(self, body: bytes) -> str | None:
        md5, size = fingerprint(body)
        return self.find_by_fingerprint(md5, size)

    def find_ktx2_by_content_hash(self, content_hash: str) -> list[str]:
        """Return every cached mip-pack entry of the texture with this contentHash."""
        if self._by_size is None:
            self.build_index()
        return list(self._ktx_by_hash.get(content_hash, ()))

    def find_similar_mesh(self, body: bytes, min_ratio: float = 0.98) -> str | None:
        """Find the cached copy of a mesh the client re-processed before caching.

        Roblox patches a few header fields of v7 meshes (e.g. the LODS lodType
        byte and recomputed bounds) before storing them, so the cached bytes are
        the downloaded mesh with 1-3 bytes changed and the same length.
        """
        if not body.startswith(b'version '):
            return None
        if self._by_size is None:
            self.build_index()
        head = body[:13]
        best: tuple[float, str | None] = (0.0, None)
        for id_hex in self._mesh_by_len.get(len(body), ()):
            blob = self.read_blob(id_hex)
            entry = parse_rbxh(blob) if blob else None
            if entry is None or entry.body[:13] != head:
                continue
            ratio = byte_similarity(body, entry.body)
            if ratio > best[0]:
                best = (ratio, id_hex)
        return best[1] if best[0] >= min_ratio else None

    def find_meshes_by_geometry(self, body: bytes) -> list[str]:
        """Cached meshes with the same vertices as ``body`` (count and bounds).

        Roblox rebuilds a v7 mesh's LOD chain before caching it, so the cached
        bytes and length differ from the download while the vertex set does not.
        """
        signature = mesh_signature(body)
        if signature is None:
            return []
        if self._by_size is None:
            self.build_index()
        return [
            id_hex
            for id_hex, extent in self._mesh_by_geometry.get(signature[0], ())
            if signatures_match(signature, (signature[0], (extent[0], extent[1], extent[2])))
        ]

    def redirect_urls_for_asset_type(self, asset_type_id: int) -> dict[str, str]:
        """CDN URLs of the cached redirects (category 11) for one asset type.

        Each redirect records the ``roblox-assettypeid`` of the asset it
        resolved, so this is the only place the cache says what type a body
        belongs to. Returns CDN content hash -> signed URL.
        """
        assert self._con is not None
        marker = f'roblox-assettypeid: {asset_type_id}\r'.encode()
        urls: dict[str, str] = {}
        for (content,) in self._con.execute(
            'SELECT content FROM files WHERE category = ? AND content IS NOT NULL',
            (REDIRECT_CATEGORY,),
        ):
            blob = bytes(content)
            if marker not in blob:
                continue
            entry = parse_rbxh(blob)
            match = _CDN_URL_RE.fullmatch(entry.url) if entry is not None else None
            if match is not None:
                urls[match.group(1).lower()] = match.group(0)
        return urls

    def ktx2_entries(self) -> dict[str, dict[str, str]]:
        """id -> indexed KTX2 metadata (contentHash, colorSpace, avg colours, _solid1x1)."""
        if self._by_size is None:
            self.build_index()
        return dict(self._ktx_info)

    # -- writing ---------------------------------------------------------- #

    def write_blob(self, id_hex: str, blob: bytes) -> None:
        """Store a full RBXH blob for an existing entry id (inline or file).

        Keeps the storage location consistent with Roblox's INLINE_MAX rule and
        updates ``size`` to the full blob length. The write is committed.
        """
        assert self._con is not None
        raw_id = bytes.fromhex(id_hex)
        blob_path = self._blob_path(id_hex)
        if len(blob) > INLINE_MAX:
            blob_path.parent.mkdir(parents=True, exist_ok=True)
            self._atomic_write(blob_path, blob)
            self._con.execute(
                'UPDATE files SET content = NULL, size = ? WHERE id = ?',
                (len(blob), raw_id),
            )
        else:
            self._con.execute(
                'UPDATE files SET content = ?, size = ? WHERE id = ?',
                (blob, len(blob), raw_id),
            )
            try:
                blob_path.unlink()
            except OSError:
                pass
        self._con.commit()

    def insert_entries(self, bodies: dict[str, bytes]) -> None:
        """Add content rows for downloads Roblox has not made yet, in one commit.

        Roblox looks a row up by id before it downloads, so it serves these as if
        it had cached them itself. An existing row with the same id is replaced.
        """
        assert self._con is not None
        now = time.time_ns() // 1_000_000
        rows: list[tuple[bytes, bytes | None, int, int, int, int]] = []
        for id_hex, body in bodies.items():
            blob = build_content_blob(body)
            inline = len(blob) <= INLINE_MAX
            if not inline:
                blob_path = self._blob_path(id_hex)
                blob_path.parent.mkdir(parents=True, exist_ok=True)
                self._atomic_write(blob_path, blob)
            rows.append(
                (
                    bytes.fromhex(id_hex),
                    blob if inline else None,
                    len(blob),
                    now,
                    CONTENT_CATEGORY,
                    now,
                )
            )
        with self._con:
            self._con.executemany(
                'INSERT OR REPLACE INTO files (id, content, size, atime, category, score, ttl) '
                'VALUES (?, ?, ?, ?, ?, ?, 0)',
                rows,
            )

    def delete_entry(self, id_hex: str) -> bool:
        """Drop an entry so Roblox re-downloads the original asset next time."""
        assert self._con is not None
        cur = self._con.execute('DELETE FROM files WHERE id = ?', (bytes.fromhex(id_hex),))
        self._con.commit()
        try:
            self._blob_path(id_hex).unlink()
        except OSError:
            pass
        return cur.rowcount > 0

    def delete_entries(self, ids: Iterable[str]) -> int:
        """Drop many entries in one commit; return how many there were.

        One commit per entry takes seconds for thousands of them, which is longer
        than Fleasion has while it closes.
        """
        assert self._con is not None
        wanted = list(ids)
        dropped = 0
        with self._con:
            for id_hex in wanted:
                cur = self._con.execute('DELETE FROM files WHERE id = ?', (bytes.fromhex(id_hex),))
                dropped += cur.rowcount
        for id_hex in wanted:
            try:
                self._blob_path(id_hex).unlink()
            except OSError:
                pass
        return dropped

    @staticmethod
    def _atomic_write(path: Path, data: bytes) -> None:
        fd, tmp_name = tempfile.mkstemp(prefix=f'.{path.name}.', dir=str(path.parent))
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
            tmp = None
        finally:
            if tmp is not None:
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def replace_entry_body(self, id_hex: str, new_body: bytes) -> bool:
        """Swap one entry's body for ``new_body`` with a recomputed checksum."""
        blob = self.read_blob(id_hex)
        if blob is None:
            return False
        entry = parse_rbxh(blob)
        if entry is None:
            return False
        self.write_blob(id_hex, build_with_new_body(blob, entry, new_body))
        if self._by_size is not None:
            # Keep the index coherent: the old fingerprint is gone, the new one
            # now points at this id.
            old_md5 = hashlib.md5(entry.body).hexdigest()
            self._by_size.get(entry.body_len, {}).pop(old_md5, None)
            self._by_size.setdefault(len(new_body), {})[hashlib.md5(new_body).hexdigest()] = id_hex
            ids = self._mesh_by_len.get(entry.body_len)
            if ids and id_hex in ids:
                ids.remove(id_hex)
            info = self._ktx_info.pop(id_hex, None)
            if info is not None:
                same_texture = self._ktx_by_hash.get(info.get('contentHash', ''))
                if same_texture and id_hex in same_texture:
                    same_texture.remove(id_hex)
        return True

    def replace_body_for_original(self, original_body: bytes, new_body: bytes) -> ReplaceResult:
        """Find the entry caching ``original_body`` and swap in ``new_body``."""
        id_hex = self.find_entry_for_body(original_body)
        if id_hex is None:
            md5, size = fingerprint(original_body)
            return ReplaceResult(False, None, f'no cache entry for md5={md5[:12]} size={size}')
        if self.replace_entry_body(id_hex, new_body):
            return ReplaceResult(True, id_hex, 'replaced')
        return ReplaceResult(False, id_hex, 'entry vanished during write')
