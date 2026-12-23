"""GNSS TEC analyzer: bias handling, leveling and slips (review 2026-12-23, E1, E3-E6).

B4 and ND read 7.5-10 TECU above Madrigal's GNSS TEC maps.  The review traced it to a
receiver-bias estimator that could only push VTEC up, satellite biases chained with the
wrong sign, one-sided culling, missed cycle slips and a 100 s "leveling" filter.

Every test here feeds synthetic RAWX epochs built from a known ionosphere: one uniform
VTEC over the station, each satellite's STEC = VTEC * m(elevation), known biases, and a
carrier phase with an arbitrary ambiguity per arc."""

import math

import pytest

from hamsci_physics.gnss.gnss_tec import (C, FREQ_GPS_L1, FREQ_GPS_L2, K, TECU,
                                          GNSSTECAnalyzer)

DENOM = K * (1.0 / FREQ_GPS_L1 ** 2 - 1.0 / FREQ_GPS_L2 ** 2)   # metres per (el/m^2), negative
M_PER_TECU = -DENOM * TECU                                        # ~0.105 m of P2-P1 per TECU
NS = 0.299792458                                                  # metres per ns
VALID = 0x0F                                                      # prValid|cpValid|halfCyc|subHalfCyc


def m(elev):
    return GNSSTECAnalyzer._slm_mapping(elev)


class Sky:
    """Satellites whose elevations drift with time, over a uniform ionosphere."""

    def __init__(self, sats, vtec=10.0, rx_dcb_m=0.0, sat_dcb_m=None):
        self.sats = sats                    # sv -> (elev0, elev rate deg/s)
        self.vtec = vtec                    # TECU, or a callable of tow
        self.rx = rx_dcb_m
        self.sat_dcb = sat_dcb_m or {}
        self.amb = {sv: 3.7 * (i + 1) for i, sv in enumerate(sats)}   # metres, per arc
        self.lock = {sv: 0 for sv in sats}

    def elev(self, sv, tow):
        e0, rate = self.sats[sv]
        return e0 + rate * tow

    def v(self, tow):
        return self.vtec(tow) if callable(self.vtec) else self.vtec

    def epoch(self, an, tow, trk=VALID, skip=()):
        meas = []
        for sv in self.sats:
            if sv in skip:
                continue
            e = self.elev(sv, tow)
            an.sat_positions[sv] = {'elev': e, 'azim': 0.0, 'updated': tow}
            stec = self.v(tow) * m(e) * TECU                       # el/m^2
            p1_minus_p2 = stec * DENOM + self.sat_dcb.get(sv, 0.0) + self.rx
            p1 = 2.2e7
            p2 = p1 - p1_minus_p2
            l_gf = -DENOM * stec + self.amb[sv]                     # metres
            l2_m = 2.1e7
            l1 = (l_gf + l2_m) / (C / FREQ_GPS_L1)
            l2 = l2_m / (C / FREQ_GPS_L2)
            self.lock[sv] += 1000
            prn = int(sv[1:])
            for sig, pr, cp in ((0, p1, l1), (3, p2, l2)):
                meas.append({'gnssId': 0, 'svId': prn, 'sigId': sig, 'prMes': pr, 'cpMes': cp,
                             'locktime': min(self.lock[sv], 64500), 'trkStat': trk})
        return an.process_rawx({'rcvTow': float(tow), 'week': 2400, 'measurements': meas})

    def run(self, an, t0, t1, dt=1):
        out = None
        for tow in range(t0, t1, dt):
            out = self.epoch(an, tow)
        return out


SIX = {'G01': (25.0, 0.004), 'G05': (40.0, -0.002), 'G12': (60.0, 0.001),
       'G18': (80.0, -0.003), 'G24': (30.0, 0.003), 'G29': (50.0, -0.001)}


ZERO_BIASES = {(sv, 'C1C', 'C2L'): 0.0 for sv in SIX}


def mean_vtec(res):
    vals = [r['vtec_u'] for r in res.values()]
    return sum(vals) / len(vals)


# ---------------------------------------------------------------- E3: DSB chain sign


def test_l2c_bias_chains_by_addition():
    """A SINEX DSB 'A B' is b(A) - b(B), so C1C-C2L = (C1C-C2W) + (C2W-C2L)."""
    d = GNSSTECAnalyzer._build_l2c_dcbs({('G01', 'C1C', 'C2W'): 1.0, ('G01', 'C2W', 'C2L'): 0.25,
                                         ('G01', 'C2W', 'C2X'): -0.5})
    assert d[('G01', 'C1C', 'C2L')] == pytest.approx(1.25)
    assert d[('G01', 'C1C', 'C2X')] == pytest.approx(0.5)


def test_direct_c1c_c2l_is_kept():
    d = GNSSTECAnalyzer._build_l2c_dcbs({('G01', 'C1C', 'C2L'): 2.0, ('G01', 'C1C', 'C2W'): 1.0,
                                         ('G01', 'C2W', 'C2L'): 0.25})
    assert d[('G01', 'C1C', 'C2L')] == 2.0


# ---------------------------------------------------------------- leveling and output


def test_recovers_uniform_vtec_with_known_satellite_biases():
    sat = {'G01': 5 * NS, 'G05': -8 * NS, 'G12': 2 * NS, 'G18': 0.0, 'G24': -3 * NS, 'G29': 9 * NS}
    sky = Sky(SIX, vtec=12.0, sat_dcb_m=sat)
    an = GNSSTECAnalyzer(dcb_data={(sv, 'C1C', 'C2L'): b for sv, b in sat.items()})
    res = sky.run(an, 0, 120)
    for sv, r in res.items():
        assert r['vtec_u'] == pytest.approx(12.0, abs=0.05), sv


def test_satellite_biases_loaded_later_apply_at_once():
    """A bias file that arrives after start (the service retries) corrects the next epoch,
    without waiting for the arcs to re-level."""
    sat = {sv: (i - 2.5) * 3 * NS for i, sv in enumerate(SIX)}
    sky = Sky(SIX, vtec=12.0, sat_dcb_m=sat)
    an = GNSSTECAnalyzer()
    sky.run(an, 0, 60)
    an.set_dcb_data({(sv, 'C1C', 'C2L'): b for sv, b in sat.items()})
    res = sky.epoch(an, 60)
    for sv, r in res.items():
        assert r['vtec_u'] == pytest.approx(12.0, abs=0.05), sv


def test_no_output_before_an_arc_has_levelled():
    an = GNSSTECAnalyzer()
    assert Sky(SIX).epoch(an, 0) == {}


# ---------------------------------------------------------------- E4: no one-sided cull


def test_negative_stec_is_reported_not_dropped():
    """Dropping only the low values pushes the average up; outliers are the service's
    job, on both sides."""
    sky = Sky({'G01': (45.0, 0.0)}, vtec=-0.5)
    an = GNSSTECAnalyzer()
    res = sky.run(an, 0, 80)
    assert 'G01' in res and res['G01']['vtec_u'] == pytest.approx(-0.5, abs=0.05)


# ---------------------------------------------------------------- E5: slips, lock, gaps


def _slip_case(event):
    sky = Sky({'G05': (45.0, 0.0)}, vtec=10.0)
    an = GNSSTECAnalyzer()
    sky.run(an, 0, 40)
    event(sky)
    res = None
    for tow in range(40, 120):
        res = sky.epoch(an, tow)
    return res['G05']['vtec_u']


def test_one_cycle_l1_slip_resets_the_arc():
    """A one-cycle L1 slip moves the geometry-free phase 0.19 m, under the old 0.5 m test."""
    def slip(sky):
        sky.amb['G05'] += C / FREQ_GPS_L1
    assert _slip_case(slip) == pytest.approx(10.0, abs=0.05)


def test_locktime_drop_resets_the_arc():
    """The receiver says it lost lock; the ambiguity changed by less than any threshold."""
    def relock(sky):
        sky.lock['G05'] = 0
        sky.amb['G05'] += 0.03
    assert _slip_case(relock) == pytest.approx(10.0, abs=0.05)


def test_time_gap_resets_the_arc():
    sky = Sky({'G05': (45.0, 0.0)}, vtec=10.0)
    an = GNSSTECAnalyzer()
    sky.run(an, 0, 40)
    sky.amb['G05'] += 0.03
    res = sky.run(an, 640, 720)          # ten minutes later, new arc
    assert res['G05']['vtec_u'] == pytest.approx(10.0, abs=0.05)


def test_invalid_carrier_phase_is_not_used():
    """UBX trkStat bit 1 (cpValid) clear: the phase must not enter the leveling."""
    sky = Sky({'G05': (45.0, 0.0)}, vtec=10.0)
    an = GNSSTECAnalyzer()
    for tow in range(0, 80):
        res = sky.epoch(an, tow, trk=0x01)
    assert res == {}


# ---------------------------------------------------------------- E6: whole-arc leveling


def test_leveling_averages_the_whole_arc():
    """Code multipath with a period of minutes passes a 100 s filter; a whole-arc mean
    removes it.  Feed code with a +-3 TECU, 600 s sine on top of the truth."""
    sky = Sky({'G05': (45.0, 0.0)}, vtec=10.0)
    an = GNSSTECAnalyzer()
    real = sky.epoch
    errs = []

    def epoch_with_multipath(an_, tow, **kw):
        res = None
        bump = 3.0 * math.sin(2 * math.pi * tow / 600.0) * M_PER_TECU * m(45.0)
        sky.rx = -bump                     # P1-P2 error, as code multipath would add
        res = real(an_, tow, **kw)
        return res
    for tow in range(0, 3000):
        res = epoch_with_multipath(an, tow)
        if tow >= 1800 and res:
            errs.append(abs(res['G05']['vtec_u'] - 10.0))
    assert max(errs) < 0.5


# ---------------------------------------------------------------- E1: receiver bias


@pytest.mark.parametrize('rx_tecu', [+8.0, -6.0])
def test_receiver_bias_of_either_sign_is_estimated(rx_tecu):
    """The old estimator only lifted the lowest satellite to 2 TECU and never removed a
    bias that reads high.  The least-scatter estimate over hours recovers either sign."""
    rx_m = -rx_tecu * M_PER_TECU          # a bias that adds rx_tecu of STEC to every satellite
    sky = Sky(SIX, vtec=lambda t: 8.0 + 4.0 * math.sin(2 * math.pi * t / 86400.0), rx_dcb_m=rx_m)
    an = GNSSTECAnalyzer(dcb_data=ZERO_BIASES, rx_min_span_s=2 * 3600, rx_update_s=3600)
    res = sky.run(an, 0, 3 * 3600, dt=5)
    assert an.rx_dcb_meters == pytest.approx(rx_m, abs=0.2 * M_PER_TECU)
    for sv, r in res.items():
        assert r['vtec_u'] == pytest.approx(sky.v(3 * 3600 - 5), abs=0.3), sv


def test_receiver_bias_is_not_guessed_from_one_epoch():
    """Until the window spans rx_min_span_s, the starting value stands."""
    sky = Sky(SIX, vtec=10.0, rx_dcb_m=-8.0 * M_PER_TECU)
    an = GNSSTECAnalyzer(dcb_data=ZERO_BIASES, rx_dcb_meters=0.0, rx_min_span_s=2 * 3600)
    sky.run(an, 0, 1800, dt=5)
    assert an.rx_dcb_meters == 0.0


def test_receiver_bias_starts_from_a_saved_value():
    sky = Sky(SIX, vtec=10.0, rx_dcb_m=-8.0 * M_PER_TECU)
    an = GNSSTECAnalyzer(rx_dcb_meters=-8.0 * M_PER_TECU)
    res = sky.run(an, 0, 120)
    assert mean_vtec(res) == pytest.approx(10.0, abs=0.05)


def test_no_receiver_estimate_without_satellite_biases():
    """Without satellite biases the scatter comes from them, not from the receiver:
    the estimate would land 15-19 TECU of STEC off (review of this branch)."""
    sky = Sky(SIX, vtec=10.0, rx_dcb_m=-8.0 * M_PER_TECU)
    an = GNSSTECAnalyzer(rx_min_span_s=2 * 3600, rx_update_s=3600)
    sky.run(an, 0, 3 * 3600, dt=5)
    assert an.rx_dcb_meters == 0.0 and not an.rx_dcb_calibrated


def test_first_estimate_comes_early_then_daily():
    """Defaults: a first estimate once the window spans rx_min_span_s, then one a day,
    so the output does not step every hour as daytime gradients move."""
    sky = Sky(SIX, vtec=10.0, rx_dcb_m=-8.0 * M_PER_TECU)
    an = GNSSTECAnalyzer(dcb_data=ZERO_BIASES)
    calls = []
    real = an.estimate_rx_dcb

    def counted():
        calls.append(1)
        return real()
    an.estimate_rx_dcb = counted
    sky.run(an, 0, 4 * 3600 + 600, dt=10)
    assert an.rx_dcb_calibrated
    n_first = len(calls)
    sky.run(an, 4 * 3600 + 600, 10 * 3600, dt=10)
    assert len(calls) == n_first


def test_saved_value_counts_as_calibrated():
    assert GNSSTECAnalyzer(rx_dcb_meters=-0.8, rx_dcb_known=True).rx_dcb_calibrated
    assert not GNSSTECAnalyzer().rx_dcb_calibrated


def test_repeated_epoch_time_does_not_break_arcs():
    """Two messages with the same time of week (1004 and 1077 in one stream) must not
    reset every arc on every epoch."""
    sky = Sky({'G05': (45.0, 0.0)}, vtec=10.0)
    an = GNSSTECAnalyzer()
    res = None
    for tow in range(0, 60):
        res = sky.epoch(an, tow) or res
        sky.lock['G05'] -= 1000            # same lock time on the repeat
        res = sky.epoch(an, tow) or res
    assert res and res['G05']['vtec_u'] == pytest.approx(10.0, abs=0.05)


def test_one_cycle_slip_across_a_short_gap_is_caught():
    """After 20 s of silence (under ARC_GAP_S) a one-cycle L1 slip must still break the arc."""
    sky = Sky({'G05': (45.0, 0.0)}, vtec=10.0)
    an = GNSSTECAnalyzer()
    sky.run(an, 0, 40)
    sky.amb['G05'] += C / FREQ_GPS_L1
    res = sky.run(an, 60, 140)
    assert res['G05']['vtec_u'] == pytest.approx(10.0, abs=0.05)


def test_a_saved_value_is_replaced_only_by_a_full_day():
    """After a restart, a saved receiver DCB must not give way to a 4 h estimate that may
    follow one afternoon's gradients (fix-round review, N1)."""
    sky = Sky(SIX, vtec=10.0, rx_dcb_m=-8.0 * M_PER_TECU)
    an = GNSSTECAnalyzer(dcb_data=ZERO_BIASES, rx_dcb_meters=-7.0 * M_PER_TECU, rx_dcb_known=True)
    sky.run(an, 0, 6 * 3600, dt=10)
    assert an.rx_dcb_meters == -7.0 * M_PER_TECU
    sky.run(an, 6 * 3600, 25 * 3600, dt=30)
    assert an.rx_dcb_meters == pytest.approx(-8.0 * M_PER_TECU, abs=0.2 * M_PER_TECU)
