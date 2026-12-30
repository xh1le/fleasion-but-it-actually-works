"""Background service that keeps cache replacements applied while Roblox runs.

Editing ``rbx-storage`` once is not enough: Roblox re-downloads assets across
sessions (and on cache clears) and overwrites the edited entries with the
originals again. This service re-applies the replacements whenever the cache
changes, so a swapped asset stays swapped.

Re-applying is naturally idempotent and self-healing: :meth:`CacheApplier.apply`
locates an entry by the *original* asset's fingerprint, so an entry that already
holds the replacement is simply not matched again, while an entry Roblox has
restored to the original is matched and re-swapped.

Stopping the service puts Roblox's own assets back: with Fleasion closed nothing
maintains the replacements, and they would show up in every game.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from ..utils import log_buffer
from ..utils.studio_cache import separate_studio_cache
from .cache_applier import ApplyReport, CacheApplier
from .studio_guard import paused_for_studio

# How often a running pass checks whether the rules changed under it
_RULE_CHECK_SECONDS = 0.5
# Tries to undo everything on closing, as Roblox can hold the cache for a moment
_UNDO_TRIES = 4
_UNDO_RETRY_SECONDS = 0.5


class CacheReplacementService:
    """Apply replacements once, then re-apply when the cache changes.

    The service owns a worker thread. :meth:`start` applies immediately and then
    watches the cache file(s); :meth:`stop` undoes them and ends the thread. ``on_report`` is an
    optional callback invoked (on the worker thread) after each apply pass with
    the :class:`ApplyReport`.
    """

    def __init__(
        self,
        config_manager,
        cookie_provider=None,
        *,
        poll_interval: float = 3.0,
        min_pass_gap: float = 15.0,
        on_report=None,
    ):
        self._config_manager = config_manager
        self._cookie_provider = cookie_provider
        self._poll_interval = max(1.0, float(poll_interval))
        # Roblox writes the cache continuously while a game runs; space passes
        # out so the re-apply never competes with the game for disk and CPU.
        self._min_pass_gap = max(0.0, float(min_pass_gap))
        self._on_report = on_report
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._last_report: ApplyReport | None = None
        self._last_pass_at = 0.0
        # Rules the current pass is applying, and when they were last compared
        self._pass_rules: int | None = None
        self._rules_checked_at = 0.0
        self._outdated = False

    # -- lifecycle -------------------------------------------------------- #

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        with self._lock:
            if self.running:
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run, name='FleasionCacheApply', daemon=True
            )
            self._thread.start()
            log_buffer.log('Cache', 'Cache-replacement service started')

    def stop(self, *, timeout: float = 30.0) -> None:
        """Clear the replacements and end the worker thread."""
        with self._lock:
            thread = self._thread
            if thread is None:
                return
            self._stop.set()
            self._wake.set()
        thread.join(timeout=timeout)
        if thread.is_alive():
            log_buffer.log('Cache', 'Cache-replacement service is still finishing')
            return
        with self._lock:
            self._thread = None
        log_buffer.log('Cache', 'Cache-replacement service stopped')

    def apply_now(self) -> None:
        """Nudge the worker to run an apply pass immediately."""
        self._wake.set()

    @property
    def last_report(self) -> ApplyReport | None:
        return self._last_report

    # -- worker ----------------------------------------------------------- #

    def _signatures(self) -> dict[str, tuple[float, int]]:
        sig: dict[str, tuple[float, int]] = {}
        for path in CacheApplier.storage_targets():
            try:
                stat = Path(path).stat()
                sig[str(path)] = (stat.st_mtime, stat.st_size)
            except OSError:
                continue
        return sig

    def _rules_signature(self) -> int | None:
        """Fingerprint the enabled replacement rules, to notice toggles and edits."""
        try:
            replacements, removals, cdn, local = self._config_manager.get_all_replacements()
            get_volumes = getattr(self._config_manager, 'get_replacement_volumes', None)
            volumes = get_volumes() if callable(get_volumes) else {}
        except Exception:
            return None
        return hash((
            bool(getattr(self._config_manager, 'proxy_features_enabled', True)),
            getattr(self._config_manager, 'custom_sky', ''),
            bool(getattr(self._config_manager, 'custom_sky_in_games', False)),
            repr(getattr(self._config_manager, 'arms', None)),
            paused_for_studio(self._config_manager),
            tuple(sorted(volumes.items())),
            tuple(sorted(map(repr, replacements.items()))),
            tuple(sorted(map(repr, removals))),
            tuple(sorted(map(repr, cdn.items()))),
            tuple(sorted(map(repr, local.items()))),
        ))

    def _pass_outdated(self) -> bool:
        """True when a running pass should end: Fleasion is closing or a rule changed."""
        if self._outdated or self._stop.is_set():
            return True
        now = time.monotonic()
        if now - self._rules_checked_at < _RULE_CHECK_SECONDS:
            return False
        self._rules_checked_at = now
        # Stays set until the next pass, so every loop of this one ends
        self._outdated = self._rules_signature() != self._pass_rules
        return self._outdated

    def _run(self) -> None:
        applier = CacheApplier(self._config_manager, self._cookie_provider)
        self._keep_applied(applier)
        for attempt in range(_UNDO_TRIES):
            if attempt:
                time.sleep(_UNDO_RETRY_SECONDS)
            try:
                if not applier.undo_all().restore_failed:
                    break
            except Exception as exc:
                log_buffer.log('Cache', f'Undoing replacements failed: {type(exc).__name__}: {exc}')

    def _keep_applied(self, applier: CacheApplier) -> None:
        last_sig: dict[str, tuple[float, int]] = {}
        self._separate_studio()
        last_rules = self._rules_signature()
        # Apply once at startup regardless of current cache state.
        retry = self._apply(applier, last_rules)
        last_sig = self._signatures()

        while not self._stop.is_set():
            self._wake.wait(timeout=self._poll_interval)
            if self._stop.is_set():
                break
            gap_elapsed = time.monotonic() - self._last_pass_at >= self._min_pass_gap
            forced = self._wake.is_set() or (retry and gap_elapsed)
            self._wake.clear()
            self._separate_studio()
            # A rule toggled or edited takes effect at once, even with Roblox closed
            rules = self._rules_signature()
            if rules != last_rules:
                last_rules = rules
                forced = True
            sig = self._signatures()
            if not forced and sig == last_sig:
                continue
            # A new cache is empty: fill it before the game starts loading
            forced = forced or not sig.keys() <= last_sig.keys()
            if not forced and not gap_elapsed:
                # Keep polling meanwhile, so a toggle never waits for the gap
                continue
            retry = self._apply(applier, rules)
            # Re-read signatures: our own writes changed the cache file, and
            # we must not treat that as Roblox's next change.
            last_sig = self._signatures()

    def _separate_studio(self) -> None:
        """Give Studio its own cache; repeated, since each Studio update is a new folder."""
        enabled = getattr(self._config_manager, 'keep_studio_unmodified', None)
        if enabled is None:
            return
        try:
            separate_studio_cache(bool(enabled))
        except Exception as exc:
            log_buffer.log('Studio', f'Separating the cache failed: {type(exc).__name__}: {exc}')

    def _apply(self, applier: CacheApplier, rules: int | None) -> bool:
        """Run one pass; return True when it has to be tried again."""
        self._last_pass_at = self._rules_checked_at = time.monotonic()
        self._pass_rules = rules
        self._outdated = False
        try:
            report = applier.apply(self._pass_outdated)
        except Exception as exc:
            log_buffer.log('Cache', f'Cache apply pass failed: {type(exc).__name__}: {exc}')
            return True
        if report.interrupted:
            # The next pass starts at once with the new rules
            self._wake.set()
        self._last_report = report
        if self._on_report is not None:
            try:
                self._on_report(report)
            except Exception:
                pass
        return report.restore_failed > 0
