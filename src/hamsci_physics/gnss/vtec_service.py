"""Real-time GNSS VTEC service for hamsci-physics (ported from hf-timestd
``scripts/live_vtec.py``): ZED-F9P or LG290P, dual-clock timing metadata.

Run as ``python -m hamsci_physics.gnss.vtec_service --gnss-config PATH --config PATH``.

This script consumes UBX messages (NAV-SAT + RXM-RAWX) from a ZED-F9P (typically
via a TCP stream) and produces a station-local VTEC time series.

Timing model
------------

This pipeline carries two distinct clocks:

- **GNSS observation time**: `(week, rcvTow)` from `RXM-RAWX`, where `rcvTow` is
  a fractional (sub-second) receiver time-of-week captured by the GNSS
  measurement engine at the observation epoch. GNSS-derived observables should
  be indexed by this time base for defensible rate/variability metrics.

- **System receipt time**: `unix_timestamp = time.time()` when the message is
  received/processed on the host. This time base may include OS/network jitter
  and is recorded for cross-stream alignment (e.g., to HF/RTP metadata).

To support defensible cross-correlation between GNSS and HF products, the
outputs include an explicit estimate of the system-vs-GNSS offset and a running
mean/std of that offset.

CSV output
----------

When CSV saving is enabled (``save_csv``), each VTEC line is written as the
following; with it off, epochs go nowhere but the product writer:

`unix_timestamp,gnss_week,gnss_rcvTow_s,vtec_tecu,n_satellites,unix_minus_gnss_s,unix_minus_gnss_mean_s,unix_minus_gnss_std_s`

HDF5 output
-----------

When HDF5 saving is enabled, each appended record includes the same fields in
addition to standard metadata (quality flag, elevation mask, DCB corrected).
"""

import logging
import time
import sys
import argparse
from collections import deque
import math
import json

# Systemd watchdog support
try:
    from systemd import daemon as systemd_daemon
    SYSTEMD_AVAILABLE = True
except ImportError:
    SYSTEMD_AVAILABLE = False

import os
import tomllib
from pathlib import Path
from typing import Optional, TextIO

from hamsci_dsp.io import make_data_product_writer
from hamsci_physics.cddis import CDDISDownloader
from hamsci_physics.gnss.gnss_source import make_source
from hamsci_physics.gnss.ubx_parser import UBXParser
from hamsci_physics.gnss.rtcm3_adapter import RTCM3Adapter, looks_like_rtcm3
from hamsci_physics.gnss.broadcast_ephemeris import BroadcastEphemeris
from hamsci_physics.gnss.brdc_fetcher import BrdcFetcher, DEFAULT_BRDC_URL
from hamsci_physics.gnss.gnss_tec import GNSSTECAnalyzer
from hamsci_physics.gnss.station import station_ecef

# INFO by default; [logging] level in the config overrides it in main().
# This used to be DEBUG, which logged every RXM-RAWX / NAV-SAT frame and every
# skipped satellite -- several journal lines a second, forever (B4 2026-09-28).
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s: %(message)s'
)
logger = logging.getLogger("vtec_service")


def _sleep_petting_watchdog(seconds: float, slice_s: float = 20.0) -> None:
    """Sleep ``seconds`` without starving the unit's WatchdogSec=60.

    The reconnect backoff grows to 120 s.  As one time.sleep() it outlived
    the watchdog and systemd killed the process mid-backoff (AC0G-ND,
    2026-10-04 21:32:03Z, while its GNSS port refused connections)."""
    end = time.monotonic() + seconds
    while True:
        if SYSTEMD_AVAILABLE:
            systemd_daemon.notify('WATCHDOG=1')
        left = end - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(slice_s, left))

def _read_toml(path) -> dict:
    """One TOML file as a dict; a missing or unreadable file reads as empty."""
    path = Path(path)
    if not path.exists():
        return {}
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except Exception as e:
        logger.error(f"Failed to load config {path}: {e}")
        return {}


def load_config(gnss_path, main_path) -> dict:
    """[gnss_vtec] and [station] from gnss_path; [storage] and [logging] from
    main_path.  A [station] key in gnss_path wins over the same key in
    main_path."""
    g = _read_toml(gnss_path)
    m = _read_toml(main_path)
    station = dict(m.get("station") or {})
    station.update(g.get("station") or {})
    return {
        "gnss_vtec": g.get("gnss_vtec") or {},
        "station": station,
        "storage": m.get("storage") or {},
        "logging": m.get("logging") or {},
    }


# ── Averaging, receiver-bias memory, bias-file refresh (review 2026-12-23) ──

def robust_mean(values, floor_tecu: float = 5.0, k: float = 4.0):
    """Mean of the satellites' VTEC after a symmetric outlier gate.

    Keeps values within max(floor_tecu, k * 1.4826 * MAD) of the median, on both
    sides: the old gates dropped only low values, which lifted night VTEC.
    Returns (mean, n_used), or (None, 0) for no values.
    """
    vals = sorted(float(v) for v in values)
    if not vals:
        return None, 0
    n = len(vals)
    med = vals[n // 2] if n % 2 else 0.5 * (vals[n // 2 - 1] + vals[n // 2])
    dev = sorted(abs(v - med) for v in vals)
    mad = dev[n // 2] if n % 2 else 0.5 * (dev[n // 2 - 1] + dev[n // 2])
    lim = max(floor_tecu, k * 1.4826 * mad)
    kept = [v for v in vals if abs(v - med) <= lim]
    return sum(kept) / len(kept), len(kept)


def load_rx_dcb(path, source_id: str):
    """The receiver DCB (metres) saved for this receiver, or None."""
    try:
        rec = json.loads(Path(path).read_text()).get(source_id)
        v = float(rec["meters"]) if rec else None
        return v if v is None or math.isfinite(v) else None
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def vtec_floor(calibrated: bool) -> float:
    """Lowest epoch VTEC kept.  Calibrated, values below -5 TECU mean a broken
    pipeline.  Uncalibrated (no satellite biases or no receiver DCB yet), the whole
    receiver bias can sit in the value, so the floor only stops garbage; the
    record says dcb_corrected = False."""
    return -5.0 if calibrated else -100.0


def save_rx_dcb(path, source_id: str, meters: float) -> None:
    """Save the receiver DCB for this receiver, keeping any others, atomically."""
    path = Path(path)
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data[source_id] = {"meters": float(meters), "updated_unix": time.time()}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
    os.replace(tmp, path)


class BiasRefresher:
    """Fetch satellite biases again: every retry_s while none have loaded, every
    refresh_s once they have.  load() returns a bias dict ({} on failure).  With
    background=True it runs in a thread (a download can outlast WatchdogSec) and a
    later maybe() installs the result; a failed refresh keeps the biases in use.
    now=None makes the first attempt due at once."""

    def __init__(self, load, have: bool, now, retry_s: float = 6 * 3600,
                 refresh_s: float = 24 * 3600, background: bool = False):
        self.load, self.have = load, have
        self.retry_s, self.refresh_s = retry_s, refresh_s
        self.background = background
        self.last_try = now
        self._thread = None
        self._result = None

    def _due(self, now):
        if self.last_try is None:      # never tried: due at once
            return True
        return now - self.last_try >= (self.refresh_s if self.have else self.retry_s)

    def _install(self, analyzer, data):
        if data:
            analyzer.set_dcb_data(data)
            self.have = True
            logger.info(f"Satellite biases loaded: {len(data)} entries")
        else:
            logger.warning("Satellite bias refresh found nothing; keeping what is in use")

    def maybe(self, analyzer, now: float) -> None:
        if self._thread is not None:
            if self._thread.is_alive():
                return
            self._thread = None
            self._install(analyzer, self._result)
            return
        if not self._due(now):
            return
        self.last_try = now
        if not self.background:
            self._install(analyzer, self.load())
            return
        import threading

        def run():
            try:
                self._result = self.load()
            except Exception as e:          # a refresh must never kill the service
                logger.error(f"Satellite bias refresh failed: {e}")
                self._result = {}
        self._thread = threading.Thread(target=run, name="bias-refresh", daemon=True)
        self._thread.start()


def load_bias_data(downloader, mirror_url=None) -> dict:
    """Download and parse the latest satellite bias file; {} when none could be had.
    mirror_url ([gnss_vtec] bias_mirror_url) wins over $GNSS_BIAS_MIRROR_URL."""
    path = downloader.download_latest_rapid_dcb(mirror_url=mirror_url)
    if not path:
        return {}
    return downloader.parse_biases(path) or {}


def write_epoch_line(line: str, csv_file: Optional[TextIO]) -> None:
    """Write one epoch line to the CSV when there is one; otherwise nothing."""
    if csv_file:
        csv_file.write(line)


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Real-time VTEC from ZED-F9P / LG290P")
    parser.add_argument("--host", help="receiver IP (overrides config)")
    parser.add_argument("--port", type=int, help="receiver TCP port (overrides config)")
    parser.add_argument("--device", help="Local USB serial device, e.g. /dev/ttyACM1 "
                                         "(overrides host/port and config)")
    parser.add_argument("--download-only", action="store_true", help="Download DCBs and exit")
    parser.add_argument("--gnss-config", default="/etc/hamsci-physics/gnss-vtec.toml",
                        type=Path, help="Path to gnss-vtec.toml ([gnss_vtec], [station])")
    parser.add_argument("--config", default="/etc/hf-timestd/timestd-config.toml",
                        type=Path, help="Path to the main config ([storage], [logging], [station])")
    args = parser.parse_args(argv)

    config = load_config(args.gnss_config, args.config)
    gnss_cfg = config["gnss_vtec"]
    _level = str(config["logging"].get("level", "INFO")).upper()
    logging.getLogger().setLevel(getattr(logging, _level, logging.INFO))

    # Determine settings (CLI > Config > Default)
    # A serial device (CLI or [gnss_vtec] device) takes precedence over host/port.
    source = make_source(gnss_cfg, host=args.host, port=args.port, device=args.device)
    enabled = gnss_cfg.get("enabled", False)
    
    # If specific args are provided, assume user wants to run regardless of config 'enabled'
    # But if run as a service with no args, respect 'enabled'.
    if not (args.host or args.port or args.device or args.download_only):
        if not enabled:
            # Stay alive in idle so Type=notify is satisfied — exiting here
            # makes systemd flag Result=protocol (READY=1 never sent) and
            # Restart=always turns the disabled state into a tight respawn
            # loop.  Notify ready, then sleep; the watchdog kick keeps
            # systemd happy if WatchdogSec is set.
            logger.info("GNSS VTEC monitoring is disabled in config. Idle.")
            if SYSTEMD_AVAILABLE:
                systemd_daemon.notify('READY=1')
                systemd_daemon.notify('STATUS=GNSS VTEC disabled in config')
            while True:
                _sleep_petting_watchdog(3600)   # 60 s sleeps raced WatchdogSec=60

    # 1. Satellite biases.  Never downloaded here: a stalled server would hold the
    # service past systemd's start timeout and restart-loop every station.  The
    # BiasRefresher thread fetches them right after start (and every 6 h until it
    # succeeds); --download-only fetches them in the foreground.
    dcb_data = {}
    downloader = CDDISDownloader() if enabled or args.download_only else None
    bias_mirror = gnss_cfg.get("bias_mirror_url") or None
    if args.download_only:
        dcb_data = load_bias_data(downloader, bias_mirror)
        logger.info(f"Loaded {len(dcb_data)} bias entries.")

    if args.download_only:
        return 0

    # 2. Processing components (persist across reconnections)
    # The receiver's protocol: UBX (u-blox ZED-F9P: RAWX + NAV-SAT) or RTCM3
    # (e.g. Quectel LG290P: MSM7 + 1005, elevations from broadcast ephemeris).
    # `auto` decides from the first bytes; both parsers yield the same
    # (class, id, payload) triples, so everything below is shared.
    protocol = str(gnss_cfg.get("protocol", "auto")).lower()
    parser = None
    sniff = b""
    ephemeris = BroadcastEphemeris()
    brdc_fetcher = None
    parser_since = 0.0
    # The receiver DCB carries across restarts, per receiver (review 2026-12-23, E1).
    rx_dcb_path = Path(gnss_cfg.get("rx_dcb_file", "data/dcb/rx_dcb.json"))
    rx_source_id = source.describe()
    rx_dcb_start = load_rx_dcb(rx_dcb_path, rx_source_id)
    analyzer = GNSSTECAnalyzer(dcb_data, rx_dcb_meters=rx_dcb_start or 0.0,
                               rx_dcb_known=rx_dcb_start is not None)
    rx_dcb_saved = analyzer.rx_dcb_meters
    if rx_dcb_start is None:
        logger.warning(f"No saved receiver DCB for {rx_source_id}: VTEC carries the receiver "
                       "bias (dcb_corrected=False) until the first estimate, ~4 h after the "
                       "satellite biases load")
    else:
        logger.info(f"Receiver DCB at start: {rx_dcb_start:.3f} m (saved for {rx_source_id})")
    bias_refresher = (BiasRefresher(lambda: load_bias_data(downloader, bias_mirror), have=False,
                                    now=None, background=True) if enabled else None)

    # Startup self-test: catch physics regressions before entering main loop
    from hamsci_physics.gnss.gnss_tec import _MODULE_VERSION
    ok, details = GNSSTECAnalyzer.self_test()
    if ok:
        logger.info(f"GNSSTECAnalyzer self-test: {details}")
    else:
        logger.error(f"GNSSTECAnalyzer self-test: {details}")
        logger.error("Aborting — VTEC physics self-test failed. "
                     "Check for stale site-packages or code regression.")
        return 1
    logger.info(f"gnss_tec module version: {_MODULE_VERSION} "
                f"(source: {GNSSTECAnalyzer.__module__})")

    # Notify systemd we're ready
    if SYSTEMD_AVAILABLE:
        systemd_daemon.notify('READY=1')
        logger.info("Systemd watchdog enabled")
    
    # Open CSV if enabled
    csv_file = None
    if gnss_cfg.get("save_csv", False):
        csv_path = gnss_cfg.get("csv_path", "data/gnss_vtec.csv")
        try:
             # Ensure dir exists
            os.makedirs(os.path.dirname(os.path.abspath(csv_path)), exist_ok=True)
            csv_file = open(csv_path, "a", buffering=1) # Line buffered
        except Exception as e:
            logger.error(f"Failed to open CSV {csv_path}: {e}")
    
    # Initialize HDF5 writer for GNSS VTEC
    hdf5_writer = None
    logger.info(f"Checking HDF5 configuration: save_hdf5={gnss_cfg.get('save_hdf5', True)}")
    if gnss_cfg.get("save_hdf5", True):  # Default to True
        logger.info("Attempting to initialize HDF5 writer...")
        try:
            hdf5_path = gnss_cfg.get("hdf5_path", "data/gnss_vtec")
            logger.info(f"HDF5 output path: {hdf5_path}")
            output_dir = Path(hdf5_path)
            output_dir.mkdir(parents=True, exist_ok=True)
            logger.info(f"Created HDF5 output directory: {output_dir}")
            
            hdf5_writer = make_data_product_writer(
                output_dir=output_dir,
                product_level='L3',
                product_name='gnss_vtec',
                channel='GNSS',
                processing_version='1.0.0',
                storage_config=config['storage'],
            )
            logger.info(f"✓ HDF5 writer initialized successfully: {output_dir}")
        except ImportError as e:
            logger.error(f"Failed to import HDF5 writer: {e}")
        except Exception as e:
            logger.error(f"Failed to initialize HDF5 writer: {e}", exc_info=True)

    # Plausibility bounds for VTEC (TECU).  Nighttime minimum ~1, daytime
    # storm maximum ~300, but sustained values outside [0,150] indicate a
    # processing bug rather than real ionospheric conditions.
    # The minimum comes from vtec_floor(): with robust_mean doing the outlier work
    # on both sides, the gate catches only a broken pipeline (it used to cut at
    # -1 TECU and so lifted night averages: review 2026-12-23, E4).
    VTEC_PLAUSIBLE_MAX = 150.0
    CONSECUTIVE_REJECT_LIMIT = 300  # ~5 min at 1 Hz
    VTEC_LOG_INTERVAL_S = 60.0      # one INFO summary a minute; each epoch at DEBUG

    bytes_received = 0
    msg_count = 0
    last_log_time = time.time()
    last_data_time = time.time()
    consecutive_rejects = 0
    last_vtec_log = 0.0
    hdf5_write_buffer = []
    BATCH_FLUSH_INTERVAL = 60
    last_hdf5_flush = time.time()
    reconnect_delay = 5  # seconds, grows with backoff
    SILENCE_LIMIT_S = 60.0     # this much silence on a live socket => reconnect
    MAX_RECONNECT_DELAY = 120

    gps_epoch_unix = 315964800.0
    offset_window = deque(maxlen=600)

    # ── Outer reconnection loop ──
    # On socket errors we reconnect instead of crashing.
    # The UBX parser and TEC analyzer persist across reconnections.
    try:
      while True:
        # 3. Open the source (TCP connect or serial open + receiver config).
        # ⛔ Every blocking wait must end well inside WatchdogSec=60; see
        # hamsci_physics.gnss.gnss_source (AC0G-ND 2026-10-04).
        try:
            logger.info(f"Connecting to {source.describe()}...")
            source.open()
            logger.info("Connected!")
            reconnect_delay = 5  # reset backoff on success
            last_data_time = time.time()  # reset data watchdog on fresh connection
        except Exception as e:
            logger.warning(f"Connection failed: {e} — retrying in {reconnect_delay}s")
            if SYSTEMD_AVAILABLE:
                systemd_daemon.notify('WATCHDOG=1')
            _sleep_petting_watchdog(reconnect_delay)
            reconnect_delay = min(reconnect_delay * 2, MAX_RECONNECT_DELAY)
            continue

        # ── Inner data loop ──
        silent_s = 0.0
        try:
          while True:
            try:
                data = source.read()
            except OSError as e:     # reset socket, unplugged USB device
                logger.warning(f"Read failed: {e} — will reconnect")
                break
            if data is None:         # the wait ended with no data
                if SYSTEMD_AVAILABLE:
                    systemd_daemon.notify('WATCHDOG=1')
                silent_s += source.slice_s
                if silent_s >= SILENCE_LIMIT_S:
                    logger.warning(f"No data for {silent_s:.0f}s on an open source "
                                   "— receiver silent; will reconnect")
                    break  # break inner loop → reconnect
                continue
            silent_s = 0.0
            
            if not data:
                logger.warning("Socket closed by peer — will reconnect")
                break  # break inner loop → reconnect
            
            # Watchdog: Check if we've produced VTEC data recently
            # If no VTEC output for 5 minutes, something is wrong
            if time.time() - last_data_time > 300:
                logger.error("No VTEC data produced for 5 minutes — will reconnect")
                break  # break inner loop → reconnect
            
            bytes_received += len(data)

            if parser is None:
                sniff += data
                if protocol == "rtcm3" or (protocol == "auto" and looks_like_rtcm3(sniff)):
                    # The station's own position stands in until the receiver
                    # sends a plausible 1005/1006 (a rover sends zeros).
                    fallback = station_ecef(config, os.environ)
                    if fallback is None:
                        logger.warning("no station position in gnss-vtec.toml, config.toml "
                                       "or coordination.env: RTCM3 elevations wait for "
                                       "a surveyed 1005")
                    parser = RTCM3Adapter(ephemeris, fallback_ecef=fallback)
                    parser_since = time.time()
                    brdc_fetcher = BrdcFetcher(
                        gnss_cfg.get("ephemeris_dir", "data/brdc"), ephemeris,
                        url_template=gnss_cfg.get("ephemeris_url", DEFAULT_BRDC_URL))
                    brdc_fetcher.start()
                    logger.info("Receiver speaks RTCM3: observations from MSM/1004, "
                                "elevations from broadcast ephemeris + RTCM 1005")
                elif protocol == "ubx" or (protocol == "auto" and len(sniff) >= 4096):
                    parser = UBXParser()
                    logger.info("Receiver speaks UBX (RXM-RAWX + NAV-SAT)")
                else:
                    if SYSTEMD_AVAILABLE:
                        systemd_daemon.notify('WATCHDOG=1')
                    continue          # keep sniffing; nothing is lost
                data, sniff = sniff, b""
            
            # Log data reception rate every 10 seconds
            now = time.time()
            if now - last_log_time > 10:
                proto = "RTCM3" if isinstance(parser, RTCM3Adapter) else "UBX"
                logger.info(f"Receiving data: {bytes_received} bytes, "
                            f"{msg_count} {proto} epochs/messages processed")
                # Grace period: right after detection no frame has been decoded
                # yet, and an "empty" status there is noise, not a fault.
                if (isinstance(parser, RTCM3Adapter) and msg_count == 0
                        and now - parser_since > 30):
                    logger.warning(f"RTCM3 stream yields nothing usable: {parser.status()}")
                last_log_time = now
                bytes_received = 0
                msg_count = 0
                
                # Notify systemd watchdog
                if SYSTEMD_AVAILABLE:
                    systemd_daemon.notify('WATCHDOG=1')

                if bias_refresher is not None:
                    bias_refresher.maybe(analyzer, now)
                if abs(analyzer.rx_dcb_meters - rx_dcb_saved) > 1e-4:
                    try:
                        save_rx_dcb(rx_dcb_path, rx_source_id, analyzer.rx_dcb_meters)
                        rx_dcb_saved = analyzer.rx_dcb_meters
                    except OSError as e:
                        logger.warning(f"Could not save the receiver DCB: {e}")
            
            # Flush HDF5 buffer periodically (batch write reduces file bloat)
            if hdf5_write_buffer and hdf5_writer and now - last_hdf5_flush >= BATCH_FLUSH_INTERVAL:
                try:
                    hdf5_writer.write_measurements_batch(hdf5_write_buffer)
                    last_data_time = now
                    logger.debug(f"Flushed {len(hdf5_write_buffer)} VTEC measurements to HDF5")
                except Exception as e:
                    logger.error(f"Failed to flush HDF5 batch: {e}")
                hdf5_write_buffer = []
                last_hdf5_flush = now
                
            for msg_class, msg_id, payload in parser.process_data(data):
                msg_count += 1
                timestamp = time.time()
                
                logger.debug(f"UBX message: class=0x{msg_class:02x} id=0x{msg_id:02x} len={len(payload)}")
                
                if msg_class == 0x01 and msg_id == 0x35: # NAV-SAT
                    logger.debug(f"Processing NAV-SAT message ({len(payload)} bytes)")
                    analyzer.update_satellite_positions(payload, timestamp)
                    
                elif msg_class == 0x02 and msg_id == 0x15: # RXM-RAWX
                    logger.debug(f"Processing RXM-RAWX message ({len(payload)} bytes)")
                    results = analyzer.process_rawx(payload)

                    week = payload.get('week')
                    rcvTow = payload.get('rcvTow')
                    leapS = payload.get('leapS')
                    recStat = payload.get('recStat')
                    offset_s = None
                    offset_mean_s = None
                    offset_std_s = None
                    if week is not None and rcvTow is not None and leapS is not None:
                        gnss_cont_s = float(week) * 604800.0 + float(rcvTow)
                        unix_from_gnss_s = gps_epoch_unix + gnss_cont_s - float(leapS)
                        offset_s = float(timestamp) - unix_from_gnss_s
                        offset_window.append(offset_s)
                        if len(offset_window) >= 2:
                            offset_mean_s = sum(offset_window) / len(offset_window)
                            var = sum((x - offset_mean_s) ** 2 for x in offset_window) / (len(offset_window) - 1)
                            offset_std_s = math.sqrt(var)
                    
                    if results:
                        logger.debug(f"RAWX processed: {len(results)} satellites with VTEC")
                        avg_vtec, n_used = robust_mean(
                            [r['vtec_u'] for r in results.values() if r['elev'] > 20])
                        if n_used:
                            # One summary line a minute; every epoch at DEBUG.
                            if time.time() - last_vtec_log >= VTEC_LOG_INTERVAL_S:
                                logger.info(f"VTEC: {avg_vtec:.2f} TECU (Sats: {n_used})")
                                last_vtec_log = time.time()
                            else:
                                logger.debug(f"VTEC: {avg_vtec:.2f} TECU (Sats: {n_used})")

                            # ── Plausibility gate ──
                            calibrated = bool(analyzer.dcb_data) and analyzer.rx_dcb_calibrated
                            vtec_min = vtec_floor(calibrated)
                            if not (vtec_min <= avg_vtec <= VTEC_PLAUSIBLE_MAX):
                                consecutive_rejects += 1
                                if consecutive_rejects == 1 or consecutive_rejects % 60 == 0:
                                    logger.warning(
                                        f"VTEC plausibility rejection #{consecutive_rejects}: "
                                        f"{avg_vtec:.2f} TECU outside [{vtec_min}, {VTEC_PLAUSIBLE_MAX}]")
                                if consecutive_rejects >= CONSECUTIVE_REJECT_LIMIT:
                                    logger.error(
                                        f"{consecutive_rejects} consecutive implausible VTEC values "
                                        f"— exiting for restart (possible processing bug)")
                                    break
                                continue  # skip CSV + HDF5 write
                            consecutive_rejects = 0
                            
                            # Write to CSV
                            line = f"{timestamp},{week},{rcvTow},{avg_vtec:.2f},{n_used},{offset_s},{offset_mean_s},{offset_std_s}\n"
                            write_epoch_line(line, csv_file)
                            
                            # Update data watchdog on every valid VTEC
                            last_data_time = time.time()

                            # Buffer for batch HDF5 write
                            if hdf5_writer:
                                from datetime import datetime as dt, timezone as tz
                                measurement = {
                                    'timestamp_utc': dt.fromtimestamp(timestamp, tz.utc).isoformat().replace('+00:00', 'Z'),
                                    'unix_timestamp': timestamp,
                                    'gnss_week': week,
                                    'gnss_rcvTow_s': rcvTow,
                                    'gnss_leapS': leapS,
                                    'gnss_recStat': recStat,
                                    'unix_minus_gnss_s': offset_s,
                                    'unix_minus_gnss_mean_s': offset_mean_s,
                                    'unix_minus_gnss_std_s': offset_std_s,
                                    'vtec_tecu': avg_vtec,
                                    'n_satellites': n_used,
                                    'quality_flag': 'GOOD' if n_used >= 6 else 'MARGINAL' if n_used >= 4 else 'BAD',
                                    'processing_version': '2.0.0',
                                    'min_elevation_deg': 20.0,
                                    'dcb_corrected': calibrated
                                }
                                hdf5_write_buffer.append(measurement)
                        else:
                            logger.debug(f"No valid VTEC solutions (Low elevation or no lock). Total sats: {len(results)}")
                    else:
                        # Debug: show what's in the RAWX message
                        if payload and 'measurements' in payload:
                            num_meas = len(payload['measurements'])
                            
                            # Analyze signal types and satellite pairing
                            sig_types = {}
                            sat_signals = {}  # Track which signals each satellite has
                            for m in payload['measurements']:
                                gnss = m['gnssId']
                                sig = m['sigId']
                                sv = m['svId']
                                key = f"GNSS{gnss}_Sig{sig}"
                                sig_types[key] = sig_types.get(key, 0) + 1
                                
                                # Track GPS satellites
                                if gnss == 0:  # GPS only
                                    sat_key = f"G{sv:02d}"
                                    if sat_key not in sat_signals:
                                        sat_signals[sat_key] = set()
                                    sat_signals[sat_key].add(sig)
                            
                            # Count satellites with both L1 and L2
                            dual_freq_sats = [sat for sat, sigs in sat_signals.items() if 0 in sigs and (3 in sigs or 4 in sigs)]
                            
                            logger.debug(f"RAWX has {num_meas} measurements but no VTEC results (need L1+L2 on same sat)")
                            logger.debug(f"  Signal distribution: {sig_types}")
                            
                            # Check if we have any L2 signals (sigId 3 or 4 for GPS)
                            l1_count = sum(1 for m in payload['measurements'] if m['gnssId'] == 0 and m['sigId'] == 0)
                            l2_count = sum(1 for m in payload['measurements'] if m['gnssId'] == 0 and m['sigId'] in [3, 4])
                            logger.debug(f"  GPS: L1={l1_count}, L2={l2_count}, Dual-freq={len(dual_freq_sats)}")
                            logger.debug(f"  Dual-freq sats: {dual_freq_sats[:5]}")  # Show first 5
                            
                            if num_meas > 0:
                                # Show first few measurements
                                for i, m in enumerate(payload['measurements'][:3]):
                                    logger.debug(f"  Meas {i}: GNSS={m['gnssId']} SV={m['svId']} Sig={m['sigId']} CNO={m['cno']} Lock={m['locktime']}")
                        else:
                            logger.debug("RAWX processing returned no results")

          # end inner data loop
        finally:
            source.close()
            # Pet watchdog during reconnection gap
            if SYSTEMD_AVAILABLE:
                systemd_daemon.notify('WATCHDOG=1')
            logger.info(f"Reconnecting in {reconnect_delay}s...")
            _sleep_petting_watchdog(reconnect_delay)

      # end outer reconnection loop
    except KeyboardInterrupt:
        logger.info("Stopping...")
    finally:
        # Flush any remaining buffered measurements before exit
        if hdf5_write_buffer and hdf5_writer:
            try:
                hdf5_writer.write_measurements_batch(hdf5_write_buffer)
                logger.info(f"Final flush: {len(hdf5_write_buffer)} VTEC measurements to HDF5")
            except Exception as e:
                logger.error(f"Failed final HDF5 flush: {e}")
        source.close()
        if csv_file: csv_file.close()
        if hdf5_writer: hdf5_writer.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
