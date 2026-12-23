"""Per-path dTEC anchor: calibrated GNSS, then the global map, then group delay."""

import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest

from hamsci_dsp.ionosphere.gim import GimValue
from hamsci_dsp.io.sqlite_writer import SqliteDataProductWriter
from hamsci_dsp.propagation.tec_estimator import TECResult
from hamsci_physics import physics_fusion_service as pfs
from hamsci_physics.physics_fusion_service import (
    PhysicsFusionService, TRANSMITTER_COORDS,
)

RX = (38.92, -92.13)
T = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
MINUTE = int(T.timestamp())


def gimv(vtec, product="COD0OPSP0D", sigma=2.0, age=None):
    return GimValue(vtec_tecu=vtec, sigma_tecu=sigma, product=product,
                    kind="final", map_epoch=T, age_h=age, file=Path("x"))


def gd(tec, conf=0.8, unc=3.0):
    return TECResult(
        station="WWV", timestamp=float(MINUTE), tec_electrons_m2=tec * 1e16,
        tec_u=tec, t_vacuum_error_ms=0.0, group_delay_ms={10.0: 1.0},
        confidence=conf, tec_uncertainty_tecu=unc, residuals_ms=0.0,
        n_frequencies=3,
    )


def make_service(tmp_path, gim_dir=None):
    kwargs = {} if gim_dir is None else {"gim_dir": gim_dir}
    return PhysicsFusionService(
        data_root=tmp_path, output_dir=tmp_path / "out",
        receiver_lat=RX[0], receiver_lon=RX[1],
        storage_config={"sqlite_path": str(tmp_path / "t.db"),
                        "read_sqlite": True},
        **kwargs,
    )


@pytest.fixture
def svc(tmp_path):
    return make_service(tmp_path, gim_dir=tmp_path / "absent")


def test_calibrated_gnss_wins(svc):
    got = svc._choose_anchor("WWV", (12.0, True), gimv(20.0), None)
    assert got[:2] == (12.0, "ANCHORED_GNSS")
    assert got[2] == 1.0 and got[3] is None and got[4] is None


def test_uncalibrated_gnss_gives_way_to_map(svc):
    got = svc._choose_anchor(
        "WWV", (30.0, False), gimv(20.0, "COD0OPSP0D", 5.0, 3.0), None)
    assert got == (20.0, "ANCHORED_GIM", 5.0, "COD0OPSP0D", 3.0)


def test_no_gnss_no_map_uses_group_delay(svc):
    tec, status, sigma, product, age = svc._choose_anchor(
        "WWV", None, None, gd(15.0, conf=0.8, unc=3.0))
    assert (tec, status, sigma, product, age) == (
        15.0, "ANCHORED_GROUP_DELAY", 3.0, None, None)


def test_missing_gim_dir_falls_through(svc):
    assert svc.gim_store is not None
    assert svc.gim_store.vtec(40, -90, T) is None
    got = svc._choose_anchor("WWV", None, svc.gim_store.vtec(40, -90, T), None)
    assert got[1] == "NO_ANCHOR"
    assert got[0] is None and got[2] is None


def _spherical_midpoint(lat1, lon1, lat2, lon2):
    def vec(la, lo):
        la, lo = math.radians(la), math.radians(lo)
        return np.array([math.cos(la) * math.cos(lo),
                         math.cos(la) * math.sin(lo), math.sin(la)])
    m = vec(lat1, lon1) + vec(lat2, lon2)
    m /= np.linalg.norm(m)
    return math.degrees(math.asin(m[2])), math.degrees(math.atan2(m[1], m[0]))


def _tick_records(station, freq, n=40):
    t0 = MINUTE + 5
    return [{
        "station": station, "frequency_mhz": freq,
        "utc_epoch": float(t0 + i),
        "carrier_phase_rad": 0.5 + 0.01 * i, "snr_db": 20.0,
    } for i in range(n)]


def _run_minute(svc, monkeypatch, station, freq, gnss=None, tec_estimates=None):
    monkeypatch.setattr(svc, "_read_tick_phase_minute",
                        lambda m: {"CH": _tick_records(station, freq)})
    monkeypatch.setattr(svc, "_read_gnss_vtec", lambda e: gnss)
    monkeypatch.setattr(svc, "_compute_differential_dtec_pairs",
                        lambda *a, **k: None)
    svc._process_carrier_dtec(MINUTE, tec_estimates or {})


def test_map_read_at_path_midpoint(tmp_path, monkeypatch):
    svc = make_service(tmp_path, gim_dir=tmp_path / "absent")
    calls = []

    def spy(lat, lon, t):
        calls.append((lat, lon, t))
        return gimv(20.0)
    monkeypatch.setattr(svc.gim_store, "vtec", spy)
    _run_minute(svc, monkeypatch, "CHU", 7.85)
    assert calls, "GimStore.vtec was never consulted"
    lat, lon, t = calls[0]
    # hamsci_dsp.geometry.midpoint is the WGS-84 geodesic midpoint; it agrees
    # with the spherical vector mean to well under a map cell (2.5 deg).
    expect = _spherical_midpoint(*RX, *TRANSMITTER_COORDS["CHU"])
    assert (lat, lon) == pytest.approx(expect, abs=0.3)
    assert t == T and t.tzinfo is not None


def test_unknown_transmitter_gets_no_map_lookup(tmp_path, monkeypatch):
    svc = make_service(tmp_path, gim_dir=tmp_path / "absent")
    calls = []
    monkeypatch.setattr(svc.gim_store, "vtec",
                        lambda *a: calls.append(a) or gimv(20.0))
    _run_minute(svc, monkeypatch, "NOSUCH", 10.0)
    assert calls == []


def _dtec_rows(tmp_path):
    con = sqlite3.connect(tmp_path / "t.db")
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute("SELECT * FROM L3_dtec")]
    finally:
        con.close()


def test_dtec_record_carries_anchor_columns(tmp_path, monkeypatch):
    svc = make_service(tmp_path, gim_dir=tmp_path / "absent")
    monkeypatch.setattr(
        svc.gim_store, "vtec",
        lambda lat, lon, t: gimv(20.0, "COD0OPSP0D", 5.0, 3.0))
    _run_minute(svc, monkeypatch, "CHU", 7.85)
    rows = _dtec_rows(tmp_path)
    assert len(rows) == 1
    r = rows[0]
    assert r["anchor_status"] == "ANCHORED_GIM"
    assert r["is_anchored"]
    assert r["anchor_tec_tecu"] == pytest.approx(20.0)
    assert r["anchor_product"] == "COD0OPSP0D"
    assert r["anchor_age_h"] == pytest.approx(3.0)
    assert r["anchor_sigma_tecu"] == pytest.approx(5.0)


def test_old_gnss_table_without_dcb_corrected(tmp_path):
    svc = make_service(tmp_path)
    ts = float(MINUTE + 30)
    writer = SqliteDataProductWriter(
        output_dir=tmp_path / "gv", product_level="L3",
        product_name="gnss_vtec", channel="GNSS", db_path=tmp_path / "t.db")
    writer.write_measurement({
        "timestamp_utc": T.isoformat().replace("+00:00", "Z"),
        "unix_timestamp": ts, "vtec_tecu": 18.0, "quality_flag": "GOOD",
        "n_satellites": 9, "processing_version": "t", "min_elevation_deg": 15.0,
        "dcb_corrected": True,
    })
    # Make the table look old: drop the column.
    writer.close()
    con = sqlite3.connect(tmp_path / "t.db")
    con.execute("ALTER TABLE L3_gnss_vtec DROP COLUMN dcb_corrected")
    con.commit()
    con.close()
    svc.gnss_vtec_dir = tmp_path / "gv"
    assert svc._read_gnss_vtec(ts) == (18.0, False)


def test_ipp_measurements_unchanged(tmp_path):
    svc = make_service(tmp_path)
    ests = {("WWV", "1F2"): gd(20.0, conf=0.9),
            ("CHU", "1F2"): gd(20.0, conf=0.9),
            ("BPM", "1F2"): gd(20.0, conf=0.9)}
    out = svc._build_ipp_measurements(MINUTE, ests)
    assert {m.station for m in out} == {"WWV", "BPM"}  # CHU stays excluded
    assert len(out) == 2
