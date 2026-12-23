"""The 10-minute timing check: profile VTEC beside the global map."""

import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from hamsci_dsp.ionosphere.gim import GimValue
from hamsci_dsp.io.sqlite_writer import SqliteDataProductWriter
from hamsci_physics import contract, storage_expire
from hamsci_physics.iono_tec_check import IonoTecCheck, quality_flag

T = datetime(2026, 12, 23, 12, 0, 5, tzinfo=timezone.utc)
RX = ("AC0G-B4", 38.92, -92.13)


def dt(hms):
    h, m, s = map(int, hms.split(":"))
    return datetime(2026, 12, 23, h, m, s, tzinfo=timezone.utc)


def arrival(label, ref, vtec=20.0, top=1000.0, source="wamipe3d", feasible=True):
    return SimpleNamespace(
        mode=SimpleNamespace(label=label), is_feasible=feasible,
        profile_vtec_tecu=vtec, profile_top_km=top, profile_source=source,
        ref_lat=ref[0] if ref else None, ref_lon=ref[1] if ref else None)


class FakeModel:
    def __init__(self, arrivals):
        self.arrivals = arrivals
        self.ref_points = [(a.ref_lat, a.ref_lon) for a in arrivals]
        self.calls = []

    def predict(self, station, frequency_mhz, utc_time=None, modes=None):
        self.calls.append((station, frequency_mhz, utc_time))
        return SimpleNamespace(arrivals=self.arrivals)


class RaisingModel:
    def predict(self, *a, **k):
        raise RuntimeError("model down")


class FakeGim:
    def __init__(self, value=22.0, raises=False):
        self.calls = []
        self.value = value
        self.raises = raises

    def vtec(self, lat, lon, t):
        self.calls.append((lat, lon, t))
        if self.raises:
            raise RuntimeError("bad map")
        if self.value is None:
            return None
        return GimValue(vtec_tecu=self.value, sigma_tecu=2.0,
                        product="COD0OPSP0D", kind="final", map_epoch=t,
                        age_h=1.5, file=Path("x"))


class ListWriter:
    def __init__(self):
        self.rows = []

    def write_measurement(self, r):
        self.rows.append(r)

    def write_measurements_batch(self, rows):
        self.rows.extend(rows)


@pytest.fixture
def two_modes():
    return FakeModel([arrival("1F2", (40.0, -100.0)),
                      arrival("2F2", (45.0, -110.0), vtec=30.0)])


def make(model, gim, chans=(("WWV", 10.0),), writer=None):
    return IonoTecCheck(*RX, lambda: list(chans), model, gim,
                        writer=writer if writer is not None else ListWriter())


def test_one_row_per_mode_with_map(two_modes):
    gim = FakeGim()
    rows = make(two_modes, gim).rows(T)
    assert len(rows) == 2
    r = rows[0]
    assert r["profile_source"] == "wamipe3d" and r["gim_product"] == "COD0OPSP0D"
    assert (r["ref_lat"], r["ref_lon"]) == two_modes.ref_points[0]
    assert gim.calls[0][:2] == two_modes.ref_points[0]
    assert gim.calls[0][2] == T
    assert r["receiver"] == "AC0G-B4" and r["transmitter"] == "WWV"
    assert r["frequency_mhz"] == 10.0 and r["mode"] == "1F2"
    assert r["gim_vtec_tecu"] == 22.0 and r["gim_sigma_tecu"] == 2.0
    assert r["gim_age_h"] == 1.5 and r["profile_vtec_tecu"] == 20.0


def test_no_map_null_fields(two_modes):
    r = make(two_modes, None).rows(T)[0]
    assert r["gim_vtec_tecu"] is None and r["gim_product"] is None
    assert r["gim_sigma_tecu"] is None and r["gim_age_h"] is None
    assert quality_flag(r) == "MARGINAL"


def test_map_returns_none_null_fields(two_modes):
    r = make(two_modes, FakeGim(value=None)).rows(T)[0]
    assert r["gim_vtec_tecu"] is None and r["gim_product"] is None


def test_due_once_per_ten_minutes(two_modes):
    c = make(two_modes, FakeGim())
    assert c.due(dt("12:00:05"))              # the first call is due
    assert c.run_once(dt("12:00:05")) == 2
    assert not c.due(dt("12:00:06"))
    assert not c.due(dt("12:09:59"))
    assert c.due(dt("12:10:00"))


def test_model_failure_does_not_raise():
    c = make(RaisingModel(), FakeGim())
    assert c.run_once(T) == 0
    assert not c.due(T)                        # the bucket still counts as run


def test_one_channel_failing_skips_only_that_channel(two_modes):
    class Mixed(FakeModel):
        def predict(self, station, f, utc_time=None, modes=None):
            if station == "BAD":
                raise RuntimeError("x")
            return super().predict(station, f, utc_time)
    c = make(Mixed(two_modes.arrivals), FakeGim(),
             chans=(("BAD", 5.0), ("WWV", 10.0)))
    assert len(c.rows(T)) == 2


def test_map_exception_skips_that_channel(two_modes):
    assert make(two_modes, FakeGim(raises=True)).rows(T) == []
    assert make(two_modes, FakeGim(raises=True)).run_once(T) == 0


def test_channels_callable_failure_does_not_raise(two_modes):
    def boom():
        raise RuntimeError("no channels")
    c = IonoTecCheck(*RX, boom, two_modes, None, writer=ListWriter())
    assert c.run_once(T) == 0


def test_nan_and_inf_screened_to_none():
    m = FakeModel([arrival("1F2", (40.0, -100.0), vtec=float("nan"),
                           top=float("inf")),
                   arrival("2F2", (45.0, -110.0))])
    r0, r1 = make(m, FakeGim(value=float("nan"))).rows(T)
    for r in (r0, r1):
        for v in r.values():
            assert not (isinstance(v, float) and not math.isfinite(v))
    assert r0["profile_vtec_tecu"] is None and r0["profile_top_km"] is None
    assert r1["gim_vtec_tecu"] is None


def test_quality_rule_all_four_cases():
    good = {"profile_vtec_tecu": 20.0, "gim_vtec_tecu": 22.0}
    assert quality_flag(good) == "GOOD"
    assert quality_flag({"profile_vtec_tecu": 20.0, "gim_vtec_tecu": None}) == "MARGINAL"
    assert quality_flag({"profile_vtec_tecu": None, "gim_vtec_tecu": 22.0}) == "BAD"
    # Neither profile nor map: nothing to compare, so BAD (rule from Task 6's gap).
    assert quality_flag({"profile_vtec_tecu": None, "gim_vtec_tecu": None}) == "BAD"
    assert quality_flag({"profile_vtec_tecu": float("nan"), "gim_vtec_tecu": 1.0}) == "BAD"


def test_infeasible_mode_gets_no_row():
    m = FakeModel([arrival("1F2", (40.0, -100.0)),
                   arrival("3F2", None, vtec=None, top=None, source=None,
                           feasible=False)])
    rows = make(m, FakeGim()).rows(T)
    assert [r["mode"] for r in rows] == ["1F2"]


def test_feasible_mode_without_reflection_point_skipped():
    m = FakeModel([arrival("1F2", None)])
    assert make(m, FakeGim()).rows(T) == []


def test_naive_now_is_treated_as_utc(two_modes):
    gim = FakeGim()
    make(two_modes, gim).rows(T.replace(tzinfo=None))
    assert gim.calls[0][2].tzinfo is not None


def test_run_once_writes_rows(two_modes):
    w = ListWriter()
    assert make(two_modes, FakeGim(), writer=w).run_once(T) == 2
    assert len(w.rows) == 2
    # timestamp is the start of the 10-minute window
    assert w.rows[0]["timestamp_utc"].startswith("2026-12-23T12:00:00")


def test_writer_failure_does_not_raise(two_modes):
    class Bad(ListWriter):
        def write_measurements_batch(self, rows):
            raise RuntimeError("disk")
        def write_measurement(self, r):
            raise RuntimeError("disk")
    assert make(two_modes, FakeGim(), writer=Bad()).run_once(T) == 0


def test_writes_through_real_writer(tmp_path, two_modes):
    db = tmp_path / "t.db"
    w = SqliteDataProductWriter(output_dir=tmp_path, product_level="L2",
                                product_name="iono_tec_check",
                                channel="AGGREGATED", db_path=db)
    assert w.table == "L2_iono_tec_check"
    c = make(two_modes, FakeGim(), writer=w)
    assert c.run_once(T) == 2
    w.close()
    con = sqlite3.connect(db)
    rows = con.execute(
        "SELECT transmitter, mode, ref_lat, profile_vtec_tecu, gim_vtec_tecu,"
        " gim_product FROM L2_iono_tec_check ORDER BY mode").fetchall()
    assert rows == [("WWV", "1F2", 40.0, 20.0, 22.0, "COD0OPSP0D"),
                    ("WWV", "2F2", 45.0, 30.0, 22.0, "COD0OPSP0D")]


def test_real_writer_accepts_null_fields(tmp_path, two_modes):
    db = tmp_path / "t.db"
    w = SqliteDataProductWriter(output_dir=tmp_path, product_level="L2",
                                product_name="iono_tec_check",
                                channel="AGGREGATED", db_path=db)
    assert make(two_modes, None, writer=w).run_once(T) == 2
    w.close()
    n = sqlite3.connect(db).execute(
        "SELECT count(*) FROM L2_iono_tec_check WHERE gim_vtec_tecu IS NULL"
    ).fetchone()[0]
    assert n == 2


def test_retention_registered(tmp_path, monkeypatch):
    monkeypatch.setattr(contract, "GNSS_VTEC_TOML", tmp_path / "none.toml")
    assert storage_expire.DAYS["L2_iono_tec_check"] == 30
    assert "L2_iono_tec_check" in storage_expire.OWN_TABLES
    sinks = contract._data_sinks({}, Path("/var/lib/timestd"))
    [s] = [s for s in sinks if s["target"] == "timestd.L2_iono_tec_check"]
    assert s["retention_days"] == 30 and s["expires"] is True
    assert s["mb_per_day"] == 1


# ---- wiring in the fusion service (no real model, no network) -------------

def _service(tmp_path):
    from hamsci_physics.physics_fusion_service import PhysicsFusionService
    return PhysicsFusionService(
        data_root=tmp_path, output_dir=tmp_path / "out",
        receiver_lat=RX[1], receiver_lon=RX[2], receiver_id="AC0G-B4",
        storage_config={"sqlite_path": str(tmp_path / "t.db"),
                        "read_sqlite": True},
        gim_dir=tmp_path / "absent")


@pytest.fixture
def fakes(monkeypatch):
    import hamsci_dsp.ionosphere.data_service as ds
    import hamsci_dsp.propagation.model as pm
    started = []

    class FakeIono:
        @classmethod
        def get_instance(cls, *a, **k):
            return cls()
        def start(self):
            started.append(1)

    class Model(FakeModel):
        def __init__(self, lat, lon, enable_realtime=True, **k):
            super().__init__([arrival("1F2", (40.0, -100.0))])
    monkeypatch.setattr(ds, "IonoDataService", FakeIono)
    monkeypatch.setattr(pm, "HFPropagationModel", Model)
    return started


def test_service_runs_check_once_per_bucket(tmp_path, fakes):
    svc = _service(tmp_path)
    svc._heard_channels = [("WWV", 10.0)]
    assert svc._run_tec_check(T) == 1
    assert svc._run_tec_check(T.replace(minute=5)) == 0       # same bucket
    assert svc._run_tec_check(T.replace(minute=10)) == 1
    assert fakes == []                                        # never started
    n = sqlite3.connect(tmp_path / "t.db").execute(
        "SELECT count(*), min(receiver) FROM L2_iono_tec_check").fetchone()
    assert n == (2, "AC0G-B4")


def test_service_waits_for_heard_channels(tmp_path, fakes):
    svc = _service(tmp_path)
    assert svc._run_tec_check(T) == 0 and svc._tec_check is None


def test_build_tec_check_does_not_start_iono_service(tmp_path, fakes):
    """Timing processes never start the library singleton; neither may we."""
    svc = _service(tmp_path)
    svc._build_tec_check()
    assert fakes == []


def test_service_check_never_raises_when_build_fails(tmp_path, monkeypatch, fakes):
    import hamsci_dsp.propagation.model as pm

    def boom(*a, **k):
        raise RuntimeError("model init")
    monkeypatch.setattr(pm, "HFPropagationModel", boom)
    svc = _service(tmp_path)
    svc._heard_channels = [("WWV", 10.0)]
    assert svc._run_tec_check(T) == 0


def test_build_failure_retries_hourly_not_forever(tmp_path, monkeypatch, fakes):
    import hamsci_dsp.propagation.model as pm
    from hamsci_physics.physics_fusion_service import PhysicsFusionService
    now = [1000.0]
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise RuntimeError("model init")
    monkeypatch.setattr(pm, "HFPropagationModel", boom)
    svc = PhysicsFusionService(
        data_root=tmp_path, output_dir=tmp_path / "out",
        receiver_lat=RX[1], receiver_lon=RX[2], receiver_id="AC0G-B4",
        storage_config={"sqlite_path": str(tmp_path / "t.db")},
        gim_dir=tmp_path / "absent", clock=lambda: now[0])
    svc._heard_channels = [("WWV", 10.0)]
    assert svc._run_tec_check(T) == 0 and len(calls) == 1
    now[0] += 1800
    svc._run_tec_check(T)
    assert len(calls) == 1                          # still inside the hour
    now[0] += 1900
    svc._run_tec_check(T)
    assert len(calls) == 2                          # retried after an hour


def test_run_once_reports_progress_per_channel():
    ticks = []
    chk = IonoTecCheck("RX", RX[1], RX[2],
                       lambda: [("WWV", 10.0), ("WWV", 15.0)],
                       FakeModel([arrival("1F2", (40.0, -100.0))]), None,
                       ListWriter())
    chk.run_once(T, on_progress=lambda: ticks.append(1))
    assert len(ticks) == 2


def test_service_pets_watchdog_during_check(tmp_path, fakes):
    svc = _service(tmp_path)
    svc._heard_channels = [("WWV", 10.0), ("WWV", 15.0)]
    pets = []
    svc._pet_watchdog = lambda: pets.append(1)
    assert svc._run_tec_check(T) == 2
    assert len(pets) == 2


def test_no_coordinates_disables_gim_and_check(tmp_path, fakes):
    from hamsci_physics.physics_fusion_service import PhysicsFusionService
    gim = tmp_path / "ionex"
    gim.mkdir()
    svc = PhysicsFusionService(
        data_root=tmp_path, output_dir=tmp_path / "out",
        storage_config={"sqlite_path": str(tmp_path / "t.db")}, gim_dir=gim)
    assert svc.gim_store is None
    svc._heard_channels = [("WWV", 10.0)]
    assert svc._run_tec_check(T) == 0 and svc._tec_check is None


def test_explicit_coordinates_keep_gim_and_check(tmp_path, fakes):
    from hamsci_physics.physics_fusion_service import PhysicsFusionService
    gim = tmp_path / "ionex"
    gim.mkdir()
    svc = PhysicsFusionService(
        data_root=tmp_path, output_dir=tmp_path / "out",
        receiver_lat=RX[1], receiver_lon=RX[2],
        storage_config={"sqlite_path": str(tmp_path / "t.db")}, gim_dir=gim)
    assert svc.gim_store is not None and not svc._tec_check_unavailable


def test_load_receiver_coords_from_grid_square(tmp_path):
    from hamsci_physics.physics_fusion_service import _load_receiver_coords
    cfg = tmp_path / "c.toml"
    cfg.write_text('[station]\ncallsign = "X"\ngrid_square = "EM38ww"\n')
    lat, lon = _load_receiver_coords(str(cfg))
    from hamsci_dsp.geometry import grid_to_latlon
    assert (lat, lon) == grid_to_latlon("EM38ww") == (38.9375, -92.125)
    assert abs(lat - 38.94) < 0.1 and abs(lon + 92.13) < 0.1


def test_load_receiver_coords_explicit_wins_over_grid(tmp_path):
    from hamsci_physics.physics_fusion_service import _load_receiver_coords
    cfg = tmp_path / "c.toml"
    cfg.write_text('[station]\nlatitude = 10.5\nlongitude = 20.5\n'
                   'grid_square = "EM38ww"\n')
    assert _load_receiver_coords(str(cfg)) == (10.5, 20.5)


def test_load_receiver_coords_none_without_either(tmp_path):
    from hamsci_physics.physics_fusion_service import _load_receiver_coords
    cfg = tmp_path / "c.toml"
    cfg.write_text('[station]\ncallsign = "X"\n')
    assert _load_receiver_coords(str(cfg)) == (None, None)


def test_service_runs_without_gim_module(tmp_path, monkeypatch):
    import importlib
    import sys
    import hamsci_physics.physics_fusion_service as pfs
    monkeypatch.setitem(sys.modules, "hamsci_dsp.ionosphere.gim", None)
    try:
        mod = importlib.reload(pfs)
        assert mod.GimStore is None
        svc = mod.PhysicsFusionService(
            data_root=tmp_path, output_dir=tmp_path / "out",
            receiver_lat=RX[1], receiver_lon=RX[2],
            storage_config={"sqlite_path": str(tmp_path / "t.db")},
            gim_dir=tmp_path)
        assert svc.gim_store is None
        svc._heard_channels = [("WWV", 10.0)]
        assert svc._run_tec_check(T) == 0
    finally:
        monkeypatch.undo()
        importlib.reload(pfs)
