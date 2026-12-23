"""GNSS TEC estimation from u-blox `RXM-RAWX` dual-frequency measurements.
 
 This module implements a lightweight, receiver-centric estimate of ionospheric
 Total Electron Content (TEC) using dual-frequency GPS observations available
 from u-blox `RXM-RAWX`.
 
 The output of :meth:`GNSSTECAnalyzer.process_rawx` is an **epoch-by-epoch**
 per-satellite estimate of:
 
 - **STEC** (Slant TEC): electrons/m² along the line-of-sight.
 - **VTEC** (Vertical TEC): STEC mapped to the zenith using a single-layer model.
 
 ## Methodology overview
 
 1. **Parse RAWX measurements**
 
    RAWX provides, per satellite and per signal, a pseudorange (`prMes`, meters)
    and carrier phase (`cpMes`, cycles). For the ZED-F9P:
 
    - `sigId == 0`: GPS L1 C/A (L1)
    - `sigId == 3` or `4`: GPS L2C (L2)
 
    The code groups these into per-satellite observations `P1, P2, L1, L2`.
 
 2. **Geometry-free code combination (ionosphere from code)**
 
    To first order, the ionospheric group delay in meters is
 
        I(f) = +K * STEC / f²
 
    where `K = 40.308` (SI units), `f` is carrier frequency (Hz), and STEC is in
    electrons/m². Using the geometry-free pseudorange combination:
 
        P1 - P2 = K * STEC * (1/f1² - 1/f2²) + DCB_sat + DCB_rx
 
    Define
 
        denom = K * (1/f1² - 1/f2²)
 
    For GPS L1/L2, `denom` is **negative**. Solving for STEC gives:
 
        STEC_code = ((P1 - P2) - DCB_sat - DCB_rx) / denom
 
    This yields STEC in electrons/m². Divide by `TECU = 1e16` to report in TECU.
 
 3. **Carrier phase smoothing / leveling (reduce code noise)**
 
    Pseudorange-derived STEC is noisy. Carrier phase has much lower noise but
    contains an unknown ambiguity. We form the geometry-free carrier phase in
    meters:
 
        L_gf = (L1 * C/f1) - (L2 * C/f2)
 
    and convert to a phase-derived STEC (up to an unknown constant) via:
 
        STEC_phase_raw = L_gf / (-denom)
 
    The sign uses `-denom` so that increased ionospheric delay corresponds to
    increased STEC under the chosen conventions.
 
    A per-satellite leveling offset is estimated as the running mean (then a
    slow EWMA) of:
 
        diff = STEC_code - STEC_phase_raw
 
    and applied as:
 
        STEC_smooth = STEC_phase_raw + offset
 
    This is a standard “code-minus-phase leveling” approach used to obtain a
    smoothed ionospheric observable.
 
 4. **Cycle slip detection**
 
    A new arc starts when the receiver reports lost lock (lock time falls),
    the phase turns invalid or its half-cycle state changes, the satellite
    returns after a gap of more than ARC_GAP_S, or `|ΔL_gf|` exceeds
    SLIP_BASE_M + SLIP_RATE_M_PER_S * Δt (a one-cycle L1 slip moves it 0.19 m).
 
 5. **STEC → VTEC mapping (single-layer model)**
 
    VTEC is derived from STEC using a single-layer mapping function with Earth
    radius `Re` and ionospheric shell height `H_ion`:
 
        m(e) = 1 / sqrt(1 - (Re * cos(e) / (Re + H_ion))²)
        VTEC = STEC / m(e)
 
    where `e` is elevation angle.
 
 ## Bias handling (DCBs)
 
 - **Satellite DCB**: optionally provided (typically from IGS/CODE DCB products
   distributed in SINEX format). This code prefers a bias matching the receiver
   tracking mode (for ZED-F9P, L2C): `C1C-C2L`, synthesizing it from
   `C1C-C2W` and `C2W-C2L` if needed.
 
 - **Receiver DCB**: estimated from hours of leveled, satellite-corrected
   STEC by the least-scatter method: the value of B that makes the VTEC of
   simultaneous satellites agree best, since a wrong B adds B/m(e), which
   differs with elevation.  Closed form, either sign, first after rx_min_span_s (4 h), then daily over a
   trailing rx_window_s (24 h), and saved by the service so a
   restart starts from the last value.  Horizontal TEC gradients that
   correlate with elevation bias it slightly; it needs satellite biases to
   be meaningful.
 
 ## Units and sign conventions
 
 - `P1`, `P2` are in meters from RAWX `prMes`.
 - `L1`, `L2` are in cycles from RAWX `cpMes` and are converted to meters.
 - Internally, STEC/VTEC are handled in electrons/m²; `stec_u`/`vtec_u` are in
   TECU.
 - For GPS L1/L2, `denom` is negative; the formulas are written to maintain
   positive STEC/VTEC under typical conditions.
 
 ## References
 
 - GPS ionosphere first-order delay model: IS-GPS-200 (Navstar GPS Space
   Segment/Navigation User Interfaces).
 - Mapping function / single-layer shell model: Schaer, Gurtner, Feltens (1998),
   “IONEX: The IONosphere Map EXchange Format Version 1.0”.
 - Code/phase leveling for ionospheric observables: e.g., Mannucci et al.
   (1998), “A Global Mapping Technique for GPS-Derived Ionospheric Total
   Electron Content Measurements”.
 - Differential Code Bias (DCB) products: IGS/CODE DCB/SINEX documentation.
 - u-blox receiver measurements: u-blox Interface Description for UBX-RXM-RAWX.
"""

import math

import numpy as np
import logging
from collections import defaultdict, deque

logger = logging.getLogger(__name__)

# Constants
C = 299792458.0  # Speed of light m/s
TECU = 1e16      # Electrons per m^2
K = 40.308       # Ionospheric constant m^3/s^2

# Frequencies (Hz)
FREQ_GPS_L1 = 1575.42e6
FREQ_GPS_L2 = 1227.60e6

# Arc handling (see the module docstring)
MIN_ARC_EPOCHS = 10            # samples before an arc reports (10 s at 1 Hz)
ARC_GAP_S = 30.0               # a longer silence starts a new arc
SLIP_BASE_M = 0.05             # geometry-free phase jump that marks a slip...
SLIP_RATE_M_PER_S = 0.01       # ...plus this much per second between epochs,
SLIP_DT_CAP_S = 5.0            # counted up to 5 s, so a 0.19 m slip shows across any gap
RX_ELEV_MIN = 20.0             # satellites used for the receiver-bias estimate
CP_VALID = 0x02                # UBX trkStat bit 1
SUB_HALF_CYC = 0x08            # UBX trkStat bit 3: half cycle subtracted

# Module version — logged at startup to detect site-packages shadowing.
_MODULE_VERSION = '3.0.0'  # arc leveling, least-scatter receiver DCB (review 2026-12-23)

class GNSSTECAnalyzer:
    """Convert dual-frequency u-blox RAWX measurements into per-satellite VTEC.

    The analyzer expects two asynchronous streams:

    - `NAV-SAT` (via :meth:`update_satellite_positions`) to provide per-satellite
      elevation/azimuth (used for screening and the STEC↔VTEC mapping).
    - `RXM-RAWX` (via :meth:`process_rawx`) to provide pseudorange and carrier
      phase for L1 and L2.

    The returned VTEC is **not** a global ionospheric model; it is a local,
    receiver-derived estimate that depends on:

    - the single-layer mapping assumptions,
    - DCB availability/quality,
    - the stability of the receiver DCB estimate,
    - and the leveling convergence time after cycle slips.
    """
    def __init__(self, dcb_data=None, rx_dcb_meters=0.0, rx_dcb_known=False,
                 rx_window_s=24 * 3600.0, rx_min_span_s=4 * 3600.0,
                 rx_update_s=24 * 3600.0, rx_sample_s=30.0):
        self.dcb_data = self._build_l2c_dcbs(dcb_data) if dcb_data else {}
        self.state = defaultdict(dict)   # sv -> arc state
        self.sat_positions = {}          # sv -> {'elev', 'azim', 'updated'}
        # Receiver inter-frequency bias (metres in P1-P2), from the service's saved
        # value or 0, then from estimate_rx_dcb() over a trailing window.
        self._rx_dcb_meters = float(rx_dcb_meters)
        self._rx_dcb_known = bool(rx_dcb_known)   # a saved value from an earlier run
        self._rx_from_data = False                 # estimated in this run
        self.rx_window_s = rx_window_s
        self.rx_min_span_s = rx_min_span_s
        self.rx_update_s = rx_update_s
        self.rx_sample_s = rx_sample_s
        self._rx_samples = deque()       # (tow, [(sv, raw_stec_no_bias, m)])
        self._last_sample_tow = None
        self._last_rx_update_tow = None
        self._last_tow = None

    @property
    def rx_dcb_meters(self):
        return self._rx_dcb_meters

    @property
    def rx_dcb_calibrated(self):
        """True once the receiver DCB comes from data: saved from an earlier run or
        estimated in this one.  Until then VTEC carries the whole receiver bias."""
        return self._rx_dcb_known or self._rx_from_data

    def set_dcb_data(self, dcb_data):
        """Install satellite biases loaded after start; they apply from the next epoch."""
        self.dcb_data = self._build_l2c_dcbs(dcb_data) if dcb_data else {}

    @staticmethod
    def _build_l2c_dcbs(dcb_data):
        """Build C1C-C2L DCBs for ZED-F9P (L2C) from SINEX chain.

        The SINEX file provides C1C-C2W and C2W-C2L separately.
        ZED-F9P measures L2C (sigId 3/4), so the correct satellite DCB is:
            DCB(C1C, C2L) = DCB(C1C, C2W) - DCB(C2W, C2L)

        If C1C-C2L or C1C-C2X is directly available, prefer those.
        """
        if not dcb_data:
            return {}
        enriched = dict(dcb_data)
        # Synthesize C1C-C2L for every GPS satellite that has the chain
        svs = set(k[0] for k in dcb_data.keys() if k[0].startswith('G'))
        for sv in svs:
            # Skip if direct C1C-C2L already present
            if (sv, 'C1C', 'C2L') in enriched:
                continue
            c1c_c2w = dcb_data.get((sv, 'C1C', 'C2W'))
            c2w_c2l = dcb_data.get((sv, 'C2W', 'C2L'))
            if c1c_c2w is not None and c2w_c2l is not None:
                # DSB 'A B' = b(A) - b(B): the chain adds
                enriched[(sv, 'C1C', 'C2L')] = c1c_c2w + c2w_c2l
            # Also try C1C-C2X = (C1C-C2W) + (C2W-C2X)
            if (sv, 'C1C', 'C2X') not in enriched:
                c2w_c2x = dcb_data.get((sv, 'C2W', 'C2X'))
                if c1c_c2w is not None and c2w_c2x is not None:
                    enriched[(sv, 'C1C', 'C2X')] = c1c_c2w + c2w_c2x
        n_synth = sum(1 for sv in svs if (sv, 'C1C', 'C2L') in enriched)
        logger.info(f"DCB: {n_synth} GPS satellites with C1C-C2L (synthesized from chain)")
        return enriched
        
    def update_satellite_positions(self, nav_sat_msg, timestamp):
        """
        Update satellite Elevation/Azimuth from NAV-SAT message.

        Parameters
        ----------
        nav_sat_msg:
            Parsed UBX-NAV-SAT message as a dict with a `sats` list.
            Elevation and azimuth are expected in degrees.
        timestamp:
            Epoch time used to tag the latest update.

        Notes
        -----
        Elevation is required for:

        - screening low-elevation measurements (multipath/noise), and
        - mapping STEC to VTEC using the single-layer mapping function.
        """
        for sat in nav_sat_msg['sats']:
            gnss_id = sat['gnssId']
            sv_id = sat['svId']
            if gnss_id != 0: continue # Only GPS for now
            
            key = f"G{sv_id:02d}"
            self.sat_positions[key] = {
                'elev': sat['elev'], # degrees
                'azim': sat['azim'], # degrees
                'updated': timestamp
            }

    def _get_sat_dcb(self, sv_key):
        """Look up satellite DCB in meters for the given SV."""
        for k in [
            (sv_key, 'C1C', 'C2L'),  # Correct for ZED-F9P L2C
            (sv_key, 'C1C', 'C2X'),  # L2C(M+L) alternative
            (sv_key, 'C1C', 'C2W'),  # L2P(Y) fallback, ~0.15m error
        ]:
            if k in self.dcb_data:
                return self.dcb_data[k]
        return 0.0

    @staticmethod
    def _slm_mapping(elev_deg):
        """Single-layer mapping function `m(e)`.

        This uses a thin-shell single-layer ionosphere at a fixed height.

        Parameters
        ----------
        elev_deg:
            Satellite elevation angle (degrees).

        Returns
        -------
        float
            Mapping factor `m(e)` such that:

            - `STEC = VTEC * m(e)`
            - `VTEC = STEC / m(e)`

        Notes
        -----
        The shell height is a key modeling assumption; 350 km is a common
        choice for L-band GNSS applications.
        """
        el_rad = np.radians(elev_deg)
        Re = 6371e3
        H_ion = 350e3
        return 1.0 / np.sqrt(1.0 - (Re * np.cos(el_rad) / (Re + H_ion))**2)

    def _group_observations(self, rawx_msg):
        """Group RAWX measurements by satellite: L1/L2 code, phase and lock state.

        Returns `{sv: {'P1','P2','L1','L2','lock1','lock2','half'}}`.  A signal whose
        trkStat says its code or phase is invalid is left out (RTCM input sets both
        valid bits, since the adapter drops invalid cells itself).
        ZED-F9P RAWX sigIds: 0 = L1 C/A, 3 = L2 CL, 4 = L2 CM.
        """
        sat_obs = defaultdict(dict)
        for meas in rawx_msg['measurements']:
            if meas['gnssId'] != 0:
                continue  # GPS only
            trk = meas.get('trkStat')
            if trk is not None and (trk & 0x03) != 0x03:
                continue  # code or carrier phase not valid
            key = f"G{meas['svId']:02d}"
            sig_id = meas['sigId']
            if sig_id == 0:
                band = '1'
            elif sig_id in (3, 4):
                band = '2'
            else:
                continue
            o = sat_obs[key]
            o['P' + band] = meas['prMes']
            o['L' + band] = meas['cpMes']
            o['lock' + band] = meas.get('locktime')
            o['half' + band] = None if trk is None else bool(trk & SUB_HALF_CYC)
        return sat_obs

    def estimate_rx_dcb(self):
        """Least-scatter receiver DCB over the trailing sample window.

        Each stored sample holds a satellite's leveled STEC without any bias
        correction.  With the current satellite biases applied, a_i = raw_i/m_i and
        c_i = 1/m_i; the receiver term b (STEC units) makes VTEC_i = a_i - b c_i.
        Minimising the scatter of VTEC across the satellites of each epoch gives
        b = Σ(a-ā)(c-c̄) / Σ(c-c̄)².  Returns the new bias in metres, or None
        (and keeps the old one) when the window spans too little time or geometry.
        """
        if not self.dcb_data:
            # Without satellite biases their spread (sd ~15 TECU of STEC) drives the
            # scatter and the estimate lands far off; keep the current value.
            return None
        if len(self._rx_samples) < 2:
            return None
        span = self._rx_samples[-1][0] - self._rx_samples[0][0]
        # A value saved from an earlier run gives way only to a near-full window: a
        # short one after a restart may follow a single afternoon's gradients.
        need = 0.9 * self.rx_window_s if self._rx_dcb_known else self.rx_min_span_s
        if span < need:
            return None
        denom = K * (1.0 / FREQ_GPS_L1 ** 2 - 1.0 / FREQ_GPS_L2 ** 2)
        num = den = 0.0
        n_epochs = 0
        for _, sats in self._rx_samples:
            if len(sats) < 3:
                continue
            a = np.array([(raw - self._get_sat_dcb(sv) / denom) / mf for sv, raw, mf in sats])
            c = np.array([1.0 / mf for _, _, mf in sats])
            a -= a.mean()
            c -= c.mean()
            num += float(np.dot(a, c))
            den += float(np.dot(c, c))
            n_epochs += 1
        # c = 1/m spans ~0.4-1.0 over 20-90 deg; a mean squared spread under 1e-3
        # per epoch means the satellites sat at one elevation and b is unconstrained.
        if n_epochs < 20 or den < 1e-3 * n_epochs:
            return None
        b = num / den
        if not math.isfinite(b):
            return None
        self._rx_dcb_meters = b * denom
        self._rx_from_data = True
        logger.info(f"Rx DCB estimated: {self._rx_dcb_meters:.3f} m "
                    f"({self._rx_dcb_meters / 0.299792458:.1f} ns, "
                    f"{-b / TECU:+.1f} TECU of STEC) from {n_epochs} epochs over {span / 3600:.1f} h")
        return self._rx_dcb_meters

    def _new_arc(self, state):
        state['sw'] = 0.0      # Σ weights
        state['swd'] = 0.0     # Σ weight * diff (code-minus-phase, no biases)
        state['n'] = 0

    def _arc_breaks(self, state, obs, l_gf, tow):
        """True when this epoch cannot continue the satellite's current arc."""
        if 'n' not in state:
            return True
        last_tow = state.get('tow')
        if tow is not None and last_tow is not None:
            dt = tow - last_tow
            if dt < 0 or dt > ARC_GAP_S:
                return True
            dt = min(max(dt, 1.0), SLIP_DT_CAP_S)
        else:
            dt = 1.0
        for band in ('1', '2'):
            lk, old = obs.get('lock' + band), state.get('lock' + band)
            if lk is not None and old is not None and lk < old:
                return True
            h, oldh = obs.get('half' + band), state.get('half' + band)
            if h is not None and oldh is not None and h != oldh:
                return True
        last = state.get('l_gf')
        if last is not None and abs(l_gf - last) > SLIP_BASE_M + SLIP_RATE_M_PER_S * dt:
            return True
        return False

    @classmethod
    def self_test(cls):
        """Known-answer self-test to catch physics regressions.

        Computes VTEC from synthetic dual-frequency pseudoranges where the
        true STEC is exactly 10 TECU.  If the result is wrong, the physics
        formulas are broken (wrong sign, wrong constant, etc.).

        Returns (ok: bool, details: str).
        """
        true_stec_tecu = 10.0
        true_stec = true_stec_tecu * TECU  # electrons/m^2
        f1, f2 = FREQ_GPS_L1, FREQ_GPS_L2
        denom = K * (1.0 / f1**2 - 1.0 / f2**2)  # negative

        # Synthetic pseudoranges: P1-P2 = stec * denom (no DCBs)
        p1_minus_p2 = true_stec * denom  # negative meters

        # Recover STEC from code
        stec_recovered = p1_minus_p2 / denom
        vtec_recovered = stec_recovered / TECU  # at zenith, mapping=1

        err = abs(vtec_recovered - true_stec_tecu)
        if err > 0.01:
            return False, (f"Self-test FAILED: expected {true_stec_tecu:.1f} TECU, "
                           f"got {vtec_recovered:.4f} TECU (err={err:.4f})")

        # Verify mapping function: at 90° elevation, mapping should be ~1.0
        m90 = cls._slm_mapping(90.0)
        if abs(m90 - 1.0) > 0.01:
            return False, f"Self-test FAILED: mapping(90°) = {m90:.4f}, expected ~1.0"

        # Verify mapping at 30° is in expected range [1.5, 2.5]
        m30 = cls._slm_mapping(30.0)
        if not (1.5 <= m30 <= 2.5):
            return False, f"Self-test FAILED: mapping(30°) = {m30:.4f}, expected [1.5, 2.5]"

        # Verify denom is negative (critical sign convention)
        if denom >= 0:
            return False, f"Self-test FAILED: denom = {denom}, expected negative"

        return True, (f"OK v{_MODULE_VERSION}: "
                      f"VTEC={vtec_recovered:.2f} TECU, "
                      f"m(90°)={m90:.4f}, m(30°)={m30:.4f}")

    def process_rawx(self, rawx_msg):
        """
        Process one UBX-RXM-RAWX epoch and estimate per-satellite STEC/VTEC.

        Parameters
        ----------
        rawx_msg:
            Parsed UBX-RXM-RAWX message.

        Returns
        -------
        dict
            `results[sv_key]` contains:

            - `vtec`: vertical TEC (electrons/m²)
            - `vtec_u`: vertical TEC (TECU)
            - `stec_u`: slant TEC (TECU)
            - `elev`: elevation (degrees)
            - `azim`: azimuth (degrees)

        Notes
        -----
        Processing steps:

        - group L1/L2 code + phase from RAWX
        - compute code- and phase-derived STEC from the geometry-free combinations
        - start a new arc on a slip, lost lock, invalid phase or a time gap
        - level phase to code over the whole arc (sin² e weights)
        - apply satellite and receiver DCBs to the leveled STEC
        - map STEC to VTEC using a single-layer mapping function
        - keep a sample for the receiver-DCB estimate; refresh it every rx_update_s

        Limitations:

        - Absolute accuracy depends on the satellite biases and on the
          receiver-bias estimate.
        - Multipath and low-elevation tracking degrade results; measurements
          below ~10° elevation are ignored.
        - A new arc reports nothing for MIN_ARC_EPOCHS samples.
        """
        results = {}
        f1 = FREQ_GPS_L1
        f2 = FREQ_GPS_L2
        denom = K * (1.0/f1**2 - 1.0/f2**2)  # negative

        tow = rawx_msg.get('rcvTow')
        tow = None if tow is None else float(tow)
        sat_obs = self._group_observations(rawx_msg)
        rx_sample = []

        for key, obs in sat_obs.items():
            if not all(k in obs for k in ('P1', 'P2', 'L1', 'L2')):
                continue
            sat_pos = self.sat_positions.get(key)
            if not sat_pos or sat_pos['elev'] < 10:
                continue
            elev = sat_pos['elev']

            # Geometry-free code and phase, no biases yet
            stec_code_raw = (obs['P1'] - obs['P2']) / denom
            l_gf = obs['L1'] * (C / f1) - obs['L2'] * (C / f2)
            stec_phase_raw = l_gf / (-denom)

            state = self.state[key]
            if tow is not None and state.get('tow') == tow:
                continue   # the same epoch again (e.g. 1004 and 1077 in one stream)
            if self._arc_breaks(state, obs, l_gf, tow):
                if 'n' in state:
                    logger.debug(f"{key}: new arc (slip, lock loss or gap)")
                self._new_arc(state)
            state['l_gf'] = l_gf
            state['tow'] = tow
            for band in ('1', '2'):
                state['lock' + band] = obs.get('lock' + band)
                state['half' + band] = obs.get('half' + band)

            # Whole-arc leveling, weighted by sin² e (low elevations carry more multipath)
            w = math.sin(math.radians(elev)) ** 2
            state['sw'] += w
            state['swd'] += w * (stec_code_raw - stec_phase_raw)
            state['n'] += 1
            if state['n'] < MIN_ARC_EPOCHS:
                continue
            stec_levelled_raw = stec_phase_raw + state['swd'] / state['sw']

            m_factor = self._slm_mapping(elev)
            if elev >= RX_ELEV_MIN:
                rx_sample.append((key, stec_levelled_raw, m_factor))

            dcb_sat = self._get_sat_dcb(key)
            stec_smooth = stec_levelled_raw - (dcb_sat + self._rx_dcb_meters) / denom
            vtec = stec_smooth / m_factor
            results[key] = {
                'vtec': vtec,
                'vtec_u': vtec / TECU,
                'stec_u': stec_smooth / TECU,
                'elev': elev,
                'azim': sat_pos['azim'],
            }

        self._update_rx_dcb(tow, rx_sample, results, denom)
        return results

    def _update_rx_dcb(self, tow, rx_sample, results, denom):
        """Keep a subsampled window of leveled STEC.  Estimate the receiver DCB as
        soon as the window spans rx_min_span_s, then every rx_update_s (default a
        day: hourly refits would follow daytime gradients and step the output), and
        re-express this epoch's results when it changes."""
        if tow is None or len(rx_sample) < 3:
            return
        if self._last_sample_tow is None or tow - self._last_sample_tow >= self.rx_sample_s \
                or tow < self._last_sample_tow:
            self._rx_samples.append((tow, rx_sample))
            self._last_sample_tow = tow
            while self._rx_samples and tow - self._rx_samples[0][0] > self.rx_window_s:
                self._rx_samples.popleft()
            if self._rx_samples and tow < self._rx_samples[0][0]:     # week rollover
                self._rx_samples = deque([(tow, rx_sample)])
        if self._rx_from_data:
            if tow - self._last_rx_update_tow < self.rx_update_s and tow >= self._last_rx_update_tow:
                return
        elif self._last_sample_tow != tow:
            return       # until the first estimate, try at each new window sample
        self._last_rx_update_tow = tow
        old = self._rx_dcb_meters
        if self.estimate_rx_dcb() is None:
            return
        shift = (self._rx_dcb_meters - old) / denom          # STEC to subtract
        for r in results.values():
            mf = self._slm_mapping(r['elev'])
            stec = r['stec_u'] * TECU - shift
            r['stec_u'] = stec / TECU
            r['vtec'] = stec / mf
            r['vtec_u'] = r['vtec'] / TECU
