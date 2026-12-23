"""Satellite code biases: keep the Earthdata login across CDDIS's redirect, never keep a
login page as a bias file, and try a fleet mirror first (review 2026-12-23, E2).

B4 and ND never loaded a bias file: neither has the Earthdata netrc, and the service ran
with every satellite bias at 0 (a per-satellite STEC error of up to +-26 TECU)."""
import gzip
import requests

import pytest

from hamsci_physics import cddis, cddis_auth
from hamsci_physics.cddis_auth import EARTHDATA_HOST

BIA = (b"+BIAS/SOLUTION\n"
       b"*BIAS SVN_ PRN STATION__ OBS1 OBS2 BIAS_START____ BIAS_END______ UNIT __ESTIMATED_VALUE____ _STD_DEV___\n"
       b" DSB  G063 G01           C1C  C2W  2026:354:00000 2026:355:00000 ns    -1.2340  0.0100\n"
       b"-BIAS/SOLUTION\n")
GZ = gzip.compress(BIA)
HTML = b"<!DOCTYPE html><title>Earthdata Login</title>"


# ------------------------------------------------------------ redirect keeps the login


class _Resp:
    def __init__(self, url):
        self.request = requests.Request('GET', url).prepare()


def _session(monkeypatch, tmp_path):
    f = tmp_path / 'netrc'
    f.write_text(f"machine {EARTHDATA_HOST}\n login alice\n password s3cr3t\n")
    f.chmod(0o600)
    monkeypatch.setattr(cddis_auth, 'find_netrc_path', lambda: f)
    monkeypatch.delenv('NETRC', raising=False)
    monkeypatch.setenv('HOME', str(tmp_path / 'nohome'))
    return cddis_auth.get_cddis_session()


def _redirect(s, src, dst):
    prep = requests.Request('GET', dst, auth=s.auth).prepare()
    s.rebuild_auth(prep, _Resp(src))
    return prep.headers


def test_login_survives_the_redirect_to_earthdata(monkeypatch, tmp_path):
    s = _session(monkeypatch, tmp_path)
    assert 'Authorization' in _redirect(s, 'https://cddis.nasa.gov/archive/x.gz',
                                        f'https://{EARTHDATA_HOST}/oauth/authorize')


def test_login_is_dropped_on_a_redirect_elsewhere(monkeypatch, tmp_path):
    s = _session(monkeypatch, tmp_path)
    assert 'Authorization' not in _redirect(s, 'https://cddis.nasa.gov/x', 'https://example.org/x')


# ------------------------------------------------------------ download


class _Get:
    def __init__(self, status, body):
        self.status_code, self.content, self.headers = status, body, {}

    def iter_content(self, chunk_size=8192):
        yield self.content


class _Sess:
    def __init__(self, routes, log):
        self.routes, self.log = routes, log

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, **kw):
        self.log.append(url)
        for prefix, (st, body) in self.routes.items():
            if url.startswith(prefix):
                return _Get(st, body)
        return _Get(404, b'')


@pytest.fixture
def net(monkeypatch):
    routes, log = {}, []
    monkeypatch.setattr(cddis, 'get_cddis_session', lambda: _Sess(routes, log), raising=False)
    monkeypatch.setattr(cddis, '_HAS_CDDIS_AUTH', True)
    monkeypatch.setattr(cddis.requests, 'Session', lambda: _Sess(routes, log))
    # Empty disables the built-in fleet mirror, so each test names its own.
    monkeypatch.setenv('GNSS_BIAS_MIRROR_URL', '')
    return routes, log


CDDIS = 'https://cddis.nasa.gov/'
MIRROR = 'https://mirror.example/ionex/'


def test_gzip_bias_file_is_saved_and_parses(net, tmp_path):
    routes, _ = net
    routes[CDDIS] = (200, GZ)
    path = cddis.CDDISDownloader(str(tmp_path)).download_latest_rapid_dcb(max_days_ago=2)
    assert path and cddis.CDDISDownloader(str(tmp_path)).parse_biases(path)[('G01', 'C1C', 'C2W')] \
        == pytest.approx(-1.234e-9 * 299792458.0)


def test_login_page_is_not_saved_and_stops(net, tmp_path):
    routes, log = net
    routes[CDDIS] = (200, HTML)
    assert cddis.CDDISDownloader(str(tmp_path)).download_latest_rapid_dcb(max_days_ago=5) is None
    assert list(tmp_path.iterdir()) == []
    assert len(log) == 1                      # a refused login fails every day alike


def test_mirror_is_tried_first_without_login(net, tmp_path, monkeypatch):
    routes, log = net
    monkeypatch.setenv('GNSS_BIAS_MIRROR_URL', MIRROR)
    routes[MIRROR] = (200, GZ)
    monkeypatch.setattr(cddis, 'get_cddis_session', lambda: pytest.fail('no login needed'))
    assert cddis.CDDISDownloader(str(tmp_path)).download_latest_rapid_dcb(max_days_ago=2)
    assert all(u.startswith(MIRROR) for u in log)
    assert log[0].endswith('_01D_01D_DCB.BIA.gz') and '/bias/' not in log[0]


def test_no_credentials_and_no_mirror_returns_none(net, tmp_path, monkeypatch):
    def none():
        raise FileNotFoundError('No NASA Earthdata credentials found')
    monkeypatch.setattr(cddis, 'get_cddis_session', none)
    assert cddis.CDDISDownloader(str(tmp_path)).download_latest_rapid_dcb(max_days_ago=3) is None


def test_unreadable_netrc_returns_none(net, tmp_path, monkeypatch):
    def denied():
        raise PermissionError(13, 'Permission denied', '/etc/hamsci-physics/earthdata-netrc')
    monkeypatch.setattr(cddis, 'get_cddis_session', denied)
    assert cddis.CDDISDownloader(str(tmp_path)).download_latest_rapid_dcb(max_days_ago=3) is None


def test_corrupt_gzip_returns_none_and_leaves_nothing(net, tmp_path):
    routes, _ = net
    routes[CDDIS] = (200, GZ[:12] + b'\x00' * 40)       # gzip header, broken body
    assert cddis.CDDISDownloader(str(tmp_path)).download_latest_rapid_dcb(max_days_ago=2) is None
    assert [p.name for p in tmp_path.iterdir()] == []


def test_a_mirror_that_times_out_is_not_asked_again(net, tmp_path, monkeypatch):
    """Start-up must not wait (days x 60 s) on a stalled mirror."""
    routes, log = net
    monkeypatch.setenv('GNSS_BIAS_MIRROR_URL', MIRROR)

    class Stall(_Sess):
        def get(self, url, **kw):
            self.log.append(url)
            if url.startswith(MIRROR):
                raise requests.exceptions.ConnectTimeout('stalled')
            return _Get(404, b'')
    monkeypatch.setattr(cddis.requests, 'Session', lambda: Stall(routes, log))
    cddis.CDDISDownloader(str(tmp_path)).download_latest_rapid_dcb(max_days_ago=10)
    assert sum(u.startswith(MIRROR) for u in log) == 1


def test_fleet_mirror_is_the_default(net, tmp_path, monkeypatch):
    """With GNSS_BIAS_MIRROR_URL unset, every station reads the wd30 fleet mirror."""
    routes, log = net
    monkeypatch.delenv('GNSS_BIAS_MIRROR_URL')
    assert cddis.DEFAULT_MIRROR_URL == 'https://wd30.wsprdaemon.org/gnss-products/'
    routes[cddis.DEFAULT_MIRROR_URL] = (200, GZ)
    assert cddis.CDDISDownloader(str(tmp_path)).download_latest_rapid_dcb(max_days_ago=2)
    assert log[0].startswith(cddis.DEFAULT_MIRROR_URL)


def test_empty_mirror_url_means_cddis_only(net, tmp_path, monkeypatch):
    """bias_mirror_url = "" in the config (or an empty variable) turns the mirror off."""
    routes, log = net
    monkeypatch.delenv('GNSS_BIAS_MIRROR_URL')
    routes[CDDIS] = (200, GZ)
    assert cddis.CDDISDownloader(str(tmp_path)).download_latest_rapid_dcb(max_days_ago=2, mirror_url='')
    assert all(u.startswith(CDDIS) for u in log)
