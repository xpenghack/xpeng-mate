"""Tests for direct local vehicle telemetry ingest (G6 Hub / T4G -> XPengMate)."""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from xpengmate import pg_sync, server
from xpengmate.local_ingest import MAX_INGEST_BODY_BYTES, ingest_local_payload, sanitize_float, sanitize_int
from xpengmate.storage import Database


class TestSanitizers(unittest.TestCase):
    def test_ecu_sleep_sentinels_are_filtered(self):
        for bad in (255, 1023, 2047, 4095, 65535, 6553.5, 25.5, float("nan"), float("inf")):
            self.assertIsNone(sanitize_float(bad), f"expected None for {bad!r}")
        for bad_i in (255, 1023, 2047, 4095, 65535, True, "bad"):
            self.assertIsNone(sanitize_int(bad_i), f"expected None for {bad_i!r}")

        self.assertAlmostEqual(sanitize_float(98.9, lo=1.0, hi=120.0), 98.9)
        self.assertEqual(sanitize_int(17, lo=0, hi=2000), 17)
        self.assertIsNone(sanitize_float(-5.0, lo=0.0, hi=100.0))


class TestLocalIngestStorageAndServer(unittest.TestCase):
    def _sample_payload(self, ts: float = 1_766_800_000.0, **overrides):
        base = {
            "vin": "SYNTH-G6-LOCAL001",
            "source": "g6-hub",
            "vehicle_type_code": "F30",
            "observed_at": ts,
            "odometer_km": 23972,
            "soc_hv": 62.5,
            "soh_display": 100.0,
            "soh_calc": 100.0,
            "soh_nvm": 98.9,
            "cell_max_mv": 3595,
            "cell_min_mv": 3578,
            "cell_diff_mv": 17,
            "temp_max_c": 14,
            "temp_min_c": 12,
            "pack_volt": 540.2,
            "insulation_kohm": 18930,
            "volt_12v": 13.8,
            "soc_12v": 78,
            "emmc_life": 11,
            "dtc_active_count": 0,
            "tires": {"fl": 250, "fr": 248, "rl": 252, "rr": 251},
        }
        base.update(overrides)
        return base

    def test_ingest_persists_state_tires_and_bms_with_dedup(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "mate.db"
            r1 = ingest_local_payload(db_path, self._sample_payload(1_766_800_000.0))
            self.assertTrue(r1["ok"])
            self.assertTrue(r1["state_inserted"])
            self.assertTrue(r1["bms_inserted"])
            self.assertFalse(r1["deduplicated"])
            self.assertTrue(r1["tires_updated"])

            # Unchanged values within min_interval_s -> deduplicated
            r2 = ingest_local_payload(db_path, self._sample_payload(1_766_800_120.0))
            self.assertTrue(r2["ok"])
            self.assertFalse(r2["state_inserted"])
            self.assertFalse(r2["bms_inserted"])
            self.assertTrue(r2["deduplicated"])

            # Meaningful change (cell_diff_mv +5 mV, soc_hv +2%) -> inserted
            r3 = ingest_local_payload(
                db_path,
                self._sample_payload(1_766_800_240.0, soc_hv=64.5, cell_diff_mv=22),
            )
            self.assertTrue(r3["state_inserted"])
            self.assertTrue(r3["bms_inserted"])

            # Verify /api/status surfaces latest_local_bms and respects redact=True
            plain = server.build_status_payload(db_path, redact=False)
            self.assertEqual(len(plain["vehicles"]), 1)
            v = plain["vehicles"][0]
            self.assertEqual(v["local_bms_count"], 2)
            self.assertAlmostEqual(v["latest_local_bms"]["soh_nvm"], 98.9)
            self.assertEqual(v["latest_local_bms"]["cell_diff_mv"], 22)
            self.assertAlmostEqual(v["latest_state"]["tires"]["fl"], 250.0)

            redacted = server.build_status_payload(db_path, redact=True)
            self.assertEqual(redacted["vehicles"][0]["vin"], "SYNT***L001")
            self.assertAlmostEqual(redacted["vehicles"][0]["latest_local_bms"]["soh_nvm"], 98.9)

            # Verify pg_sync knows local_bms_samples
            conn = sqlite3.connect(str(db_path))
            try:
                spec = pg_sync.SPECS_BY_NAME["local_bms_samples"]
                info = pg_sync.table_range(conn, spec)
                self.assertTrue(info["present"])
                self.assertEqual(info["count"], 2)
            finally:
                conn.close()

    def test_sentinel_values_in_payload_are_nulled(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "mate.db"
            payload = self._sample_payload(
                soh_nvm=6553.5,
                cell_diff_mv=65535,
                volt_12v=25.5,
                soc_12v=255,
            )
            ingest_local_payload(db_path, payload)
            db = Database(db_path, read_only=True)
            try:
                row = db.latest_local_bms("SYNTH-G6-LOCAL001")
                self.assertIsNotNone(row)
                self.assertIsNone(row["soh_nvm"])
                self.assertIsNone(row["cell_diff_mv"])
                self.assertIsNone(row["volt_12v"])
                self.assertIsNone(row["soc_12v"])
                # Valid fields still stored
                self.assertAlmostEqual(row["soh_display"], 100.0)
            finally:
                db.close()

    def test_post_dispatch_auth_and_size_guards(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "mate.db"
            raw = json.dumps(self._sample_payload()).encode("utf-8")

            # Disabled by default -> 403
            code, _, _ = server.dispatch_post_request(db_path, "/api/ingest/local", raw)
            self.assertEqual(code, 403)

            # Wrong or missing token -> 401
            code, _, _ = server.dispatch_post_request(
                db_path, "/api/ingest/local", raw, ingest_token="lan-secret-123"
            )
            self.assertEqual(code, 401)
            code, _, _ = server.dispatch_post_request(
                db_path,
                "/api/ingest/local",
                raw,
                headers={"Authorization": "Bearer wrong"},
                ingest_token="lan-secret-123",
            )
            self.assertEqual(code, 401)

            # Correct Bearer token -> 200
            code, _, body = server.dispatch_post_request(
                db_path,
                "/api/ingest/local",
                raw,
                headers={"Authorization": "Bearer lan-secret-123"},
                ingest_token="lan-secret-123",
            )
            self.assertEqual(code, 200)
            self.assertTrue(json.loads(body)["ok"])

            # Oversized payload -> 413
            code, _, _ = server.dispatch_post_request(
                db_path,
                "/api/ingest/local",
                b"x" * (MAX_INGEST_BODY_BYTES + 1),
                allow_local_ingest=True,
            )
            self.assertEqual(code, 413)

    def test_http_handler_post_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "mate.db"
            httpd = server.build_server(
                db_path, host="127.0.0.1", port=0, ingest_token="unit-tok"
            )
            try:
                body = json.dumps(self._sample_payload()).encode("utf-8")
                req = (
                    b"POST /api/ingest/local HTTP/1.1\r\n"
                    b"Host: localhost\r\n"
                    b"Content-Type: application/json\r\n"
                    b"X-Ingest-Token: unit-tok\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                    + body
                )

                class _FakeSock:
                    def __init__(self, data: bytes) -> None:
                        self._in = io.BytesIO(data)
                        self.out = io.BytesIO()

                    def makefile(self, mode: str, *args, **kwargs):
                        return self._in if "r" in mode else self.out

                    def sendall(self, data: bytes) -> None:
                        self.out.write(data)

                    def close(self) -> None:
                        return None

                sock = _FakeSock(req)
                httpd.RequestHandlerClass(sock, ("127.0.0.1", 0), httpd)
                header, resp_body = sock.out.getvalue().decode("utf-8").split("\r\n\r\n", 1)
                self.assertIn("200 OK", header)
                self.assertTrue(json.loads(resp_body)["bms_inserted"])
            finally:
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
