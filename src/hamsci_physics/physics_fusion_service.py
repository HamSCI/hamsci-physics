#!/usr/bin/env python3
"""
Physics-Based Fusion Service
================================================================================
Stage 2 of the Science-First Architecture (v5.0.0).

This service consumes L2 HDF5 Timing Measurements from all available channels
(from Phase 2 Analytics) and performs physics-based fusion to derive:

1. Ionospheric Parameters (Primary Output):
   - Total Electron Content (TEC) via differential Time-of-Flight
   - Ionospheric Layer Height (Virtual Height) via triangulation

2. Validation Metrics (Secondary Output):
   - UTC Consistency: "Does the physics model explain the observations?"
   - Clock Error Bounds: Residuals after ionospheric correction

Architecture:
-------------
    L2 HDF5 (Stations) -> [PhysicsFusionService] -> L3 HDF5 (Physics)
          ^                       |
          |                       v
    (ToF, Doppler)           (TEC, Triangulation)

Key classes:
    - PhysicsFusionService: Main daemon
    - TECEstimator: Physics math (imported from hamsci_dsp.propagation.tec_estimator)
"""

import logging
import math
import os
import sqlite3
import time
import argparse
import signal
import threading
from pathlib import Path
from typing import Callable, Dict, List, Optional, Any, Set, Tuple
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import numpy as np

try:
    import tomllib
except ImportError:
    try:
        import tomli as tomllib  # Python < 3.11 fallback
    except ImportError:
        tomllib = None

from hamsci_dsp.geometry import great_circle_km, midpoint
try:
    from hamsci_dsp.ionosphere.gim import GimStore, GimValue
except ImportError:      # hamsci-dsp older than 0.21.0: no map anchor, no check
    GimStore = None      # type: ignore[assignment,misc]
    GimValue = None      # type: ignore[assignment,misc]
from hamsci_dsp.stations import BUILTIN_CATALOG as _CATALOG

from hamsci_dsp.propagation.tec_estimator import TECEstimator, TECResult
from hamsci_dsp.propagation.carrier_tec import CarrierTECEstimator
from hamsci_dsp.ionosphere.tomography import IonoTomography, RayPath
from hamsci_dsp.propagation.vtec import VTECMapper, IPPMeasurement
from hamsci_dsp.geometry import hop_geometry
from hamsci_dsp.io import (
    SqliteDataProductReader as DataProductReader,
    SqliteDataProductWriter as DataProductWriter,
    make_data_product_writer, make_data_product_reader,
)

# Systemd watchdog support
try:
    from systemd import daemon as systemd_daemon
    SYSTEMD_AVAILABLE = True
except ImportError:
    SYSTEMD_AVAILABLE = False

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Transmitter coordinates (lat, lon) from the one station catalogue.  The dTEC
# anchor reads the global map at each path's midpoint; the IPP code below keeps
# its own narrower set.  All catalogue stations, retired ones included: CHU
# ceased transmitting, but archived tick data still names it.
TRANSMITTER_COORDS: Dict[str, Tuple[float, float]] = {
    st.name: tuple(st.coordinates) for st in _CATALOG.stations
}

# The transmitters whose group-delay TEC feeds the IPP / VTEC mapping.
_IPP_TRANSMITTERS = ('WWV', 'WWVH', 'BPM')

# Climatological F2 reflection height (km) used only when the ionospheric
# model is unavailable (P-M22 fallback).
_F2_FALLBACK_HEIGHT_KM = 300.0


class PhysicsFusionService:
    """
    Physics-Based Fusion Service.
    Aggregates L2 data and computes L3 physics products.
    """
    
    def __init__(
        self,
        data_root: Path,
        output_dir: Path,
        poll_interval: float = 60.0,
        lookback_minutes: int = 5,
        receiver_lat: Optional[float] = None,
        receiver_lon: Optional[float] = None,
        gnss_vtec_dir: Optional[Path] = None,
        storage_config: Optional[Dict] = None,
        clock: Callable[[], float] = time.monotonic,
        gim_dir: Optional[Path] = Path("/var/lib/timestd/ionex"),
        receiver_id: Optional[str] = None,
    ):
        self.data_root = Path(data_root)
        # Monotonic clock for the rediscovery and starvation timers.  Tests
        # inject a fake one; minute targets still come from wall time.
        self._clock = clock
        self.output_dir = Path(output_dir)
        self.poll_interval = poll_interval
        self.lookback_minutes = lookback_minutes
        # [storage] config — drives HDF5 / SQLite / dual-write selection
        # in make_data_product_writer (HDF5→SQLite migration). None →
        # HDF5-only, preserving today's behaviour.
        self._storage_config = storage_config or {}

        # GNSS VTEC anchoring: path to HDF5 files written by live_vtec.py
        if gnss_vtec_dir is not None:
            self.gnss_vtec_dir = Path(gnss_vtec_dir)
        else:
            self.gnss_vtec_dir = self.data_root / 'data' / 'gnss_vtec'
        # Global ionosphere maps (IGS/CODE IONEX), the dTEC anchor between
        # calibrated GNSS and group delay.  None disables the map.
        # Older hamsci-dsp has no GimStore: run without the map and the check.
        self.gim_store = None
        if gim_dir:
            if GimStore is None:
                logger.warning("hamsci-dsp has no ionosphere.gim (need >=0.21.0); "
                               "running without the map anchor and timing check")
            else:
                self.gim_store = GimStore(Path(gim_dir))
        # _gnss_vtec_cache removed — _read_gnss_vtec() now does tail-reads
        # instead of caching the entire daily file in memory.

        # Receiver coordinates — used for IPP computation and elevation geometry.
        # Default to EM38ww (Columbia, MO) if not provided.
        # The IPP code keeps its old EM38ww default.  The map anchor and the
        # timing check never use it: without real coordinates they stay off.
        coords_known = receiver_lat is not None and receiver_lon is not None
        self.receiver_lat = receiver_lat if receiver_lat is not None else 38.92
        self.receiver_lon = receiver_lon if receiver_lon is not None else -92.13
        if not coords_known:
            if self.gim_store is not None:
                logger.warning("No receiver coordinates ([station] latitude/"
                               "longitude or grid_square); map anchor and timing "
                               "check disabled")
            self.gim_store = None
        logger.info(
            f"Receiver location: {self.receiver_lat:.4f}°N {self.receiver_lon:.4f}°E"
        )

        # Initialize TEC Estimator
        self.tec_estimator = TECEstimator()
        
        # Initialize carrier-phase dTEC estimator
        self.carrier_tec = CarrierTECEstimator(data_root=self.data_root)
        
        # Initialize E/F layer tomography
        self.tomography = IonoTomography()
        
        # Initialize VTEC mapper with actual receiver coordinates (P1-C fix)
        self.vtec_mapper = VTECMapper(
            receiver_lat=self.receiver_lat,
            receiver_lon=self.receiver_lon,
        )
        self.ionex_dir = self.data_root / 'phase2' / 'ionex'
        self.ionex_dir.mkdir(parents=True, exist_ok=True)
        
        # Initialize L3 Writers
        self.l3_writer = make_data_product_writer(
            output_dir=self.output_dir,
            product_level='L3',
            product_name='physics',
            channel='global', # Global aggregate
            processing_version='5.0.0',
            station_metadata={'description': 'Physics-Based Fusion Service v5.0'},
            storage_config=self._storage_config,
        )
        
        # Second writer for individual station TEC records (consumed by Web API)
        # PropagationService looks in phase2/science/tec/AGGREGATED_tec_*.h5
        self.tec_dir = self.data_root / 'phase2' / 'science' / 'tec'
        self.tec_writer = make_data_product_writer(
            output_dir=self.tec_dir,
            product_level='L3', # Schema says L3A but product_level is used for schema lookup L3
            product_name='tec',
            channel='AGGREGATED',
            processing_version='5.0.0',
            station_metadata={'description': 'Physics-Based Fusion TEC Output'},
            storage_config=self._storage_config,
        )
        
        # Third writer for carrier-phase dTEC per-minute summary records
        self.dtec_dir = self.data_root / 'phase2' / 'science' / 'dtec'
        self.dtec_dir.mkdir(parents=True, exist_ok=True)
        self.dtec_writer = make_data_product_writer(
            output_dir=self.dtec_dir,
            product_level='L3',
            product_name='dtec',
            channel='AGGREGATED',
            processing_version='5.0.0',
            station_metadata={'description': 'Carrier-Phase dTEC Output'},
            storage_config=self._storage_config,
        )

        # Fourth writer for full per-tick dTEC time series (P3-B fix)
        # Preserves the ~1-second resolution carrier-phase data that the
        # per-minute summary discards.  Stored separately to avoid bloating
        # the summary HDF5 files.
        self.dtec_ts_dir = self.data_root / 'phase2' / 'science' / 'dtec_timeseries'
        self.dtec_ts_dir.mkdir(parents=True, exist_ok=True)
        self.dtec_ts_writer = make_data_product_writer(
            output_dir=self.dtec_ts_dir,
            product_level='L3',
            product_name='dtec_timeseries',
            channel='AGGREGATED',
            processing_version='5.0.0',
            station_metadata={'description': 'Carrier-Phase dTEC Full Time Series (~1s resolution)'},
            storage_config=self._storage_config,
        )

        # Fifth writer for per-minute differential dTEC frequency-pair records.
        # Each row is one (station, freq1, freq2, minute) tuple with RMS of
        # dTEC_f1 - dTEC_f2.  Near-zero RMS confirms ionospheric consistency
        # across frequencies; elevated RMS flags scintillation or mode changes.
        self.dtec_diff_dir = self.data_root / 'phase2' / 'science' / 'dtec_diff'
        self.dtec_diff_dir.mkdir(parents=True, exist_ok=True)
        self.dtec_diff_writer = make_data_product_writer(
            output_dir=self.dtec_diff_dir,
            product_level='L3',
            product_name='dtec_diff',
            channel='AGGREGATED',
            processing_version='5.0.0',
            station_metadata={'description': 'Differential dTEC frequency-pair RMS'},
            storage_config=self._storage_config,
        )

        # =================================================================
        # L3 TID (Traveling Ionospheric Disturbance) events  (P-H29)
        # =================================================================
        # The TIDDetector statistical engine (P-H30..P-H33 + P-M26)
        # finally has a backing data product.  Each fusion cycle the
        # detector consumes the L2 timing residuals it sees, runs
        # `detect_tid()`, and -- when a Bonferroni-significant
        # cross-path correlation appears -- writes one row here.
        # Path resolved via DataProductRegistry (`fusion:tid` →
        # `phase2/fusion/tid/`) so the web-api reader hits the
        # same location.
        from .tid_detector import TIDDetector
        from hamsci_dsp.data_product_registry import DataProductRegistry
        self.tid_dir = DataProductRegistry.get_fusion_data_dir(
            self.data_root / 'phase2',
            product_level='L3',
            product_name='tid',
            create=True,
        )
        self.tid_writer = make_data_product_writer(
            output_dir=self.tid_dir,
            product_level='L3',
            product_name='tid',
            channel='AGGREGATED',
            processing_version='1.0.0',
            station_metadata={'description': 'Cross-path TID detections'},
            storage_config=self._storage_config,
        )
        # One detector instance per service; rolling per-path residual
        # buffers live on it.  Fed from `_read_l2_slice`'s output each
        # cycle (see `_run_tid_detection_cycle`).
        self.tid_detector = TIDDetector(
            receiver_lat=self.receiver_lat,
            receiver_lon=self.receiver_lon,
            buffer_minutes=120,
            sample_interval_seconds=60.0,
        )

        # Tick-phase reader cache (separate from clock_offset readers)
        self._tick_phase_reader_cache: Dict[str, DataProductReader] = {}
        
        # State tracking
        self.running = False
        self.last_processed_minute = 0
        self.channels = self._discover_channels()
        # Channel discovery repeats while the service runs (row 15, v3.73).
        # A service that starts before hf-timestd writes its first L2 row
        # discovers nothing; on B4 after the 10-15 reflash it then read zero
        # channels for four days and wrote no L3 rows.  An empty list retries
        # every 30 s; a populated one refreshes every 10 min to pick up a
        # channel added later.  See _query_channels for the query's cost.
        self._channel_discovery_empty_s = 30.0
        self._channel_discovery_full_s = 600.0
        self._channel_discovery_failing = False
        self._next_channel_discovery = self._clock() + (
            self._channel_discovery_full_s if self.channels
            else self._channel_discovery_empty_s)
        if not self.channels:
            logger.warning(
                f"No L2 channels in the store yet ({self._store_path()}); "
                f"rediscovering every {self._channel_discovery_empty_s:.0f} s")
        self._reader_cache: Dict[str, DataProductReader] = {}

        # L2 starvation watch (row 15, v3.73).  The loop pets the watchdog
        # whether or not it reads anything, so a starved loop looks healthy
        # to systemd.  Warn when no L2 slice has held data for
        # _l2_starved_after_s (this also covers a service that starts
        # starved), repeat the count every _l2_starved_repeat_s, and log one
        # INFO line when data returns.  New minutes come due every 60 s and
        # the loop reads them 2+ min late, so 180 s rules out normal lag.
        self._l2_starved_after_s = 180.0
        self._l2_starved_repeat_s = 600.0
        self._last_l2_data_at = self._clock()
        self._l2_starved_since: Optional[float] = None
        self._l2_starved_logged_at = 0.0
        # Minutes back the loop scans; run() widens it after a restart gap.
        self._max_lookback = 5
        self._minute_first_attempt: Dict[int, float] = {}  # minute_ts → first attempt epoch
        self._minute_last_attempt: Dict[int, float] = {}  # minute_ts → last attempt epoch
        self._processed_minutes: set = set()  # Minutes successfully processed — never re-process
        self._max_retry_history = 720  # Keep at most 12h of minute retry state
        self._retry_abandon_seconds = 300  # Abandon a minute after 5 min of failed attempts
        self._retry_cooldown_seconds = 10  # Wait 10s between retries for the same minute
        
        # Data freshness tracking for upstream starvation detection
        self.upstream_stale_warning_issued = False
        self.max_upstream_age_seconds = 300.0  # 5 minutes - warn if L2 data older than this

        # HDF5 write timeout (seconds).  If a write_measurement() call blocks
        # longer than this (typically due to file lock contention with
        # concurrent readers), we abandon that write rather than letting the
        # service hang until the systemd watchdog kills it.
        self._write_timeout_seconds = 30
        self._write_timeout_count = 0
        # Per-writer locks (P-M20): keyed by id(writer). A write thread that
        # timed out keeps holding its writer's lock until it finally returns,
        # so the next write to that writer skips instead of racing the same
        # HDF5 handle — bounding orphan write threads to one per writer.
        self._writer_locks: Dict[int, 'threading.Lock'] = {}

        # Ionospheric model for F2 reflection heights (P-M22), lazily built.
        self._iono_model = None

        # The 10-minute timing check (profile VTEC beside the global map).
        # Built on first use; it reads the (station, MHz) pairs that
        # _read_l2_slice last saw, so it adds no second discovery path.
        self.receiver_id = receiver_id or 'unknown'
        self._heard_channels: List[Tuple[str, float]] = []
        self._tec_check = None
        # Disabled for good: no coordinates, or no map module.  A failed
        # build is not permanent; see _tec_check_retry_at.
        self._tec_check_unavailable = not coords_known or GimStore is None
        self._tec_check_retry_at = 0.0

        logger.info(f"PhysicsFusionService initialized with {len(self.channels)} channels")

    def _get_reader(self, channel: str) -> DataProductReader:
        """Get (or create) a cached reader for a channel."""
        reader = self._reader_cache.get(channel)
        if reader is not None:
            return reader

        channel_dir = self.data_root / 'phase2' / channel

        # Check for clock_offset subdir (where L2 timing measurements live)
        if (channel_dir / 'clock_offset').exists():
            reader_dir = channel_dir / 'clock_offset'
        else:
            reader_dir = channel_dir

        reader = make_data_product_reader(
            data_dir=reader_dir,
            product_level='L2',
            product_name='timing_measurements',
            channel=channel,
            use_registry=False,
            storage_config=self._storage_config,
        )
        self._reader_cache[channel] = reader
        return reader

    def _prune_retry_counters(self, now_epoch: float) -> None:
        """Keep retry tracking bounded to avoid unbounded state growth."""
        cutoff = int(now_epoch) - (12 * 3600)
        stale_minutes = [m for m in self._minute_first_attempt if m < cutoff]
        for minute in stale_minutes:
            self._minute_first_attempt.pop(minute, None)
            self._minute_last_attempt.pop(minute, None)

        if len(self._minute_first_attempt) > self._max_retry_history:
            for minute in sorted(self._minute_first_attempt)[:-self._max_retry_history]:
                self._minute_first_attempt.pop(minute, None)
                self._minute_last_attempt.pop(minute, None)

        # Prune _processed_minutes to the same 12h window
        self._processed_minutes = {m for m in self._processed_minutes if m >= cutoff}

    def _pet_watchdog(self):
        """Notify systemd watchdog.  Call this frequently during long processing."""
        if SYSTEMD_AVAILABLE:
            systemd_daemon.notify('WATCHDOG=1')

    def _writer_lock(self, writer: 'DataProductWriter') -> threading.Lock:
        """Return the lock guarding a single writer (P-M20).

        Writers are created once and held for the service lifetime, so
        ``id(writer)`` is a stable key. The lock serialises every write to
        that writer — including across ``_timed_write`` and
        ``_timed_write_batch`` — so a write thread that timed out (and is
        still holding the HDF5 handle) is never raced by the next write.
        """
        key = id(writer)
        lock = self._writer_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            self._writer_locks[key] = lock
        return lock

    def _run_timed_write(self, writer: 'DataProductWriter',
                         write_fn, label: str) -> bool:
        """Run ``write_fn()`` in a daemon thread under a per-writer lock
        with a timeout. Shared by _timed_write and _timed_write_batch.

        Returns True on success, False on timeout or failure — never
        raises, so the caller can move on to the next record.

        P-M20: the previous implementation spawned a fresh write thread
        on every call. When a write timed out, that thread was abandoned
        while still inside ``write_measurement`` holding the HDF5 handle,
        and the next call started *another* thread racing the same handle
        — corrupting the file and leaking a daemon thread per timeout.
        Now a per-writer lock is taken before the thread starts: if a
        prior write to this writer is still in flight the call skips
        outright, so at most one write thread per writer ever exists and
        the abandoned one finishes (or hangs) alone.
        """
        lock = self._writer_lock(writer)
        if not lock.acquire(blocking=False):
            self._write_timeout_count += 1
            logger.warning(
                f"HDF5 write skipped ({label or 'unknown'}) — a previous "
                f"write to this product is still in flight; total "
                f"timeouts/skips: {self._write_timeout_count}"
            )
            return False

        result = [None]  # [exception_or_None]

        def _do_write():
            try:
                write_fn()
            except Exception as e:
                result[0] = e
            finally:
                lock.release()

        t = threading.Thread(target=_do_write, daemon=True)
        t.start()
        t.join(timeout=self._write_timeout_seconds)

        if t.is_alive():
            # Orphaned: the thread still holds `lock` and the HDF5 handle.
            # It releases the lock when the write finally returns; until
            # then the next write to this writer skips (see above), so the
            # orphan runs alone — no race, no unbounded thread growth.
            self._write_timeout_count += 1
            logger.warning(
                f"HDF5 write timed out after {self._write_timeout_seconds}s "
                f"({label or 'unknown'}), total timeouts: {self._write_timeout_count}"
            )
            return False

        if result[0] is not None:
            logger.error(f"HDF5 write failed ({label}): {result[0]}")
            return False

        return True

    def _timed_write(self, writer: 'DataProductWriter', record: dict, label: str = '') -> bool:
        """Write one measurement under a timeout and a per-writer lock."""
        return self._run_timed_write(
            writer, lambda: writer.write_measurement(record), label
        )

    def _timed_write_batch(self, writer: 'DataProductWriter', records: list, label: str = '') -> bool:
        """Write a batch of measurements in a single HDF5 open/close cycle.

        Same timeout / per-writer-lock semantics as _timed_write but uses
        write_measurements_batch() — one open/append-N/close instead of N
        open/append-1/close cycles.  Critical for high-frequency products
        like dTEC timeseries (~55 rows/station/min × 9 channels).
        """
        if not records:
            return True
        n = len(records)
        batch_label = f'{label}, {n} records' if label else f'{n} records'
        return self._run_timed_write(
            writer, lambda: writer.write_measurements_batch(records), batch_label
        )

    # ── Upstream introspection: the SQLite data-product store ────────────
    #
    # Both of these read L2_timing_measurements directly rather than through
    # make_data_product_reader, which is per-channel by construction and so
    # cannot answer "which channels exist?" or "how fresh is anything?".
    # They used to walk phase2/<channel>/clock_offset/: discovery keyed on
    # the *directory* existing (which outlived the HDF5 files inside it, so
    # it worked by accident), and freshness scanned for *.h5 (which stopped
    # existing at the migration, so it reported stale forever).

    L2_TABLE = 'L2_timing_measurements'

    def _store_path(self) -> Path:
        """The SQLite data-product store this service reads."""
        configured = (self._storage_config or {}).get('sqlite_path')
        if configured:
            return Path(configured)
        from hamsci_dsp.io.sqlite_writer import DEFAULT_DB_PATH
        return Path(DEFAULT_DB_PATH)

    def _store_query(self, sql: str, params: tuple = ()):
        """Run one read-only query.  Returns [] if the store is unusable.

        A missing store, a missing table or a locked DB must degrade to
        "nothing known" — this is health introspection, and it may never be
        the reason the service stops producing science.
        """
        db = self._store_path()
        if not db.exists():
            return []
        try:
            con = sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=5.0)
            try:
                return con.execute(sql, params).fetchall()
            finally:
                con.close()
        except sqlite3.Error as exc:
            logger.debug(f"upstream store query failed ({db}): {exc}")
            return []

    def _query_channels(self) -> Optional[List[str]]:
        """Available L2 channels, sorted; None when the query FAILED.

        A missing store or a missing table means "no channels yet" and
        returns [].  Any other sqlite3 error (locked, corrupt) returns None,
        so the caller can keep the set it already has.

        The query walks the (channel, timestamp_utc) index as a loose index
        scan: one index probe per distinct channel.  SELECT DISTINCT channel
        would read every index entry; on AC0G-ND (10-19) that meant a
        covering-index scan of 59k rows, and the cost grows with retention.
        """
        db = self._store_path()
        if not db.exists():
            return []
        t = self.L2_TABLE
        sql = (
            f"WITH RECURSIVE ch(c) AS ("
            f" SELECT MIN(channel) FROM {t}"
            f" UNION ALL"
            f" SELECT (SELECT MIN(channel) FROM {t} WHERE channel > ch.c)"
            f" FROM ch WHERE ch.c IS NOT NULL)"
            f" SELECT c FROM ch WHERE c IS NOT NULL"
        )
        try:
            con = sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=5.0)
            try:
                rows = con.execute(sql).fetchall()
            finally:
                con.close()
        except sqlite3.OperationalError as exc:
            if 'no such table' in str(exc):
                return []
            self._last_discovery_error = f"{db}: {exc}"
            return None
        except sqlite3.Error as exc:
            self._last_discovery_error = f"{db}: {exc}"
            return None
        return [r[0] for r in rows if r[0]]

    def _discover_channels(self) -> List[str]:
        """Available L2 broadcast channels, from the data-product store."""
        return self._query_channels() or []

    def _refresh_channels(self) -> None:
        """Re-run channel discovery once its interval has lapsed.

        Logs only when the channel set changes, so a store that stays empty
        produces one warning (at startup), not one a minute.
        """
        now = self._clock()
        if now < self._next_channel_discovery:
            return
        found = self._query_channels()
        if found is None:
            # The query failed.  Keep the set we have: an error must never
            # read as "every channel vanished".
            if not self._channel_discovery_failing:
                logger.warning(
                    f"L2 channel discovery failed, keeping "
                    f"{len(self.channels)} known channel(s): "
                    f"{getattr(self, '_last_discovery_error', '?')}")
                self._channel_discovery_failing = True
            found = self.channels
        elif self._channel_discovery_failing:
            logger.info("L2 channel discovery works again")
            self._channel_discovery_failing = False
        if found != self.channels:
            logger.info(
                f"L2 channels changed: {len(self.channels)} -> {len(found)} "
                f"({', '.join(found) or 'none'})")
            self.channels = found
        self._next_channel_discovery = now + (
            self._channel_discovery_full_s if self.channels
            else self._channel_discovery_empty_s)

    def _note_l2_read(self, now: float, got_data: bool) -> None:
        """Record one L2 slice read; log recovery if the loop was starved."""
        if not got_data:
            return
        if self._l2_starved_since is not None:
            gap_min = (now - self._last_l2_data_at) / 60.0
            logger.info(f"L2 data returned after {gap_min:.0f} min without any")
            self._l2_starved_since = None
        self._last_l2_data_at = now

    def _check_l2_starvation(self, now: float) -> None:
        """Warn once on going starved, then every _l2_starved_repeat_s."""
        idle = now - self._last_l2_data_at
        if idle < self._l2_starved_after_s:
            return
        if (self._l2_starved_since is not None
                and now - self._l2_starved_logged_at < self._l2_starved_repeat_s):
            return
        if self._l2_starved_since is None:
            self._l2_starved_since = now
        self._l2_starved_logged_at = now
        logger.warning(
            f"No L2 data for {idle / 60.0:.0f} min: writing no L3 physics, "
            f"TEC or dTEC.  Channels: {', '.join(self.channels) or 'none'}; "
            f"store {self._store_path()}")

    def _check_upstream_freshness(self) -> Tuple[bool, float]:
        """
        Check if upstream L2 data is fresh enough.

        Returns:
            Tuple of (is_fresh, newest_age_seconds)
        """
        rows = self._store_query(
            f"SELECT MAX(timestamp_utc) FROM {self.L2_TABLE}")
        newest = rows[0][0] if rows and rows[0] else None
        if not newest:
            return False, float('inf')

        try:
            ts = datetime.fromisoformat(newest)
        except ValueError:
            logger.debug(f"unparseable upstream timestamp: {newest!r}")
            return False, float('inf')
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)

        age_seconds = (datetime.now(timezone.utc) - ts).total_seconds()
        return age_seconds < self.max_upstream_age_seconds, age_seconds

    def _read_l2_slice(self, minute_timestamp: int) -> Dict[str, List[Dict]]:
        """
        Read L2 measurements for a specific minute across all channels.
        
        Returns:
            Dict mapping station -> List of measurements (all modes combined).
            Each measurement has frequency_hz, toa_ms, uncertainty_ms, snr_db, mode.
            Multiple same-frequency measurements are median-aggregated.
        """
        start_iso = datetime.fromtimestamp(minute_timestamp, tz=timezone.utc).isoformat().replace('+00:00', 'Z')
        end_iso = datetime.fromtimestamp(minute_timestamp + 59.999, tz=timezone.utc).isoformat().replace('+00:00', 'Z')
        
        self._refresh_channels()

        # Collect raw measurements grouped by (station, frequency_mhz)
        raw_by_station_freq: Dict[Tuple[str, float, str], List[Dict]] = defaultdict(list)
        
        for channel in self.channels:
            try:
                reader = self._get_reader(channel)

                items = reader.read_time_range(
                    start=start_iso, 
                    end=end_iso
                )
                
                for item in items:
                    station = item.get('station')
                    if not station:
                        continue
                        
                    if 'frequency_mhz' not in item:
                        continue

                    # Resolve D_clock residual: prefer Kalman if available,
                    # fallback to clock_offset_ms (= D_clock, the timing residual
                    # after subtracting the propagation model delay).  Do NOT use
                    # raw_arrival_time_ms here — that is an absolute ToA and its
                    # intercept is dominated by the geometric delay, not TEC.
                    toa = item.get('tof_kalman_ms')
                    if toa is None or np.isnan(toa):
                        toa = item.get('clock_offset_ms')
                        
                    uncertainty = item.get('tof_uncertainty_ms')
                    if uncertainty is None or np.isnan(uncertainty):
                        uncertainty = item.get('uncertainty_ms', 10.0)

                    if toa is None or np.isnan(toa):
                        continue

                    mode = item.get('propagation_mode', 'UNKNOWN')
                    snr = item.get('snr_db', 0.0)

                    freq_mhz = float(item['frequency_mhz'])
                    # Key the aggregation by mode as well as (station,
                    # frequency): a mid-minute mode hop otherwise lets the
                    # median collapse two different geometric regimes into
                    # one toa, injecting a multi-ms step into the 1/f^2
                    # TEC fit (P-H26).
                    raw_by_station_freq[(station, freq_mhz, mode)].append({
                        'toa_ms': toa,
                        'uncertainty_ms': uncertainty,
                        'mode': mode,
                        'snr_db': snr,
                    })
                             
            except Exception as e:
                logger.warning(f"Failed to read channel {channel}: {e}")
                continue
        
        # Median-aggregate per (station, frequency, mode) — one measurement
        # per distinct frequency *and mode* per station, so the median is
        # never taken across a mode transition (P-H26).  ``mode`` is the
        # group key, so there is no separate (and previously disagreeing)
        # dominant-mode computation here.
        measurements_by_station: Dict[str, List[Dict]] = defaultdict(list)

        for (station, freq_mhz, mode), obs_list in raw_by_station_freq.items():
            toas = np.array([o['toa_ms'] for o in obs_list])
            median_toa = float(np.median(toas))
            # Use minimum uncertainty (best measurement)
            min_unc = min(o['uncertainty_ms'] for o in obs_list)
            # Best SNR
            best_snr = max(o.get('snr_db', 0.0) for o in obs_list)

            measurements_by_station[station].append({
                'frequency_hz': freq_mhz * 1e6,
                'toa_ms': median_toa,
                'uncertainty_ms': min_unc,
                'snr_db': best_snr,
                'mode': mode,
                'n_raw': len(obs_list),
            })

        if measurements_by_station:
            self._heard_channels = sorted({
                (st.split('_')[0], round(m['frequency_hz'] / 1e6, 6))
                for st, ms in measurements_by_station.items() for m in ms})

        return measurements_by_station

    def process_minute(self, minute_timestamp: int, station_data: Optional[Dict[Tuple[str, float, str], List[Dict]]] = None) -> bool:
        """Process a single minute of data.  Returns True if the L3 summary was written."""
        logger.info(f"Processing minute {minute_timestamp} ({datetime.fromtimestamp(minute_timestamp, tz=timezone.utc)})")
        
        # 0. Check upstream data freshness
        is_fresh, age_seconds = self._check_upstream_freshness()
        if not is_fresh:
            if not self.upstream_stale_warning_issued:
                logger.warning(
                    f"Upstream L2 data is stale ({age_seconds:.0f}s old, "
                    f"threshold={self.max_upstream_age_seconds:.0f}s). "
                    "L2 calibration service may have stopped."
                )
                self.upstream_stale_warning_issued = True
            # Continue processing - use whatever data is available
        else:
            if self.upstream_stale_warning_issued:
                logger.info(f"Upstream L2 data is fresh again ({age_seconds:.0f}s old)")
                self.upstream_stale_warning_issued = False
        
        # 1. Read Data (allow pre-fetched station_data from run loop)
        if station_data is None:
            station_data = self._read_l2_slice(minute_timestamp)
        
        if not station_data:
            logger.warning(f"No valid L2 data found for minute {minute_timestamp}")
            return False

        self._pet_watchdog()

        # 2. Physics Estimation (TEC)
        # station_data is now Dict[station, List[measurements]] with one entry per distinct frequency
        tec_estimates = {}
        
        for station, observations in station_data.items():
            # Need at least 2 distinct frequencies for TEC
            distinct_freqs = set(o['frequency_hz'] for o in observations)
            if len(distinct_freqs) < 2:
                logger.debug(f"Station {station}: insufficient distinct frequencies ({len(distinct_freqs)}: {[f/1e6 for f in sorted(distinct_freqs)]})")
                continue
            
            # Determine dominant mode for metadata
            mode_counts: Dict[str, int] = defaultdict(int)
            for o in observations:
                mode_counts[o.get('mode', 'UNKNOWN')] += 1
            dominant_mode = max(mode_counts, key=mode_counts.get)
                
            result = self.tec_estimator.estimate_tec(observations, station, minute_timestamp)
            
            if result:
                # CR-2 (settled 2026-05-17, DATA_CONTRACT.md): a negative or
                # out-of-range tec_u is RETAINED, not discarded. Group-delay
                # TEC is below the noise floor, so a negative estimate is a
                # normal noisy realisation; discarding on value censors the
                # estimator and biases aggregates high. Flag it, keep it.
                if not (0.0 < result.tec_u <= 200.0):
                    logger.warning(
                        f"TEC out of nominal range for {station}: "
                        f"{result.tec_u:.2f} TECU — retained, flagged MARGINAL"
                    )

                result.propagation_mode = dominant_mode
                tec_estimates[(station, dominant_mode)] = result
                freq_list = ", ".join([f"{f/1e6:.1f}" for f in sorted(distinct_freqs)])
                logger.info(f"TEC {station}: {result.tec_u:.2f} TECU (Conf: {result.confidence:.2f}, N_freq={len(distinct_freqs)}, freqs=[{freq_list}] MHz)")
            else:
                 logger.debug(f"TEC estimation failed for {station}")

        self._pet_watchdog()

        # 3. E/F Layer Tomography
        tomo_result = None
        # Tomography is a bounded inverse problem; feed it only physically
        # plausible slant TEC. Negative / out-of-range values (retained in
        # tec_estimates per CR-2, DATA_CONTRACT.md) are excluded here — a
        # consumption-time guard, not a record-level rejection.
        physical_tec = {
            k: v for k, v in tec_estimates.items() if 0.0 < v.tec_u <= 200.0
        }
        if len(physical_tec) >= 2:
            try:
                paths = self.tomography.build_paths_from_tec_results(physical_tec)
                if len(paths) >= 2:
                    tomo_result = self.tomography.solve(paths)
                    if tomo_result:
                        tomo_result.timestamp = float(minute_timestamp)
                        logger.info(
                            f"Tomography: E={tomo_result.tec_e_tecu:.1f} F={tomo_result.tec_f_tecu:.1f} TECU "
                            f"(ratio={tomo_result.e_f_ratio:.2f}, conf={tomo_result.confidence:.2f})"
                        )
            except Exception as e:
                logger.warning(f"Tomography failed: {e}")

        self._pet_watchdog()

        # 4. VTEC Map Generation
        # VTEC requires credible group-delay TEC estimates (confidence >= 0.3).
        # In production the group-delay TEC is below the noise floor (F1 in
        # CRITIC_CONTEXT), so ipp_measurements is always empty and vtec_tecu is
        # always NaN.  Log this explicitly rather than silently writing NaN.
        vtec_result = None
        ipp_measurements = self._build_ipp_measurements(
            minute_timestamp, tec_estimates)
        vtec_by_station: Dict[str, float] = {}

        if not ipp_measurements:
            n_low_conf = sum(
                1 for r in tec_estimates.values() if r.confidence < 0.3
            )
            if n_low_conf > 0:
                logger.debug(
                    f"VTEC unavailable: {n_low_conf} station(s) have group-delay TEC "
                    f"confidence < 0.3 (propagation model noise floor). "
                    f"vtec_tecu will be NaN in TEC records. Fix: improve propagation model (P2-A)."
                )
        else:
            # Build per-station vtec lookup (median vtec across frequencies per station)
            for ipm in ipp_measurements:
                station_key = ipm.station
                if station_key not in vtec_by_station:
                    vtec_by_station[station_key] = []
                vtec_by_station[station_key].append(ipm.vtec_tecu)
            vtec_by_station = {k: float(np.median(v)) for k, v in vtec_by_station.items()}

            if len(ipp_measurements) >= 3:
                try:
                    vtec_result = self.vtec_mapper.generate_map(
                        ipp_measurements, timestamp=float(minute_timestamp)
                    )
                    if vtec_result:
                        logger.info(
                            f"VTEC map: {vtec_result.n_ipps} IPPs, "
                            f"RMS={vtec_result.rms_residual_tecu:.2f} TECU, "
                            f"conf={vtec_result.confidence:.2f}"
                        )
                        ts = datetime.fromtimestamp(minute_timestamp, tz=timezone.utc)
                        ionex_path = self.ionex_dir / f"hftd_{ts.strftime('%Y%m%d_%H%M')}.ionex"
                        self.vtec_mapper.write_ionex(vtec_result, ionex_path)
                except Exception as e:
                    logger.warning(f"VTEC map generation failed: {e}")

        self._pet_watchdog()

        # 5. UTC Consistency Check
        utc_consistent = len(tec_estimates) > 0
        
        # 6. Write L3
        l3_ok = self._write_physics_summary(
            minute_timestamp,
            tec_estimates,
            utc_consistent
        )
        
        self._pet_watchdog()

        # 7. Write per-station TEC records
        self._write_tec_records(
            minute_timestamp,
            tec_estimates,
            vtec_by_station
        )

        self._pet_watchdog()

        # 8. Carrier-phase dTEC estimation
        self._process_carrier_dtec(minute_timestamp, tec_estimates)

        self._pet_watchdog()

        # 9. TID (Traveling Ionospheric Disturbance) detection (P-H29)
        #    Feed this minute's per-path residuals into the rolling buffer,
        #    then ask the detector whether a Bonferroni-significant
        #    cross-path signature is present.
        self._run_tid_detection_cycle(minute_timestamp, station_data)

        return l3_ok

    def _run_tid_detection_cycle(
        self,
        minute_timestamp: int,
        station_data: Dict[str, List[Dict]],
    ) -> None:
        """Feed this minute's residuals to ``self.tid_detector`` and
        write any detected event to the L3 ``tid`` product (P-H29).

        ``station_data`` is the median-aggregated output of
        :py:meth:`_read_l2_slice`: ``{station: [{frequency_hz, toa_ms,
        uncertainty_ms, snr_db, mode, ...}, ...]}``.  ``toa_ms`` here is
        the model-corrected residual (``clock_offset_ms`` /
        ``tof_kalman_ms``), which IS the "observed - expected timing"
        signal the TIDDetector expects.

        Multiple modes for the same (station, frequency) collapse to
        one ``PathResidual`` by median so the detector's per-path
        buffer is single-valued at each timestamp -- matching the
        ``_align_residuals`` assumption.
        """
        from .tid_detector import PathResidual

        try:
            # One PathResidual per (station, frequency) this minute.
            by_path: Dict[Tuple[str, float], List[Dict]] = defaultdict(list)
            for station, observations in station_data.items():
                for obs in observations:
                    freq_hz = obs.get('frequency_hz')
                    if freq_hz is None or freq_hz <= 0:
                        continue
                    by_path[(station, freq_hz / 1e6)].append(obs)

            for (station, freq_mhz), obs_list in by_path.items():
                # Median across modes (typically just one mode per path).
                residual_ms = float(np.median([o['toa_ms'] for o in obs_list]))
                # Best-known uncertainty across the same set.
                u_ms = float(min(o['uncertainty_ms'] for o in obs_list))
                self.tid_detector.add_residual(PathResidual(
                    timestamp=float(minute_timestamp),
                    station=station,
                    frequency_mhz=freq_mhz,
                    residual_ms=residual_ms,
                    uncertainty_ms=u_ms,
                ))

            event = self.tid_detector.detect_tid()
            if event is None:
                return

            # Build the L3 record.  See `schemas/l3_tid_v1.json`.
            ts = event.start_time
            event_id = (
                f"{ts.strftime('%Y%m%d_%H%M%S')}_"
                f"{event.n_paths_correlated}"
            )
            record = {
                'timestamp_utc': ts.isoformat().replace('+00:00', 'Z'),
                'minute_boundary_utc': int(minute_timestamp),
                'event_id': event_id,
                'period_minutes': float(event.period_minutes),
                'amplitude_ms': float(event.amplitude_ms),
                'velocity_m_s': (
                    float(event.velocity_m_s)
                    if event.velocity_m_s is not None
                    and np.isfinite(event.velocity_m_s)
                    else float('nan')
                ),
                'direction_deg': (
                    float(event.direction_deg)
                    if event.direction_deg is not None
                    and np.isfinite(event.direction_deg)
                    else float('nan')
                ),
                'correlation_coefficient': float(event.correlation_coefficient),
                'significance_p': float(event.significance_p),
                'confidence': float(event.confidence),
                'n_paths_correlated': int(event.n_paths_correlated),
                'leading_path': str(event.leading_path),
                'lagging_path': str(event.lagging_path),
                'lag_minutes': float(event.lag_minutes),
                'processing_version': '1.0.0',
            }
            try:
                self.tid_writer.write_measurement(record)
                logger.info(
                    f"TID L3: wrote event {event_id} "
                    f"(p={event.significance_p:.2g}, "
                    f"period={event.period_minutes:.1f} min, "
                    f"vel={record['velocity_m_s']:.0f} m/s)"
                )
            except Exception as exc:
                logger.warning(f"Failed to write L3 TID event: {exc}")
        except Exception as exc:
            # The TID detector is best-effort science; never let it
            # crash the fusion cycle's timing-critical work.
            logger.warning(f"TID detection cycle failed: {exc}")

    def _build_tec_check(self):
        """Build the timing check: writer, model, and the iono data service."""
        from hamsci_dsp.propagation.model import HFPropagationModel
        from .iono_tec_check import IonoTecCheck

        # The SQLite writer keeps its rows in the shared db; output_dir only
        # needs to exist, so reuse the service's own directory.
        writer = make_data_product_writer(
            output_dir=self.output_dir,
            product_level='L2',
            product_name='iono_tec_check',
            channel='AGGREGATED',
            processing_version='1.0.0',
            station_metadata={'description': 'Profile TEC vs global map'},
            storage_config=self._storage_config,
        )
        service = self

        class _LockedBatchWriter:
            """Writes under the service's per-writer lock and timeout."""
            def write_measurements_batch(self, rows):
                if not service._timed_write_batch(writer, rows, 'iono_tec_check'):
                    raise RuntimeError('iono_tec_check write failed')

        # Do NOT start IonoDataService here.  hf-timestd's timing processes
        # never start the library singleton (they start their own shim), so
        # the singleton HFPropagationModel consults there stays unstarted and
        # the delay uses the IRI/climatology Chapman profile.  The check must
        # log the profile the delay used; starting the singleton here (GIRO
        # on) would make the check's profiles differ from the delay's.
        model = HFPropagationModel(self.receiver_lat, self.receiver_lon,
                                   enable_realtime=True)
        return IonoTecCheck(
            self.receiver_id, self.receiver_lat, self.receiver_lon,
            lambda: list(self._heard_channels), model, self.gim_store,
            _LockedBatchWriter())

    def _run_tec_check(self, now: Optional[datetime] = None) -> int:
        """Run the 10-minute timing check when due.  Never raises."""
        try:
            if self._tec_check_unavailable:
                return 0
            now = now or datetime.now(timezone.utc)
            if self._tec_check is None:
                if not self._heard_channels:
                    return 0          # nothing heard yet; build when there is
                if self._clock() < self._tec_check_retry_at:
                    return 0          # a build failed lately; try hourly
                try:
                    self._tec_check = self._build_tec_check()
                except Exception as exc:
                    self._tec_check_retry_at = self._clock() + 3600.0
                    logger.warning(f"Timing check build failed; retry in 1 h: {exc}")
                    return 0
            if self._tec_check.due(now):
                return self._tec_check.run_once(now, on_progress=self._pet_watchdog)
        except Exception as exc:
            logger.warning(f"Timing check failed: {exc}")
        return 0

    def _get_iono_model(self):
        """Lazily build the ionospheric model used for F2 reflection
        heights (P-M22)."""
        if self._iono_model is None:
            from hamsci_dsp.ionosphere.model import IonosphericModel
            self._iono_model = IonosphericModel()
        return self._iono_model

    def _reflection_height_km(
        self, minute_timestamp: int, lat: float, lon: float
    ) -> float:
        """
        F2 reflection height (km) at a pierce point, from the ionospheric
        model (P-M22 — replaces a hardcoded 300 km).

        Falls back to the climatological default if the model is
        unavailable or returns an out-of-range height.
        """
        try:
            utc = datetime.fromtimestamp(minute_timestamp, tz=timezone.utc)
            heights = self._get_iono_model().get_layer_heights(
                timestamp=utc, latitude=lat, longitude=lon
            )
            if heights is not None and 150.0 < heights.hmF2 < 600.0:
                return float(heights.hmF2)
        except Exception as e:
            logger.debug(f"hmF2 model lookup failed, using fallback: {e}")
        return _F2_FALLBACK_HEIGHT_KM

    def _build_ipp_measurements(
        self,
        minute_timestamp: int,
        tec_estimates: Dict[Tuple[str, str], TECResult],
    ) -> List[IPPMeasurement]:
        """
        Build IPP measurements from TEC estimates for VTEC mapping.

        Computes ionospheric pierce points at the great-circle midpoint
        between receiver and transmitter, and converts sTEC to vTEC.
        """
        # Station coordinates — from the ONE catalogue.  These were rounded
        # to two decimals locally, up to 0.9 km out, and are used to place
        # ionospheric pierce points at the path midpoint.
        STATION_COORDS = {
            name: coords for name, coords in TRANSMITTER_COORDS.items()
            if name in _IPP_TRANSMITTERS
        }
        
        ipp_list = []
        for (station, mode), result in tec_estimates.items():
            if result.tec_u <= 0 or result.confidence < 0.3:
                continue
            
            # Look up station coordinates
            station_base = station.split('_')[0] if '_' in station else station
            coords = STATION_COORDS.get(station_base)
            if coords is None:
                continue
            
            station_lat, station_lon = coords
            
            # Compute IPP at midpoint
            ipp_lat, ipp_lon = self.vtec_mapper.compute_ipp(
                station_lat, station_lon
            )

            # Compute the elevation angle from the path geometry.
            gc_dist_km = self._great_circle_km(
                self.receiver_lat, self.receiver_lon, station_lat, station_lon
            )
            # n_hops from mode string (e.g. '2F2' -> 2, '1E' -> 1)
            n_hops = max(1, int(''.join(filter(str.isdigit, str(mode)[:2])) or '1'))
            # F2 reflection height from the ionospheric model at the pierce
            # point (P-M22 — replaces a hardcoded 300 km). The elevation
            # then comes from the shared spherical hop geometry (S2), not a
            # flat-Earth triangle.
            h_km = self._reflection_height_km(minute_timestamp, ipp_lat, ipp_lon)
            geom = hop_geometry(gc_dist_km, h_km, n_hops)
            elevation_geometric = max(5.0, min(85.0, geom.elevation_deg))

            for f_mhz in result.group_delay_ms.keys():
                elevation = elevation_geometric
                
                vtec, mf = self.vtec_mapper.stec_to_vtec(result.tec_u, elevation)
                uncertainty = max(1.0, result.tec_u * (1.0 - result.confidence))
                
                ipp_list.append(IPPMeasurement(
                    station=station,
                    frequency_mhz=f_mhz,
                    ipp_lat=ipp_lat,
                    ipp_lon=ipp_lon,
                    stec_tecu=result.tec_u,
                    vtec_tecu=vtec,
                    mapping_factor=mf,
                    elevation_deg=elevation,
                    uncertainty_tecu=uncertainty / mf,
                    propagation_mode=mode,
                ))
        
        return ipp_list

    def _write_physics_summary(
        self,
        timestamp: int,
        tec_estimates: Dict[str, TECResult],
        utc_consistent: bool
    ) -> bool:
        """Write global L3 Physics Fusion product.  Returns True if write succeeded."""
        # Simple summary records for now (flattened for HDF5 compatibility)
        # utc_offset_ms: median of t_vacuum_error_ms across all TEC estimates.
        # t_vacuum_error_ms is the TEC-fit intercept — the ionosphere-free D_clock,
        # i.e. the residual timing error after removing the dispersive ionospheric
        # component.  It is the best available UTC offset estimate from this pipeline.
        vacuum_errors = [r.t_vacuum_error_ms for r in tec_estimates.values()
                         if np.isfinite(r.t_vacuum_error_ms)]
        utc_offset = float(np.median(vacuum_errors)) if vacuum_errors else float('nan')
        # Uncertainty: MAD-based robust spread, converted to 1-sigma equivalent
        utc_unc = float(np.median(np.abs(np.array(vacuum_errors) - utc_offset)) * 1.4826) \
            if len(vacuum_errors) > 1 else float('nan')

        record = {
            'timestamp_utc': datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat().replace('+00:00', 'Z'),
            'minute_boundary_utc': timestamp,
            'stations_used': ", ".join(sorted(set(k[0] for k in tec_estimates.keys()))),
            'utc_offset_ms': utc_offset,
            'utc_uncertainty_ms': utc_unc,
            'utc_consistency_flag': utc_consistent,
            'processing_version': '5.0.0',
            'processed_at': datetime.now(timezone.utc).isoformat()
        }
        
        ok = self._timed_write(self.l3_writer, record, 'L3 physics summary')
        if ok:
            logger.info(f"Written L3 physics summary for {timestamp}")
        return ok

    def _write_tec_records(
        self,
        timestamp: int,
        tec_estimates: Dict[str, TECResult],
        vtec_by_station: Optional[Dict[str, float]] = None,
    ):
        """Write individual station TEC records for L3A product."""
        ts_iso = datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()
        if vtec_by_station is None:
            vtec_by_station = {}

        for (station, mode), result in tec_estimates.items():
            # Follow l3_tec_v1.json schema
            record = {
                'timestamp_utc': ts_iso,
                'minute_boundary': timestamp,
                'station': station,
                'propagation_mode': mode,
                'tec_tecu': float(result.tec_u),
                'vtec_tecu': float(vtec_by_station.get(station, float('nan'))),
                't_vacuum_error_ms': float(result.t_vacuum_error_ms),
                'confidence': float(result.confidence),
                'n_frequencies': int(result.n_frequencies),
                'residuals_ms': float(result.residuals_ms),
                # Format frequencies as comma-separated list
                'frequencies_mhz': ",".join([f"{f:.2f}" for f in result.group_delay_ms.keys()]),
                'quality_flag': (
                    'GOOD' if result.confidence > 0.8
                    and 0.0 <= result.tec_u <= 200.0 else 'MARGINAL'
                ),
                'validation_flag': 'UNVALIDATED',
                'processing_version': '5.0.0'
            }
            
            self._timed_write(self.tec_writer, record, f'TEC {station}')
            self._pet_watchdog()
        
        if tec_estimates:
            logger.info(f"Written {len(tec_estimates)} TEC station records for {timestamp}")

    def _get_tick_phase_reader(self, channel: str) -> Optional[DataProductReader]:
        """Get (or create) a cached reader for tick_phase data."""
        reader = self._tick_phase_reader_cache.get(channel)
        if reader is not None:
            return reader

        tp_dir = self.data_root / 'phase2' / channel / 'tick_phase'
        if not tp_dir.exists():
            return None

        try:
            reader = make_data_product_reader(
                data_dir=tp_dir,
                product_level='L2',
                product_name='tick_phase',
                channel=channel,
                use_registry=False,
                storage_config=self._storage_config,
            )
            self._tick_phase_reader_cache[channel] = reader
            return reader
        except Exception as e:
            logger.warning(f"Failed to create tick_phase reader for {channel}: {e}")
            return None

    def _read_tick_phase_minute(
        self,
        minute_timestamp: int
    ) -> Dict[str, List[Dict]]:
        """
        Read tick_phase data for a specific minute across all channels.

        Returns:
            Dict mapping channel -> List of tick records with keys:
                utc_epoch, carrier_phase_rad, snr_db, station, frequency_mhz
        """
        result: Dict[str, List[Dict]] = {}

        for channel in self.channels:
            reader = self._get_tick_phase_reader(channel)
            if reader is None:
                continue

            try:
                start_iso = datetime.fromtimestamp(
                    minute_timestamp, tz=timezone.utc
                ).isoformat().replace('+00:00', 'Z')
                end_iso = datetime.fromtimestamp(
                    minute_timestamp + 59.999, tz=timezone.utc
                ).isoformat().replace('+00:00', 'Z')

                items = reader.read_time_range(start=start_iso, end=end_iso)
                if not items:
                    continue

                records = []
                for item in items:
                    mb = item.get('minute_boundary_utc')
                    wc = item.get('window_center_second')
                    cp = item.get('carrier_phase_rad')

                    if mb is None or wc is None or cp is None:
                        continue

                    # Epoch = minute boundary + tick position within minute
                    try:
                        epoch = float(mb) + float(wc)
                    except (TypeError, ValueError):
                        continue

                    if not np.isfinite(cp):
                        continue

                    records.append({
                        'utc_epoch': epoch,
                        'carrier_phase_rad': float(cp),
                        'snr_db': float(item.get('snr_db', 0.0)),
                        'station': item.get('station', ''),
                        'frequency_mhz': float(item.get('frequency_mhz', 0.0)),
                    })

                if records:
                    result[channel] = records

            except Exception as e:
                logger.warning(f"Failed to read tick_phase for {channel}: {e}")
                continue

        return result

    def _read_gnss_vtec(self, epoch: float) -> Optional[Tuple[float, bool]]:
        """
        Read the nearest GNSS overhead VTEC measurement for a given epoch.

        Returns (VTEC in TECU, calibrated), or None if no data is available
        within ±120 s.  ``calibrated`` is the row's ``dcb_corrected`` flag;
        a table written before that column existed counts as uncalibrated.
        Reads from L3_gnss_vtec via the SQLite reader (Phase 4 cutover):
        the indexed (channel, timestamp_utc) range query is cheap, so the
        old TAIL_ROWS / per-cycle file-tail trick is no longer needed.
        """
        target_dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
        start_iso = (target_dt - timedelta(seconds=120)).isoformat().replace('+00:00', 'Z')
        end_iso = (target_dt + timedelta(seconds=120)).isoformat().replace('+00:00', 'Z')

        try:
            reader = make_data_product_reader(
                data_dir=self.gnss_vtec_dir,
                product_level='L3',
                product_name='gnss_vtec',
                channel='GNSS',
                storage_config=self._storage_config,
            )
        except Exception as e:
            logger.warning(f"Failed to open GNSS VTEC reader: {e}")
            return None

        try:
            try:
                rows = reader.read_time_range(
                    start=start_iso,
                    end=end_iso,
                    quality_flags=['GOOD', 'MARGINAL'],
                )
            except Exception as e:
                logger.warning(f"Failed to read L3_gnss_vtec: {e}")
                return None
        finally:
            close_fn = getattr(reader, 'close', None)
            if close_fn is not None:
                try:
                    close_fn()
                except Exception:
                    pass

        if not rows:
            return None

        # Find the row whose unix_timestamp is nearest to the target epoch.
        best_vtec = None
        best_cal = False
        best_dt = 121.0  # just above the ±120 s threshold
        for row in rows:
            ts = row.get('unix_timestamp')
            if ts is None:
                continue
            try:
                ts = float(ts)
            except (TypeError, ValueError):
                continue
            dt_sec = abs(ts - epoch)
            if dt_sec < best_dt:
                vtec = row.get('vtec_tecu')
                if vtec is None:
                    continue
                try:
                    best_vtec = float(vtec)
                except (TypeError, ValueError):
                    continue
                best_cal = bool(row.get('dcb_corrected', False))
                best_dt = dt_sec

        if best_vtec is not None and 0 < best_vtec <= 200:
            return best_vtec, best_cal
        return None

    @staticmethod
    def _gd_usable(result: Optional[TECResult]) -> bool:
        """A group-delay TEC good enough to anchor (confidence and range)."""
        return (result is not None and result.confidence >= 0.5
                and 0 < result.tec_u <= 200)

    @staticmethod
    def _choose_anchor(
        station: str,
        vtec_cal: Optional[Tuple[float, bool]],
        gim: Optional[GimValue],
        gd: Optional[TECResult],
    ) -> Tuple[Optional[float], str, Optional[float], Optional[str], Optional[float]]:
        """Pick one dTEC anchor for a station's path.

        Order: calibrated GNSS VTEC, the global map at the path midpoint,
        group-delay TEC, then none.  An uncalibrated GNSS row counts as
        absent.  Returns (tec, status, sigma, product, age_h); product and
        age_h belong to the map alone.
        """
        if vtec_cal is not None and vtec_cal[1]:
            return vtec_cal[0], 'ANCHORED_GNSS', 1.0, None, None
        if gim is not None and 0 < gim.vtec_tecu <= 200:
            return (gim.vtec_tecu, 'ANCHORED_GIM', gim.sigma_tecu,
                    gim.product, gim.age_h)
        if PhysicsFusionService._gd_usable(gd):
            sigma = getattr(gd, 'tec_uncertainty_tecu', None)
            return (gd.tec_u, 'ANCHORED_GROUP_DELAY',
                    float(sigma) if sigma is not None else float('nan'),
                    None, None)
        return None, 'NO_ANCHOR', None, None, None

    def _gim_at_midpoint(self, station: str, t: datetime) -> Optional[GimValue]:
        """Map VTEC at the receiver-transmitter path midpoint, if known."""
        coords = TRANSMITTER_COORDS.get(station)
        if coords is None or self.gim_store is None:
            return None
        lat, lon = midpoint(self.receiver_lat, self.receiver_lon, *coords)
        try:
            return self.gim_store.vtec(lat, lon, t)
        except Exception as e:
            logger.warning(f"GIM lookup failed for {station}: {e}")
            return None

    def _process_carrier_dtec(
        self,
        minute_timestamp: int,
        tec_estimates: Dict[Tuple[str, str], 'TECResult']
    ):
        """
        Compute carrier-phase dTEC for each channel and anchor to GNSS VTEC
        (preferred) or group-delay TEC (fallback).

        Reads tick_phase data (carrier phase per tick, ~55/min), converts to
        dTEC via Doppler, integrates, and anchors to the absolute TEC from
        the local ZED-F9P GNSS receiver (overhead VTEC) or, if unavailable,
        from the group-delay 1/f² fit.
        """
        tick_data = self._read_tick_phase_minute(minute_timestamp)
        if not tick_data:
            return

        # --- Anchor selection, per station path (priority order) ---
        # 1. Calibrated GNSS overhead VTEC from the local receiver
        #    (~1 TECU).  An uncalibrated row counts as absent.
        # 2. Global ionosphere map VTEC at the path midpoint (ANCHORED_GIM).
        # 3. Group-delay TEC from the HF 1/f² fit (poor: SNR ~0.13).
        # 4. No anchor (dTEC rate still valid as a relative product).
        minute_dt = datetime.fromtimestamp(minute_timestamp, tz=timezone.utc)
        vtec_cal = self._read_gnss_vtec(float(minute_timestamp + 30))  # mid-minute
        if vtec_cal is not None and not vtec_cal[1]:
            logger.debug("GNSS VTEC row is uncalibrated; not used as an anchor")

        # Last usable group-delay result per station wins, as before.
        gd_by_station: Dict[str, TECResult] = {}
        for (station, mode), result in tec_estimates.items():
            if self._gd_usable(result):
                gd_by_station[station] = result
            elif 0 < result.tec_u <= 200:
                logger.debug(
                    f"dTEC anchor suppressed for {station}: group-delay TEC confidence "
                    f"{result.confidence:.2f} < 0.5 threshold "
                    f"(TEC={result.tec_u:.1f} TECU). dTEC will be unanchored."
                )

        # Anchor lookup: station -> (tec, status, sigma, product, age_h)
        anchor_by_station: Dict[str, Tuple] = {}
        for channel_records in tick_data.values():
            for r in channel_records:
                st = r.get('station', '')
                if isinstance(st, bytes):
                    st = st.decode('utf-8', errors='replace')
                if st and st not in anchor_by_station:
                    gim = None
                    if not (vtec_cal is not None and vtec_cal[1]):
                        gim = self._gim_at_midpoint(st, minute_dt)
                    anchor_by_station[st] = self._choose_anchor(
                        st, vtec_cal, gim, gd_by_station.get(st))

        ts_iso = datetime.fromtimestamp(
            minute_timestamp, tz=timezone.utc
        ).isoformat()
        n_written = 0
        status_counts: Dict[str, int] = defaultdict(int)

        for channel, records in tick_data.items():
            if len(records) < 5:
                continue

            # Shared channels contain multiple stations — group by station
            by_station: Dict[str, List[Dict]] = defaultdict(list)
            for r in records:
                st = r.get('station', '')
                if isinstance(st, bytes):
                    st = st.decode('utf-8', errors='replace')
                if st:
                    by_station[st].append(r)

            for station, station_records in by_station.items():
                if len(station_records) < 5:
                    continue

                freq_mhz = station_records[0]['frequency_mhz']
                if freq_mhz <= 0:
                    continue

                # Anchor chosen for this station's path
                (anchor_tec, anchor_src_status, anchor_sigma,
                 anchor_product, anchor_age_h) = anchor_by_station.get(
                    station, (None, 'NO_ANCHOR', None, None, None))
                anchor_epoch = float(minute_timestamp + 30) if anchor_tec else None

                try:
                    dtec_result = self.carrier_tec.compute_dtec_from_records(
                        records=station_records,
                        frequency_mhz=freq_mhz,
                        station=station,
                        channel=channel,
                        anchor_tec_tecu=anchor_tec,
                        anchor_epoch=anchor_epoch,
                    )
                except Exception as e:
                    logger.debug(f"dTEC computation failed for {channel}/{station}: {e}")
                    continue

                if dtec_result is None or dtec_result.n_points < 3:
                    continue

                # Compute summary statistics for the minute
                dtec_arr = np.array(dtec_result.dtec_tecu)
                rate_arr = np.array(dtec_result.dtec_rate_tecu_per_s)

                dtec_mean = float(np.mean(dtec_arr))
                dtec_std = float(np.std(dtec_arr))
                rate_mean = float(np.mean(rate_arr))

                # Quality flag.
                # Unanchored dTEC is capped at MARGINAL: dtec_mean_tecu has no
                # absolute reference and drifts freely (P1-B in physics review).
                # Only dtec_rate_tecu_per_s is reliable when unanchored.
                if dtec_result.n_points >= 30 and dtec_result.mean_snr_db >= 15:
                    qflag = 'GOOD'
                elif dtec_result.n_points >= 10 and dtec_result.mean_snr_db >= 8:
                    qflag = 'MARGINAL'
                else:
                    qflag = 'BAD'
                if not dtec_result.is_anchored and qflag == 'GOOD':
                    qflag = 'MARGINAL'  # Unanchored: integrated TEC is relative only

                # P3-A: Downgrade quality when phase unwrapping is ambiguous
                unwrap_q = getattr(dtec_result, 'unwrap_quality', 1.0)
                n_jumps = getattr(dtec_result, 'n_phase_jumps', 0)
                if unwrap_q < 0.8 and qflag == 'GOOD':
                    qflag = 'MARGINAL'
                elif unwrap_q < 0.5:
                    qflag = 'BAD'

                # anchor_status: human-readable reason for anchor state
                if dtec_result.is_anchored:
                    anchor_status = anchor_src_status
                elif anchor_tec is not None:
                    anchor_status = 'ANCHOR_LOW_CONF'
                else:
                    anchor_status = 'NO_ANCHOR'

                record = {
                    'timestamp_utc': ts_iso,
                    'minute_boundary': minute_timestamp,
                    'station': station,
                    'channel': channel,
                    'frequency_mhz': freq_mhz,
                    'n_ticks': dtec_result.n_points,
                    'dtec_mean_tecu': dtec_mean,
                    'dtec_std_tecu': dtec_std,
                    'dtec_rate_tecu_per_s': rate_mean,
                    'anchor_tec_tecu': anchor_tec if anchor_tec else float('nan'),
                    'anchor_sigma_tecu': anchor_sigma,
                    'anchor_product': anchor_product,
                    'anchor_age_h': anchor_age_h,
                    'is_anchored': dtec_result.is_anchored,
                    'anchor_status': anchor_status,
                    'sigma_noise_tecu': dtec_result.sigma_dtec_tecu,
                    'mean_snr_db': dtec_result.mean_snr_db,
                    'unwrap_quality': unwrap_q,
                    'n_phase_jumps': n_jumps,
                    'quality_flag': qflag,
                    'processing_version': '5.0.0',
                }

                if self._timed_write(self.dtec_writer, record, f'dTEC {channel}/{station}'):
                    n_written += 1
                    status_counts[anchor_status] += 1

                self._pet_watchdog()

                # P3-B: Write full per-tick time series so ~1-second resolution
                # is preserved for scintillation and TID analysis.
                # Batch all ticks into a single HDF5 open/close cycle to avoid
                # SSD thrashing and HDF5 heap fragmentation (~500 writes/min → ~1).
                try:
                    epochs = dtec_result.epochs
                    rates = dtec_result.dtec_rate_tecu_per_s
                    dtecs = dtec_result.dtec_tecu
                    ts_batch = []
                    for ep, rate, dtec_val in zip(epochs, rates, dtecs):
                        ts_batch.append({
                            'timestamp_utc': datetime.fromtimestamp(
                                ep, tz=timezone.utc
                            ).isoformat(),
                            'epoch': float(ep),
                            'minute_boundary': minute_timestamp,
                            'station': station,
                            'channel': channel,
                            'frequency_mhz': freq_mhz,
                            'dtec_rate_tecu_per_s': float(rate),
                            'dtec_tecu': float(dtec_val),
                            'is_anchored': dtec_result.is_anchored,
                            'anchor_status': anchor_status,
                            'snr_db': float(dtec_result.mean_snr_db),
                            'processing_version': '5.0.0',
                        })
                    self._timed_write_batch(
                        self.dtec_ts_writer, ts_batch,
                        f'dTEC_ts {channel}/{station}'
                    )
                    self._pet_watchdog()
                except Exception as e:
                    logger.debug(f"Failed to write dTEC time series for {channel}/{station}: {e}")

        if n_written > 0:
            by_status = ", ".join(
                f"{k}={v}" for k, v in sorted(status_counts.items()))
            logger.info(
                f"Written {n_written} carrier-phase dTEC records for {minute_timestamp} "
                f"(anchors: {by_status})"
            )

        # P3-C: Differential carrier-phase TEC between frequency pairs.
        # For stations with multiple frequencies (WWV: 5, WWVH: 4, CHU: 3),
        # the inter-frequency differential removes common-mode errors (clock,
        # geometry) and isolates the dispersive ionospheric component.
        # This is the correct GNSS-style approach (analogous to L1-L2 combination).
        # Results are logged; HDF5 write will be added once validated.
        self._compute_differential_dtec_pairs(tick_data, minute_timestamp)

    def _compute_differential_dtec_pairs(
        self,
        tick_data: Dict[str, List[Dict]],
        minute_timestamp: int,
    ):
        """
        P3-C: Compute inter-frequency differential dTEC for multi-frequency stations.

        Groups tick_phase records by (station, frequency), computes per-frequency
        CarrierTECResult, then calls compute_differential_dtec() on all pairs.
        The differential removes common-mode errors and isolates ionospheric dispersion.
        """
        # Collect per-(station, freq) records across all channels
        by_station_freq: Dict[str, Dict[float, List[Dict]]] = defaultdict(lambda: defaultdict(list))
        for channel, records in tick_data.items():
            for r in records:
                st = r.get('station', '')
                if isinstance(st, bytes):
                    st = st.decode('utf-8', errors='replace')
                freq = float(r.get('frequency_mhz', 0.0))
                if st and freq > 0:
                    by_station_freq[st][freq].append(r)

        for station, freq_records in by_station_freq.items():
            freqs = sorted(freq_records.keys())
            if len(freqs) < 2:
                continue  # Need at least 2 frequencies for a differential

            # Compute per-frequency CarrierTECResult
            freq_results: Dict[float, Any] = {}
            for freq_mhz, records in freq_records.items():
                if len(records) < 5:
                    continue
                try:
                    result = self.carrier_tec.compute_dtec_from_records(
                        records=records,
                        frequency_mhz=freq_mhz,
                        station=station,
                        channel='DIFFERENTIAL',
                    )
                    if result is not None and result.n_points >= 3:
                        freq_results[freq_mhz] = result
                except Exception as e:
                    logger.debug(f"Differential dTEC: per-freq compute failed {station}/{freq_mhz}: {e}")

            if len(freq_results) < 2:
                continue

            # Compute differential between all frequency pairs (lowest vs highest
            # gives the largest dispersive signal; log all pairs for now)
            sorted_freqs = sorted(freq_results.keys())
            n_pairs = 0
            best_diff = None  # lowest-highest pair (largest dispersive signal)
            ts_iso = datetime.fromtimestamp(minute_timestamp, tz=timezone.utc).isoformat().replace('+00:00', 'Z')
            for i, f1 in enumerate(sorted_freqs):
                for f2 in sorted_freqs[i + 1:]:
                    try:
                        diff = self.carrier_tec.compute_differential_dtec(
                            freq_results[f1], freq_results[f2]
                        )
                        if diff is None:
                            continue
                        n_pairs += 1
                        n_pts = diff['n_points']
                        rms = diff['rms_diff_tecu']
                        mean_diff = float(np.mean(diff['dtec_diff_tecu']))
                        logger.debug(
                            f"Differential dTEC {station} {f1:.2f}-{f2:.2f} MHz: "
                            f"RMS={rms:.4f} TECU mean={mean_diff:.4f} TECU n={n_pts}"
                        )
                        # Track the widest-separation pair for INFO-level summary
                        if i == 0 and f2 == sorted_freqs[-1]:
                            best_diff = (f1, f2, diff, mean_diff)
                        # Determine quality flag
                        if n_pts >= 30 and rms < 0.5:
                            qflag = 'GOOD'
                        elif n_pts >= 10 and rms < 2.0:
                            qflag = 'MARGINAL'
                        else:
                            qflag = 'BAD'
                        # Write to HDF5
                        diff_record = {
                            'timestamp_utc': ts_iso,
                            'minute_boundary': minute_timestamp,
                            'station': station,
                            'freq1_mhz': f1,
                            'freq2_mhz': f2,
                            'rms_diff_tecu': rms,
                            'mean_diff_tecu': mean_diff,
                            'n_points': n_pts,
                            'quality_flag': qflag,
                            'processing_version': '5.0.0',
                        }
                        self._timed_write(self.dtec_diff_writer, diff_record, f'dtec_diff {station} {f1}/{f2}')
                        self._pet_watchdog()
                    except Exception as e:
                        logger.debug(f"Differential dTEC pair {station} {f1}/{f2}: {e}")

            if n_pairs > 0:
                info_parts = [
                    f"Differential dTEC {station}: {n_pairs} pair(s) "
                    f"from {len(freq_results)} freqs {[f'{f:.2f}' for f in sorted_freqs]} MHz"
                ]
                if best_diff is not None:
                    f1, f2, d, mean_d = best_diff
                    info_parts.append(
                        f"  widest pair {f1:.2f}-{f2:.2f} MHz: "
                        f"RMS={d['rms_diff_tecu']:.4f} TECU mean={mean_d:.4f} TECU n={d['n_points']}"
                    )
                logger.info("\n".join(info_parts))

    def _seed_processed_minutes_from_l3(self) -> None:
        """Seed ``_processed_minutes`` from minutes already written to the
        L3 dtec output (P-H25).

        ``_processed_minutes`` is an in-memory set, so on every restart it
        is empty; the startup lookback window then reprocesses minutes
        whose L3 records already exist, producing duplicate TEC/dTEC/L3
        records (the contract forbids duplicate records).  Reading the
        ``minute_boundary`` column from the recent L3_dtec rows back into
        the set makes the loop's ``target_minute in self._processed_minutes``
        guard effective across a restart.  The set is pruned to a 12 h
        window elsewhere, so scanning the last three days is sufficient
        — matching the previous three-most-recent-day-file scan.
        """
        try:
            reader = make_data_product_reader(
                data_dir=self.data_root / 'phase2' / 'science' / 'dtec',
                product_level='L3',
                product_name='dtec',
                channel='AGGREGATED',
                storage_config=self._storage_config,
            )
        except Exception as e:
            logger.debug(f"L3 seed reader init failed: {e}")
            return

        try:
            now_utc = datetime.now(timezone.utc)
            start_iso = (now_utc - timedelta(days=3)).isoformat().replace('+00:00', 'Z')
            end_iso = now_utc.isoformat().replace('+00:00', 'Z')
            try:
                rows = reader.read_time_range(start=start_iso, end=end_iso)
            except Exception as e:
                logger.debug(f"L3 seed read failed: {e}")
                rows = []
        finally:
            close_fn = getattr(reader, 'close', None)
            if close_fn is not None:
                try:
                    close_fn()
                except Exception:
                    pass

        seeded = 0
        for row in rows:
            mb = row.get('minute_boundary')
            if mb is None:
                continue
            # Normalise to a minute-aligned epoch second so the value
            # matches the loop's target_minute exactly.
            m = int(mb)
            m -= m % 60
            if m not in self._processed_minutes:
                self._processed_minutes.add(m)
                seeded += 1
        if seeded:
            logger.info(
                f"Seeded {seeded} already-processed minute(s) from L3 "
                f"output — restart will not reprocess them"
            )

    def _startup_lookback_minutes(self) -> int:
        """Return how many minutes back to scan on startup.

        Reads the last written timestamp from the L3 dtec table to find
        where processing stopped.  Falls back to the newest L2 timing
        measurement timestamp if no L3 output exists yet.  Capped at
        30 minutes (real-time priority over backfill).

        UTC-midnight-crossing semantics from the previous file-scan
        version are preserved: we find the most-recent dtec timestamp
        and treat it as "current" only if ≤5 min old; older means
        backfill from there.  With a single SQLite table that's just a
        ``MAX(minute_boundary)`` plus an age check.
        """
        last_written_ts = 0.0

        try:
            reader = make_data_product_reader(
                data_dir=self.data_root / 'phase2' / 'science' / 'dtec',
                product_level='L3',
                product_name='dtec',
                channel='AGGREGATED',
                storage_config=self._storage_config,
            )
        except Exception:
            reader = None

        if reader is not None:
            try:
                now_utc = datetime.now(timezone.utc)
                # 24h window is well past the 30-min cap below.
                start_iso = (now_utc - timedelta(hours=24)).isoformat().replace('+00:00', 'Z')
                end_iso = now_utc.isoformat().replace('+00:00', 'Z')
                try:
                    rows = reader.read_time_range(start=start_iso, end=end_iso)
                except Exception:
                    rows = []
            finally:
                close_fn = getattr(reader, 'close', None)
                if close_fn is not None:
                    try:
                        close_fn()
                    except Exception:
                        pass

            if rows:
                last_row = rows[-1]
                mb = last_row.get('minute_boundary')
                if mb is not None:
                    try:
                        ts = float(mb)
                    except (TypeError, ValueError):
                        ts = 0.0
                else:
                    ts_iso = last_row.get('timestamp_utc')
                    try:
                        ts = datetime.fromisoformat(
                            str(ts_iso).replace('Z', '+00:00')
                        ).timestamp() if ts_iso else 0.0
                    except (TypeError, ValueError):
                        ts = 0.0
                # If the latest row is current (≤5 min old), no backfill
                # gap exists; otherwise resume from there.
                if ts > 0.0 and time.time() - ts > 5 * 60:
                    last_written_ts = ts

        if last_written_ts == 0.0:
            # No (or only fresh) L3 output — fall back to the newest L2
            # timing-measurement timestamp across channels.
            now_utc = datetime.now(timezone.utc)
            start_iso = (now_utc - timedelta(hours=24)).isoformat().replace('+00:00', 'Z')
            end_iso = now_utc.isoformat().replace('+00:00', 'Z')
            for channel in self.channels:
                try:
                    l2_reader = make_data_product_reader(
                        data_dir=self.data_root / 'phase2' / channel / 'clock_offset',
                        product_level='L2',
                        product_name='timing_measurements',
                        channel=channel,
                        storage_config=self._storage_config,
                    )
                except Exception:
                    continue
                try:
                    try:
                        l2_rows = l2_reader.read_time_range(start=start_iso, end=end_iso)
                    except Exception:
                        l2_rows = []
                finally:
                    close_fn = getattr(l2_reader, 'close', None)
                    if close_fn is not None:
                        try:
                            close_fn()
                        except Exception:
                            pass
                if not l2_rows:
                    continue
                mb = l2_rows[-1].get('minute_boundary_utc')
                if mb is None:
                    mb = l2_rows[-1].get('minute_boundary')
                if mb is None:
                    continue
                try:
                    ts = float(mb)
                except (TypeError, ValueError):
                    continue
                if ts > last_written_ts:
                    last_written_ts = ts

        if last_written_ts == 0.0:
            return 5

        gap_minutes = int((time.time() - last_written_ts) / 60) + 10
        if gap_minutes <= 5:
            return 5

        # Cap to 30 minutes.  Physics/fusion is a real-time service: spending
        # startup time backfilling hours of old data delays chrony SHM updates
        # and can cascade into system-clock drift.  Missed history can be
        # reprocessed offline if needed.
        MAX_STARTUP_LOOKBACK = 30
        capped = min(gap_minutes, MAX_STARTUP_LOOKBACK)
        last_dt = datetime.fromtimestamp(last_written_ts, tz=timezone.utc).strftime('%H:%M:%SZ')
        if gap_minutes > MAX_STARTUP_LOOKBACK:
            logger.warning(
                f"Startup: last L3 output at {last_dt}, gap is ~{gap_minutes} minutes — "
                f"capping lookback to {MAX_STARTUP_LOOKBACK} min (real-time priority)"
            )
        else:
            logger.info(
                f"Startup: last L3 output at {last_dt}, gap is ~{gap_minutes} minutes — "
                f"extending lookback to {capped} minutes to backfill"
            )
        return capped

    def run(self):
        """Main service loop."""
        self.running = True
        
        # Handle signals
        signal.signal(signal.SIGTERM, self._signal_handler)
        signal.signal(signal.SIGINT, self._signal_handler)
        
        # Notify systemd we're ready
        if SYSTEMD_AVAILABLE:
            systemd_daemon.notify('READY=1')
            logger.info("Systemd watchdog enabled")
        
        logger.info("Service started. Polling for data...")

        # On restart after a gap (crash, update, etc.) the standard 5-minute
        # lookback window misses all minutes between the last processed minute
        # and now.  Compute a wider initial window that shrinks to 5 once we
        # have caught up to real-time.  Seed _processed_minutes from the L3
        # output first so the wider window does not reprocess (and duplicate)
        # minutes already written before the restart (P-H25).
        self._seed_processed_minutes_from_l3()
        self._max_lookback = self._startup_lookback_minutes()
        
        while self.running:
            try:
                # Notify systemd watchdog
                if SYSTEMD_AVAILABLE:
                    systemd_daemon.notify('WATCHDOG=1')
                
                self._poll_once()
                self._run_tec_check()
                
                # Sleep until next poll or minute
                # We process once per minute, check every second for shutdown
                time.sleep(1.0)
                
            except Exception as e:
                logger.error(f"Error in main loop: {e}", exc_info=True)
                time.sleep(10)

    def _poll_once(self) -> None:
        """One pass of the run loop: read and process the due minutes."""
        # Align to next minute boundary processing
        now = time.time()
        # Process last few minutes to find enough frequencies for verification
        # L2 calibration service has ~1-2 minute lag, so we look back 2-5 minutes
        # We retry each minute up to 3 times to handle L2 write delays.
        # self._max_lookback starts wide on restart (to cover any gap) and
        # shrinks to 5 once we have caught up to within 5 minutes of now.
        if self._max_lookback > 5:
            oldest_target = int(now) - (int(now) % 60) - (60 * self._max_lookback)
            if self.last_processed_minute >= oldest_target:
                self._max_lookback = max(5, self._max_lookback - 1)
        for offset in range(self._max_lookback, 1, -1):
            target_minute = int(now) - (int(now) % 60) - (60 * offset)

            # Never re-process a minute that already succeeded
            if target_minute in self._processed_minutes:
                continue

            # Time-based retry: abandon after _retry_abandon_seconds,
            # cooldown between attempts to avoid hammering the reader.
            first_attempt = self._minute_first_attempt.get(target_minute)
            if first_attempt is not None and (now - first_attempt) > self._retry_abandon_seconds:
                continue  # Abandoned — past retry window
            last_attempt = self._minute_last_attempt.get(target_minute, 0.0)
            if (now - last_attempt) < self._retry_cooldown_seconds:
                continue  # Cooling down — skip this pass

            # Try to process this minute
            self._pet_watchdog()
            station_data = self._read_l2_slice(target_minute)
            self._note_l2_read(self._clock(), bool(station_data))
            self._pet_watchdog()
            if station_data:
                ok = self.process_minute(target_minute, station_data=station_data)
                if ok:
                    self.last_processed_minute = max(self.last_processed_minute, target_minute)
                    self._processed_minutes.add(target_minute)
                    self._minute_first_attempt.pop(target_minute, None)
                    self._minute_last_attempt.pop(target_minute, None)
                else:
                    if first_attempt is None:
                        self._minute_first_attempt[target_minute] = now
                    self._minute_last_attempt[target_minute] = now
                    logger.warning(f"L3 write failed for minute {target_minute}, will retry")
            else:
                if first_attempt is None:
                    self._minute_first_attempt[target_minute] = now
                    logger.debug(f"No L2 data for minute {target_minute}, will retry for up to {self._retry_abandon_seconds}s")
                self._minute_last_attempt[target_minute] = now

        self._check_l2_starvation(self._clock())
        self._prune_retry_counters(now)

    def _signal_handler(self, signum, frame):
        logger.info(f"Signal {signum} received, shutting down...")
        self.running = False

    @staticmethod
    def _great_circle_km(
        lat1: float, lon1: float, lat2: float, lon2: float
    ) -> float:
        """Delegates to hamsci_dsp.geometry.great_circle_km (geodesic WGS-84)."""
        return great_circle_km(lat1, lon1, lat2, lon2)


def _load_receiver_coords(config_path: str) -> tuple:
    """
    Read receiver lat/lon from the timestd config toml: [station]
    latitude/longitude, else the centre of [station] grid_square.
    Returns (lat, lon) or (None, None) if unavailable.
    """
    if tomllib is None:
        return None, None
    try:
        with open(config_path, 'rb') as f:
            cfg = tomllib.load(f)
        station = cfg.get('station', {})
        lat = station.get('latitude')
        lon = station.get('longitude')
        if lat is not None and lon is not None:
            return float(lat), float(lon)
        grid = station.get('grid_square')
        if grid:
            from hamsci_dsp.geometry import grid_to_latlon
            return grid_to_latlon(str(grid))
    except Exception as e:
        logger.warning(f"Could not read receiver coords from {config_path}: {e}")
    return None, None


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Physics-Based Fusion Service')
    parser.add_argument('--data-root', default='/var/lib/timestd', help='Data root directory')
    parser.add_argument('--output', default='/var/lib/timestd/phase2/fusion', help='Output directory')
    parser.add_argument('--config', default='/etc/hamsci-physics/config.toml',
                        help='Path to timestd-config.toml')
    parser.add_argument('--receiver-lat', type=float, default=None,
                        help='Receiver latitude (overrides config toml)')
    parser.add_argument('--receiver-lon', type=float, default=None,
                        help='Receiver longitude (overrides config toml)')

    args = parser.parse_args()

    # Resolve receiver coordinates: CLI > config toml > built-in default
    rx_lat, rx_lon = args.receiver_lat, args.receiver_lon
    if rx_lat is None or rx_lon is None:
        rx_lat, rx_lon = _load_receiver_coords(args.config)

    # Load GNSS VTEC path and [storage] config from the config file.
    gnss_vtec_dir = None
    gim_dir: Optional[Path] = Path("/var/lib/timestd/ionex")
    receiver_id = None
    storage_config = {}
    if tomllib is not None:
        try:
            with open(args.config, 'rb') as _f:
                _cfg = tomllib.load(_f)
            storage_config = _cfg.get('storage', {}) or {}
            receiver_id = (_cfg.get('station', {}) or {}).get('callsign') or None
            fusion_cfg = _cfg.get('fusion', {}) or {}
            if 'gim_dir' in fusion_cfg:
                # An empty string turns the map anchor off.
                gim_dir = Path(fusion_cfg['gim_dir']) if fusion_cfg['gim_dir'] else None
            gnss_cfg = _cfg.get('gnss_vtec', {})
            if gnss_cfg.get('enabled', False):
                hdf5_rel = gnss_cfg.get('hdf5_path')
                if hdf5_rel:
                    p = Path(hdf5_rel)
                    # Resolve relative paths against data_root
                    gnss_vtec_dir = p if p.is_absolute() else Path(args.data_root) / p
        except Exception as e:
            logger.warning(f"Could not read gnss_vtec config: {e}")

    service = PhysicsFusionService(
        data_root=args.data_root,
        output_dir=args.output,
        receiver_lat=rx_lat,
        receiver_lon=rx_lon,
        gnss_vtec_dir=gnss_vtec_dir,
        storage_config=storage_config,
        gim_dir=gim_dir,
        receiver_id=receiver_id,
    )

    service.run()
