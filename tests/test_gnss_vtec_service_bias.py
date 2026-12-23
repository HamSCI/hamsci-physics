"""vtec_service: symmetric outlier gate, saved receiver bias, bias-file retry (review 2026-12-23).

E4: the average dropped only low values (negative satellites in gnss_tec, epochs under
-1 TECU here), which lifted night VTEC.  E1: the receiver bias was guessed again at every
restart.  E2: one failed bias download at start left every satellite bias at 0 until the
next restart."""
import json

import pytest

from hamsci_physics.gnss import vtec_service as vs


# ------------------------------------------------------------ robust mean


def test_plain_values_average_plainly():
    assert vs.robust_mean([9.0, 10.0, 11.0, 10.5]) == (pytest.approx(10.125), 4)


def test_outliers_on_both_sides_are_dropped():
    mean, n = vs.robust_mean([10.0, 10.4, 9.8, 10.2, 9.9, 40.0, -20.0])
    assert n == 5 and mean == pytest.approx(10.06)


def test_a_low_value_within_the_spread_is_kept():
    """Night VTEC near zero: a slightly negative satellite is noise, not an outlier."""
    mean, n = vs.robust_mean([1.0, 2.0, -0.5, 1.5])
    assert n == 4 and mean == pytest.approx(1.0)


def test_empty_is_none():
    assert vs.robust_mean([]) == (None, 0)


# ------------------------------------------------------------ saved receiver bias


def test_receiver_bias_round_trips(tmp_path):
    p = tmp_path / 'rx_dcb.json'
    vs.save_rx_dcb(p, 'tcp:gnss:2101', -0.84)
    assert vs.load_rx_dcb(p, 'tcp:gnss:2101') == pytest.approx(-0.84)


def test_receiver_bias_of_another_receiver_is_not_used(tmp_path):
    p = tmp_path / 'rx_dcb.json'
    vs.save_rx_dcb(p, 'serial:/dev/ttyACM0', 1.2)
    assert vs.load_rx_dcb(p, 'tcp:gnss:2101') is None


def test_missing_or_corrupt_file_reads_none(tmp_path):
    assert vs.load_rx_dcb(tmp_path / 'none.json', 'x') is None
    (tmp_path / 'bad.json').write_text('{')
    assert vs.load_rx_dcb(tmp_path / 'bad.json', 'x') is None


def test_save_keeps_other_receivers(tmp_path):
    p = tmp_path / 'rx_dcb.json'
    vs.save_rx_dcb(p, 'a', 1.0)
    vs.save_rx_dcb(p, 'b', 2.0)
    assert set(json.loads(p.read_text())) == {'a', 'b'}


# ------------------------------------------------------------ bias-file retry


class _An:
    def __init__(self):
        self.got = None

    def set_dcb_data(self, d):
        self.got = d


def test_bias_retry_while_missing_then_daily():
    calls = []

    def load():
        calls.append(1)
        return {} if len(calls) < 2 else {('G01', 'C1C', 'C2L'): 0.3}
    an = _An()
    r = vs.BiasRefresher(load, have=False, now=0.0, retry_s=6 * 3600, refresh_s=24 * 3600)
    r.maybe(an, now=3600)                 # too soon
    assert calls == []
    r.maybe(an, now=6 * 3600)             # retry: still nothing
    assert len(calls) == 1 and an.got is None
    r.maybe(an, now=12 * 3600)            # retry: loaded
    assert len(calls) == 2 and an.got == {('G01', 'C1C', 'C2L'): 0.3}
    r.maybe(an, now=30 * 3600)            # loaded: next refresh is a day later
    assert len(calls) == 2
    r.maybe(an, now=36 * 3600)
    assert len(calls) == 3


def test_a_failed_refresh_keeps_the_biases_in_use():
    an = _An()
    r = vs.BiasRefresher(lambda: {}, have=True, now=0.0)
    r.maybe(an, now=48 * 3600)
    assert an.got is None


def test_load_bias_data_passes_the_configured_mirror():
    seen = {}

    class D:
        def download_latest_rapid_dcb(self, mirror_url=None):
            seen['mirror'] = mirror_url
            return None
    assert vs.load_bias_data(D(), mirror_url='https://wd30.example/gnss-products/') == {}
    assert seen['mirror'] == 'https://wd30.example/gnss-products/'


def test_first_bias_attempt_is_immediate_not_before_ready():
    """With now=None the first attempt is due at once, in the refresher (a thread in the
    service), so start-up never waits on a download (review of this branch, critical)."""
    calls = []
    r = vs.BiasRefresher(lambda: calls.append(1) or {}, have=False, now=None)
    r.maybe(_An(), now=10.0)
    assert calls == [1]


def test_floor_applies_only_once_calibrated():
    assert vs.vtec_floor(calibrated=True) == -5.0
    assert vs.vtec_floor(calibrated=False) < -20.0
