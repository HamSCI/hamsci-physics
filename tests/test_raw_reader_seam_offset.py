"""The GRAPE raw reader carries the sidecar's seam_label_offset_ns.

The reader does not shift slices by it: at 10 Hz output a few-ms drift
sits well inside one output sample.  It only passes the value through.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

SRC_DIR = str(Path(__file__).resolve().parent.parent / "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from hamsci_physics.grape.raw_reader import RawBinaryReader  # noqa: E402

SAMPLE_RATE = 24000
CHUNK_TS = 1745798400


def _build(root: Path, extra: dict) -> RawBinaryReader:
    day_dir = root / "raw_buffer" / "WWV_10000" / "20250428"
    day_dir.mkdir(parents=True)
    n = SAMPLE_RATE * 120
    (day_dir / f"{CHUNK_TS}.bin").write_bytes(
        np.arange(n, dtype=np.float32).astype(np.complex64).tobytes())
    sidecar = {"sample_rate": SAMPLE_RATE, "file_duration_sec": 120}
    sidecar.update(extra)
    (day_dir / f"{CHUNK_TS}.json").write_text(json.dumps(sidecar))
    return RawBinaryReader(root, "WWV 10000",
                           hot_buffer_root=root / "no-hot")


class SeamLabelOffsetTests(unittest.TestCase):
    def test_read_minute_metadata_carries_seam_label_offset(self):
        with tempfile.TemporaryDirectory() as d:
            reader = _build(Path(d), {"seam_label_offset_ns": 1_500_000})
            samples, meta = reader.read_minute(CHUNK_TS + 60)
            self.assertEqual(samples.shape, (SAMPLE_RATE * 60,))
            self.assertEqual(meta["seam_label_offset_ns"], 1_500_000)
            # Unshifted slice: minute 2 starts at sample 60 * 24000.
            self.assertEqual(samples[0].real, 1_440_000)
            self.assertEqual(samples[-1].real, 2_879_999)

    def test_sidecar_without_key_still_reads(self):
        with tempfile.TemporaryDirectory() as d:
            reader = _build(Path(d), {})
            samples, meta = reader.read_minute(CHUNK_TS + 60)
            self.assertEqual(samples.shape, (SAMPLE_RATE * 60,))
            self.assertNotIn("seam_label_offset_ns", meta)


if __name__ == "__main__":
    unittest.main()
