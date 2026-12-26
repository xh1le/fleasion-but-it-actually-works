"""Remember which cache entries Fleasion overwrote, so they can be undone.

A cache replacement outlives its rule: Roblox keeps serving the replaced body
until it happens to download the asset again. Every entry the applier writes is
recorded here with the rule that wrote it and a copy of the body it replaced.
When that rule is no longer enabled, the copy is written back. Entries without a
copy, because Fleasion added them before Roblox downloaded the asset, are dropped
so Roblox downloads the original.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from ..utils import log_buffer
from .rbx_storage import fingerprint

if TYPE_CHECKING:
    from pathlib import Path


@dataclass
class LedgerRecord:
    """One overwritten cache entry."""

    rule: str
    written_md5: str
    written_size: int
    has_backup: bool


class AppliedLedger:
    """Persistent record of overwritten entries, per rbx-storage database.

    Parameters
    ----------
    root:
        Folder holding ``ledger.json`` and the backed-up original bodies.
    """

    def __init__(self, root: Path) -> None:
        self._root = root
        self._index_path = root / 'ledger.json'
        self._records: dict[str, dict[str, LedgerRecord]] = {}
        self._dirty = False
        self._load()

    # -- persistence ------------------------------------------------------ #

    def _load(self) -> None:
        try:
            loaded: Any = json.loads(self._index_path.read_text(encoding='utf-8'))
        except OSError, ValueError:
            return
        if not isinstance(loaded, dict):
            return
        for store_key, entries in cast('dict[str, Any]', loaded).items():
            if not isinstance(entries, dict):
                continue
            records: dict[str, LedgerRecord] = {}
            for entry_id, raw in cast('dict[str, Any]', entries).items():
                try:
                    records[entry_id] = LedgerRecord(
                        rule=str(raw['rule']),
                        written_md5=str(raw['written_md5']),
                        written_size=int(raw['written_size']),
                        has_backup=bool(raw['has_backup']),
                    )
                except KeyError, TypeError, ValueError:
                    continue
            self._records[store_key] = records

    def save(self) -> None:
        """Write the ledger to disk if it changed."""
        if not self._dirty:
            return
        data = {
            store_key: {
                entry_id: {
                    'rule': rec.rule,
                    'written_md5': rec.written_md5,
                    'written_size': rec.written_size,
                    'has_backup': rec.has_backup,
                }
                for entry_id, rec in entries.items()
            }
            for store_key, entries in self._records.items()
            if entries
        }
        try:
            self._root.mkdir(parents=True, exist_ok=True)
            # Swapped in whole, so a crash never leaves a half-written ledger
            partial = self._index_path.with_suffix('.tmp')
            partial.write_text(json.dumps(data, indent=1, sort_keys=True), encoding='utf-8')
            partial.replace(self._index_path)
            self._dirty = False
        except OSError as exc:
            log_buffer.log('Cache', f'Could not save the replacement ledger: {exc}')

    @staticmethod
    def store_key(db_path: Path) -> str:
        """Short stable key for one rbx-storage database."""
        return hashlib.md5(str(db_path).lower().encode('utf-8')).hexdigest()[:12]

    def _backup_path(self, store_key: str, entry_id: str) -> Path:
        return self._root / store_key / f'{entry_id}.bin'

    # -- queries ---------------------------------------------------------- #

    def is_empty(self) -> bool:
        return not any(self._records.values())

    def records(self, db_path: Path) -> dict[str, LedgerRecord]:
        """Return a copy of the records kept for one database."""
        return dict(self._records.get(self.store_key(db_path), {}))

    def record(self, db_path: Path, entry_id: str) -> LedgerRecord | None:
        """Return the record of one entry, if Fleasion wrote it."""
        return self._records.get(self.store_key(db_path), {}).get(entry_id)

    def has(self, db_path: Path, entry_id: str) -> bool:
        return self.record(db_path, entry_id) is not None

    def backup(self, db_path: Path, entry_id: str) -> bytes | None:
        """Return the original body saved for an entry, if there is one."""
        try:
            return self._backup_path(self.store_key(db_path), entry_id).read_bytes()
        except OSError:
            return None

    # -- updates ---------------------------------------------------------- #

    def note(self, db_path: Path, entry_id: str, rule: str, current: bytes, written: bytes) -> None:
        """Record that ``rule`` wrote ``written`` over an entry holding ``current``.

        The first body seen that is not one Fleasion wrote is kept as the
        original. For an entry Fleasion adds itself, or replaced before the ledger
        existed, ``current`` equals ``written`` and there is no original to save.
        """
        store_key = self.store_key(db_path)
        entries = self._records.setdefault(store_key, {})
        md5, size = fingerprint(written)
        rec = entries.get(entry_id)
        has_backup = rec.has_backup if rec is not None else False
        ours = rec is not None and fingerprint(current) == (rec.written_md5, rec.written_size)
        if not has_backup and current != written and not ours:
            path = self._backup_path(store_key, entry_id)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(current)
                has_backup = True
            except OSError as exc:
                log_buffer.log('Cache', f'Could not back up cache entry {entry_id}: {exc}')
        new = LedgerRecord(rule=rule, written_md5=md5, written_size=size, has_backup=has_backup)
        if rec != new:
            entries[entry_id] = new
            self._dirty = True

    def clear(self, db_path: Path) -> None:
        """Drop every record of one database, then the originals saved for it."""
        store_key = self.store_key(db_path)
        if self._records.pop(store_key, None) is not None:
            self._dirty = True
        # Saved first: if Fleasion is closed meanwhile, only unused files are left
        self.save()
        shutil.rmtree(self._root / store_key, ignore_errors=True)

    def forget(self, db_path: Path, entry_id: str) -> None:
        """Drop an entry's record and its saved original."""
        store_key = self.store_key(db_path)
        if self._records.get(store_key, {}).pop(entry_id, None) is not None:
            self._dirty = True
        try:
            self._backup_path(store_key, entry_id).unlink()
        except OSError:
            pass
