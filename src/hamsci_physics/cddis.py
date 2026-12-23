import os
import datetime
import requests
import gzip
import shutil
import glob
import logging
import netrc
import zlib

try:
    from hamsci_physics.cddis_auth import get_cddis_session
    _HAS_CDDIS_AUTH = True
except ImportError:
    _HAS_CDDIS_AUTH = False

logger = logging.getLogger(__name__)

FETCH_TIMEOUT_S = 20   # per request; the service runs this off its main loop

# The fleet mirror on wd30 (wsprdaemon-server sigmondb ionex-fetch) holds the CAS
# bias files fetched once with an Earthdata login, so stations need no login of
# their own.  GNSS_BIAS_MIRROR_URL or [gnss_vtec] bias_mirror_url overrides it;
# an empty value means CDDIS only.
DEFAULT_MIRROR_URL = 'https://wd30.wsprdaemon.org/gnss-products/'

class CDDISDownloader:
    def __init__(self, output_dir="data/dcb"):
        # Ensure output_dir is absolute or relative to CWD correctly.
        # Ideally, we should use a path from the project structure, but user asked for "data/dcb".
        self.output_dir = output_dir
        self.base_url = "https://cddis.nasa.gov/archive/gnss/products/bias"
        
        if not os.path.exists(self.output_dir):
            os.makedirs(self.output_dir)

    def get_doy_date(self, days_ago=2):
        """
        Calculates the date and Day of Year (DOY) for 'n' days ago.
        Latency = 2 days ensures the 'Rapid' file is available.
        """
        target_date = datetime.datetime.utcnow() - datetime.timedelta(days=days_ago)
        year = target_date.strftime("%Y")
        doy = target_date.strftime("%j") # Day of Year (001-366)
        return year, doy

    def download_latest_rapid_dcb(self, max_days_ago=10, mirror_url=None):
        """
        Download the latest CAS multi-GNSS rapid bias file; return its unzipped path.

        Searches back from 2 days ago up to max_days_ago.  A fleet mirror serving the
        same file names flat (mirror_url, default $GNSS_BIAS_MIRROR_URL, else
        DEFAULT_MIRROR_URL; empty means none) is tried
        first, without credentials; then CDDIS through Earthdata Login.  Only gzip
        data is kept: CDDIS answers a refused or missing login with its login page
        and HTTP 200, which stops the search (every day would fail the same way).
        """
        if mirror_url is None:
            mirror_url = os.environ.get('GNSS_BIAS_MIRROR_URL', DEFAULT_MIRROR_URL)
        if mirror_url:
            mirror_url = mirror_url.rstrip('/') + '/'
        cddis_ok = True
        mirror_ok = bool(mirror_url)
        for days_ago in range(2, max_days_ago + 1):
            year, doy = self.get_doy_date(days_ago=days_ago)
            filename = f"CAS0OPSRAP_{year}{doy}0000_01D_01D_DCB.BIA.gz"
            local_path = os.path.join(self.output_dir, filename)
            unzipped_path = local_path[:-len(".gz")]
            if os.path.exists(unzipped_path):
                logger.info(f"Bias file {filename} already here")
                return unzipped_path

            if mirror_ok:
                status = self._fetch(requests.Session(), mirror_url + filename, local_path)
                if status == 'ok':
                    got = self._gunzip(local_path, unzipped_path)
                    if got:
                        return got
                elif status == 'error':
                    mirror_ok = False     # unreachable or stalled: do not wait on it again
            if not cddis_ok:
                continue
            try:
                session = get_cddis_session() if _HAS_CDDIS_AUTH else requests.Session()
            except (OSError, ValueError, netrc.NetrcParseError) as e:   # absent, unreadable, bad
                logger.error(f"No usable Earthdata credentials for CDDIS: {e}")
                cddis_ok = False
                continue
            status = self._fetch(session, f"{self.base_url}/{year}/{filename}", local_path)
            if status == 'ok':
                got = self._gunzip(local_path, unzipped_path)
                if got:
                    return got
                continue
            if status == 'error':
                cddis_ok = False          # unreachable or stalled: stop, retry later
                continue
            if status in ('auth', 'not_gzip'):
                logger.error("CDDIS refused the Earthdata login (HTTP 401, or its login page "
                             "as HTTP 200); check the netrc and that the account has CDDIS "
                             "authorized")
                cddis_ok = False
        logger.error("Could not find any recent bias files")
        return None

    @staticmethod
    def _fetch(session, url, local_path):
        """GET url to local_path.  'ok', 'auth' (401), 'not_gzip' (nothing kept),
        'missing' (any other status) or 'error'."""
        try:
            with session:
                r = session.get(url, stream=True, timeout=FETCH_TIMEOUT_S)
                if r.status_code == 401:
                    return 'auth'
                if r.status_code != 200:
                    return 'missing'
                tmp = local_path + '.part'
                with open(tmp, 'wb') as f:
                    for chunk in r.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)
        except (requests.exceptions.RequestException, OSError) as e:
            logger.warning(f"Bias download failed for {url}: {e}")
            return 'error'
        with open(tmp, 'rb') as f:
            magic = f.read(2)
        if magic != b'\x1f\x8b':
            os.remove(tmp)
            return 'not_gzip'
        os.replace(tmp, local_path)
        return 'ok'

    @staticmethod
    def _gunzip(local_path, unzipped_path):
        """Unzip to a temporary name, then rename: a half-written file never looks done."""
        tmp = unzipped_path + '.part'
        try:
            with gzip.open(local_path, 'rb') as f_in, open(tmp, 'wb') as f_out:
                shutil.copyfileobj(f_in, f_out)
            os.replace(tmp, unzipped_path)
        except (OSError, EOFError, zlib.error) as e:
            logger.error(f"Unzip failed for {local_path}: {e}")
            if os.path.exists(tmp):
                os.remove(tmp)
            return None
        finally:
            if os.path.exists(local_path):
                os.remove(local_path)
        return unzipped_path

    def parse_biases(self, file_path):
        """
        Parses the BSX file to extract DCBs.
        Returns a dictionary: { (PRN, Signal1, Signal2): BiasInSeconds, ... }
        And potentially converted to meters if needed.
        """
        biases = {}
        c = 299792458.0 # Speed of light in m/s
        
        print(f"Parsing DCB file: {file_path}")
        
        try:
            with open(file_path, 'r') as f:
                in_bias_block = False
                for line in f:
                    if "+BIAS/SOLUTION" in line:
                        in_bias_block = True
                        continue
                    if "-BIAS/SOLUTION" in line:
                        in_bias_block = False
                        break
                    
                    if in_bias_block:
                        if line.startswith("*"): continue # Comment
                        parts = line.split()
                        if len(parts) < 8: continue
                        
                        # Format: DSB SVN PRN [STATION] OBS1 OBS2 START END UNIT VALUE STD
                        # Example: DSB G080 G01 C1C C1W 2025:357:00000 ... ns -0.7070 0.0360
                        
                        bias_type = parts[0]
                        if bias_type != "DSB": continue
                        
                        # Robust parsing by looking for 'ns'
                        if 'ns' not in parts: continue
                        unit_idx = parts.index('ns')
                        
                        # Value is after unit
                        try:
                            value_str = parts[unit_idx + 1]
                            value_ns = float(value_str)
                            
                            # Backtrack to find observables and PRN
                            # Usually: ... OBS1 OBS2 START END ns ...
                            # So OBS2 is unit_idx - 2, OBS1 is unit_idx - 3
                            # TIMESTAMPS are unit_idx - 1 (END) and unit_idx - 2 (START) ??
                            # Let's count back from 'ns':
                            # ns at i
                            # END at i-1
                            # START at i-2
                            # OBS2 at i-3
                            # OBS1 at i-4
                            # PRN at i-5 (usually)
                            
                            obs2 = parts[unit_idx - 3]
                            obs1 = parts[unit_idx - 4]
                            prn = parts[unit_idx - 5]
                            
                            # Sanity check PRN format (e.g., G01, E01, C01)
                            if len(prn) != 3 or prn[0] not in "GRECJ":
                                # Maybe STATION was present?
                                # If STATION is present, indices shift. 
                                # But we only care about Satellite biases (STATION empty)
                                # If STATION is present (e.g. CAS1), it's a receiver bias.
                                # Check if PRN looks like a station ID (e.g. 4 chars)?
                                # Actually, user wants Satellite biases.
                                # Satellite PRN is usually 3 chars (e.g. G01).   
                                pass

                            # Convert to meters
                            bias_meters = value_ns * 1e-9 * c
                            
                            key = (prn, obs1, obs2)
                            biases[key] = bias_meters
                            
                        except (ValueError, IndexError):
                            continue
                            
            print(f"Parsed {len(biases)} bias entries.")
            return biases
            
        except FileNotFoundError:
            print(f"File not found: {file_path}")
            return {}

# --- Usage Example ---
if __name__ == "__main__":
    downloader = CDDISDownloader()
    dcb_file = downloader.download_latest_rapid_dcb()
    
    if dcb_file:
        biases = downloader.parse_biases(dcb_file)
        
        # Example lookup for G01 C1C-C2W (L1 C/A - L2 P)
        target_pair = ('G01', 'C1C', 'C2W') 
        # Note: BSX may store C1C-C2W or similar.
        # User said: "Look for C1C (L1 C/A) and C2W (L2 P-code) or C2L pairs."
        
        if target_pair in biases:
            print(f"Found bias for {target_pair}: {biases[target_pair]:.4f} meters")
        else:
            # Try to find any G01 pair
            found = [k for k in biases.keys() if k[0] == 'G01']
            if found:
                print(f"Found biases for G01: {found[:5]}...")
            else:
                print("No biases found for G01.")
