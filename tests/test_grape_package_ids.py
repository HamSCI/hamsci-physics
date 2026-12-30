"""The GRAPE package carries the PSWS ids the configuration gives."""
import sys

import digital_rf
import numpy as np
import pytest

from hamsci_physics import cli
from hamsci_physics.grape.decimated_buffer import DecimatedBuffer, SAMPLES_PER_MINUTE

DAY = "20260904"
T0 = 1_788_480_000.0      # 2026-09-04T00:00:00Z


def _package(tmp_path, monkeypatch, config):
    DecimatedBuffer(tmp_path, "SHARED 5000").write_minute(
        minute_utc=T0, decimated_iq=np.ones(SAMPLES_PER_MINUTE, np.complex64),
        filter_edge=False)
    cfg = tmp_path / "config.toml"
    cfg.write_text(config)
    monkeypatch.setattr(sys, "argv", [
        "hamsci-physics", "grape", "package", "--data-root", str(tmp_path), "--date", DAY,
        "--callsign", "N0CALL", "--grid", "EM38", "--config", str(cfg)])
    try:
        cli.main()
    except SystemExit as e:
        assert not e.code
    (obs,) = (tmp_path / "upload" / DAY).glob("*/*/OBS*")
    r = digital_rf.DigitalRFReader(str(obs))
    md = digital_rf.DigitalMetadataReader(str(obs / "ch0" / "metadata"))
    (rec,) = md.read_latest().values()
    return (obs.parent.name, rec["uuid_str"],
            r.get_properties("ch0", r.get_bounds("ch0")[0])["uuid_str"])


@pytest.mark.parametrize("key", ["psws_station_id", "id"])
def test_configured_ids_reach_the_package(tmp_path, monkeypatch, key):
    got = _package(tmp_path, monkeypatch,
                   f'[station]\n{key} = "S000484"\ninstrument_id = "404"\n')
    assert got == ("GRAPE@S000484_404", "S000484", "S000484")


def test_without_ids_the_fallback_stays(tmp_path, monkeypatch):
    assert _package(tmp_path, monkeypatch, "[station]\n")[0] == "GRAPE@N0CALL_1_1"


def test_the_nightly_run_takes_the_same_ids():
    s = cli._package_station({"station": {"psws_station_id": "S000484", "instrument_id": "404"}},
                             "N0CALL", "EM38")
    assert (s.psws_station_id, s.psws_instrument_id) == ("S000484", "404")
