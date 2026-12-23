"""Timing check: the profile's VTEC beside the global ionosphere map's VTEC.

Every 10 minutes, for each (transmitter, frequency) the station hears, this
asks the propagation model for its feasible modes.  Each mode carries the
VTEC of the electron-density profile that set its ionospheric delay, and the
point where the ray first meets the ionosphere.  The check reads the global
map at that point and writes one row per mode.

Nothing here changes a delay.  The check runs in the physics fusion service,
outside the hf-timestd timing processes, and those processes never load a
map or write a row of this product.  A later analysis step reads the rows.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


def _finite(value: Any) -> Optional[float]:
    """The value as a float, or None when absent or not finite."""
    if value is None:
        return None
    try:
        x = float(value)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def quality_flag(row: Dict[str, Any]) -> str:
    """GOOD: profile and map both present.  MARGINAL: profile, no map.

    BAD: no usable profile.  That includes the row with neither profile nor
    map: nothing remains to compare, and the schema's BAD ("Profile VTEC
    unusable") covers it.  The schema has no quality column, so the flag is
    derived, not stored.
    """
    if _finite(row.get("profile_vtec_tecu")) is None:
        return "BAD"
    if _finite(row.get("gim_vtec_tecu")) is None:
        return "MARGINAL"
    return "GOOD"


def _utc(t: datetime) -> datetime:
    if t.tzinfo is None:
        return t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc)


class IonoTecCheck:
    PERIOD_S = 600

    def __init__(self, receiver: str, receiver_lat: float, receiver_lon: float,
                 channels: Callable[[], List[Tuple[str, float]]],
                 model, gim, writer):
        self.receiver = receiver
        self.receiver_lat = receiver_lat
        self.receiver_lon = receiver_lon
        self._channels = channels
        self.model = model
        self.gim = gim
        self.writer = writer
        self._last_bucket: Optional[int] = None

    def _bucket(self, now: datetime) -> int:
        return int(_utc(now).timestamp() // self.PERIOD_S)

    def due(self, now: datetime) -> bool:
        """True when ``now`` falls in a 10-minute bucket not yet run."""
        return self._last_bucket is None or self._bucket(now) != self._last_bucket

    def rows(self, now: datetime,
             on_progress: Optional[Callable[[], None]] = None) -> List[dict]:
        """One row per feasible mode of each channel; failures skip a channel.

        ``on_progress`` runs after each channel (the service pets its
        systemd watchdog through it).
        """
        now = _utc(now)
        stamp = datetime.fromtimestamp(
            self._bucket(now) * self.PERIOD_S, tz=timezone.utc
        ).isoformat().replace("+00:00", "Z")
        out: List[dict] = []
        for tx, mhz in self._channels():
            try:
                out.extend(self._channel_rows(stamp, now, tx, float(mhz)))
            except Exception as exc:
                logger.warning(f"tec check: skipped {tx} {mhz} MHz: {exc}")
            if on_progress is not None:
                try:
                    on_progress()
                except Exception:
                    pass
        return out

    def _channel_rows(self, stamp: str, now: datetime,
                      tx: str, mhz: float) -> List[dict]:
        pred = self.model.predict(tx, mhz, now)
        rows = []
        for arr in pred.arrivals:
            if not arr.is_feasible:
                continue                      # R2: feasible modes only
            lat, lon = _finite(arr.ref_lat), _finite(arr.ref_lon)
            if lat is None or lon is None:
                continue                      # required fields; nothing to write
            row: Dict[str, Any] = {
                "timestamp_utc": stamp,
                "receiver": self.receiver,
                "transmitter": tx,
                "frequency_mhz": mhz,
                "mode": arr.mode.label,
                "ref_lat": lat,
                "ref_lon": lon,
                "profile_source": arr.profile_source,
                "profile_vtec_tecu": _finite(arr.profile_vtec_tecu),
                "profile_top_km": _finite(arr.profile_top_km),
                "gim_vtec_tecu": None, "gim_sigma_tecu": None,
                "gim_product": None, "gim_age_h": None,
            }
            val = self.gim.vtec(lat, lon, now) if self.gim is not None else None
            v = _finite(val.vtec_tecu) if val is not None else None
            if v is not None:
                row["gim_vtec_tecu"] = v
                row["gim_sigma_tecu"] = _finite(val.sigma_tecu)
                row["gim_product"] = val.product
                row["gim_age_h"] = _finite(val.age_h)
            rows.append(row)
        return rows

    def run_once(self, now: datetime,
                 on_progress: Optional[Callable[[], None]] = None) -> int:
        """Write this bucket's rows.  Returns the count; never raises."""
        try:
            self._last_bucket = self._bucket(now)   # mark first: no retry storm
            rows = self.rows(now, on_progress)
            if not rows:
                return 0
            flags: Dict[str, int] = {}
            for r in rows:
                f = quality_flag(r)
                flags[f] = flags.get(f, 0) + 1
            self.writer.write_measurements_batch(rows)
            logger.info(f"tec check: wrote {len(rows)} rows {flags}")
            return len(rows)
        except Exception as exc:
            logger.warning(f"tec check failed: {exc}")
            return 0
