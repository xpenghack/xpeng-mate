"""Security & concurrency hardening regression tests (P0-1..P0-6 + P1s)."""

from __future__ import annotations

import base64
import concurrent.futures
import csv
import io
import json
import os
import stat
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from xpengmate import cloud_live, export, gb32960, live_ui, local_ingest, server, track_export, webreport
from xpengmate.auth.refresh import SessionLifecycle
from xpengmate.errors import ProtocolError
from xpengmate.models import Trip, Vehicle, VehicleState
from xpengmate.storage import Database


class _RecordingSock:
    """Fake socket supporting settimeout() to verify Slowloris socket hardening."""

    def __init__(self, data: bytes) -> None:
        self._in = io.BytesIO(data)
        self.out = io.BytesIO()
        self.timeout_set: float | None = None
        self.closed = False

    def settimeout(self, value: float) -> None:
        self.timeout_set = value

    def makefile(self, mode: str, *args, **kwargs):
        return self._in if "r" in mode else self.out

    def sendall(self, data: bytes) -> None:
        self.out.write(data)

    def close(self) -> None:
        self.closed = True


class _FakeMqttSock:
    """Minimal byte-stream socket for MQTT packet framing tests."""

    def __init__(self, stream: bytes) -> None:
        self._buf = memoryview(stream)
        self._pos = 0
        self.max_recv_req = 0

    def recv(self, n: int) -> bytes:
        self.max_recv_req = max(self.max_recv_req, n)
        if self._pos >= len(self._buf):
            return b""
        chunk = bytes(self._buf[self._pos : self._pos + n])
        self._pos += len(chunk)
        return chunk


def _build_gb_frame_with_bcc(
    *,
    vin: str = "SYNTH_SEC_GB01",
    cells_subsystems: list[tuple[int, list[int]]] | None = None,
    probes: list[int] | None = None,
    bcc_override: int | None = None,
) -> bytes:
    body = bytearray([26, 12, 29, 10, 0, 0])
    # 0x01 vehicle block (20 bytes)
    body.append(0x01)
    body += bytes([1, 3, 1])
    body += struct.pack(">H", 0)
    body += struct.pack(">I", 123450)
    body += struct.pack(">H", 5800)
    body += struct.pack(">H", 10000)
    body += bytes([72, 1, 0x0F])
    body += struct.pack(">H", 15000)
    body += bytes([0, 0])

    if cells_subsystems is not None:
        body.append(0x08)
        body.append(len(cells_subsystems))
        for sub_idx, (start_idx, cell_list) in enumerate(cells_subsystems, start=1):
            body += bytes([sub_idx])
            body += struct.pack(">H", 5800)
            body += struct.pack(">H", 10000)
            body += struct.pack(">H", len(cell_list))
            body += struct.pack(">H", start_idx)
            body += bytes([len(cell_list)])
            for mv in cell_list:
                body += struct.pack(">H", mv)

    if probes is not None:
        body.append(0x09)
        body.append(1)
        body += bytes([1]) + struct.pack(">H", len(probes))
        body += bytes(t + 40 for t in probes)

    hdr = bytearray(b"##")
    hdr += bytes([0x02, 0xFE])
    hdr += vin.encode("ascii")[:17].ljust(17, b"0")
    hdr.append(0x01)
    hdr += struct.pack(">H", len(body))
    frame_no_bcc = bytes(hdr + body)
    bcc = (
        bcc_override
        if bcc_override is not None
        else gb32960.compute_gb32960_bcc(frame_no_bcc, len(body))
    )
    return frame_no_bcc + bytes([bcc])


class TestP01XssSanitizationAndCsp(unittest.TestCase):
    def test_live_ui_has_zero_innerhtml_and_uses_safe_dom_apis(self) -> None:
        doc = live_ui.render_live_cockpit_html()
        self.assertNotIn("innerHTML", doc)
        self.assertIn("document.createElement", doc)
        self.assertIn(".textContent", doc)
        self.assertNotIn("http://", doc)
        self.assertNotIn("https://", doc)

    def test_local_ingest_rejects_xss_vins_and_strips_html_in_labels(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "sec.db"
            for bad_vin in (
                "<img src=x>",
                'VIN"onload=1',
                "VIN'alert(1)",
                "A&B<C>D",
                "VIN WITH SPACE",
                "ab",
            ):
                with self.assertRaises(ValueError, msg=f"should reject {bad_vin!r}"):
                    local_ingest.ingest_local_payload(db_path, {"vin": bad_vin, "soc_hv": 50})

            res = local_ingest.ingest_local_payload(
                db_path,
                {
                    "vin": "SYNTH_SEC_001",
                    "vehicle_type_code": "CUSTOM99",
                    "vehicle_type_name": '<img src=x onerror="alert(1)">G6 Pro',
                    "plate_no": '<b>PLATE-99</b>',
                    "soc_hv": 68,
                },
            )
            self.assertTrue(res["ok"])
            db = Database(db_path, read_only=True)
            try:
                veh = db.vin("SYNTH_SEC_001")
                self.assertIsNotNone(veh)
                for field in ("vehicle_type_name", "plate_no"):
                    val = veh[field] or ""
                    for ch in ("<", ">", '"', "'", "&"):
                        self.assertNotIn(ch, val)
            finally:
                db.close()

    def test_server_emits_csp_headers_for_html_and_api_routes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "sec.db"
            db = Database(db_path)
            db.upsert_vehicle(Vehicle(vin="SYNTH_SEC_001", vehicle_type_code="F30"))
            db.close()

            httpd = server.build_server(db_path, host="127.0.0.1", port=0)
            try:
                for path, expected_csp in (
                    ("/", "script-src 'none'"),
                    ("/live", "script-src 'unsafe-inline'"),
                    ("/api/status", "default-src 'none'"),
                ):
                    sock = _RecordingSock(f"GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode("ascii"))
                    httpd.RequestHandlerClass(sock, ("127.0.0.1", 0), httpd)
                    headers_part = sock.out.getvalue().decode("utf-8").split("\r\n\r\n", 1)[0]
                    self.assertIn("Content-Security-Policy:", headers_part)
                    self.assertIn(expected_csp, headers_part)
                    self.assertIn("Referrer-Policy: no-referrer", headers_part)
            finally:
                httpd.server_close()


class TestP02RedactBypassAndVinOracle(unittest.TestCase):
    def _seed_db(self, db_path: Path) -> None:
        db = Database(db_path)
        try:
            db.upsert_vehicle(
                Vehicle(
                    vin="SYNTH_SEC_LONG01",
                    vehicle_type_code="F30",
                    vehicle_type_name="G6",
                    plate_no="TEST-SEC-PLATE",
                )
            )
            db.upsert_vehicle(Vehicle(vin="SYNTH_SEC_LONG02"))
            db.add_state(
                "SYNTH_SEC_LONG01",
                VehicleState(battery_soc=75.0, total_mileage=1000.0, available_distance=350.0),
                observed_at=1_770_000_000.0,
            )
            db.upsert_trip(
                "SYNTH_SEC_LONG01",
                Trip(
                    trip_id=101,
                    start_ts_ms=1_770_000_000_000,
                    end_ts_ms=1_770_001_000_000,
                    drive_mileage=12.0,
                    track_points=[
                        {"x": 120.1, "y": 30.1},
                        {"x": 120.2, "y": 30.2},
                        {"x": 120.3, "y": 30.3},
                    ],
                ),
                detail=True,
            )
        finally:
            db.close()

    def test_root_route_honors_redact_and_preserves_offline_purity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "secret_dir_name.db"
            self._seed_db(db_path)

            code, ctype, raw = server.dispatch_request(db_path, "/?days=0", redact=True)
            self.assertEqual(code, 200)
            self.assertIn("text/html", ctype)
            doc = raw.decode("utf-8")

            # Raw sensitive values must not leak
            self.assertNotIn("SYNTH_SEC_LONG01", doc)
            self.assertNotIn("SYNTH_SEC_LONG02", doc)
            self.assertNotIn("TEST-SEC-PLATE", doc)
            self.assertNotIn("secret_dir_name.db", doc)
            self.assertNotIn("trip_track_points · 共", doc)

            # Masked VIN and redaction notice appear
            self.assertIn("SYNT***NG01", doc)
            self.assertIn("SYNT***NG02", doc)
            self.assertIn("已脱敏隐藏", doc)

            # Offline static contract preserved
            self.assertNotIn("<script", doc)
            self.assertNotIn("http://", doc)
            self.assertNotIn("https://", doc)
            self.assertNotIn("url(", doc)

            # Default redact=False still shows full data including GPS track SVG
            code_p, _, raw_p = server.dispatch_request(db_path, "/?days=0", redact=False)
            self.assertEqual(code_p, 200)
            plain = raw_p.decode("utf-8")
            self.assertIn("SYNTH_SEC_LONG01", plain)
            self.assertIn("TEST-SEC-PLATE", plain)
            self.assertIn("secret_dir_name.db", plain)
            self.assertIn("trip_track_points · 共 3 个轨迹点", plain)

    def test_empty_db_html_hides_path_when_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "hidden_path_file.db"
            code, _, raw = server.dispatch_request(missing, "/", redact=True)
            self.assertEqual(code, 200)
            self.assertNotIn("hidden_path_file.db", raw.decode("utf-8"))

    def test_unknown_vin_returns_404_not_500_oracle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "oracle.db"
            self._seed_db(db_path)
            code, _, raw = server.dispatch_request(db_path, "/?vin=UNKNOWN_VIN_99", redact=True)
            self.assertEqual(code, 404)
            self.assertEqual(json.loads(raw)["error"], "not_found")


class TestP03ServerTimeoutBoundedThreadsAndSingleTripQuery(unittest.TestCase):
    def test_server_sets_socket_timeout_daemon_threads_and_rejects_bad_framing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "srv.db"
            httpd = server.build_server(db_path, host="127.0.0.1", port=0, allow_local_ingest=True)
            try:
                self.assertTrue(httpd.daemon_threads)
                self.assertGreaterEqual(httpd.request_queue_size, 16)

                sock = _RecordingSock(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n")
                httpd.RequestHandlerClass(sock, ("127.0.0.1", 0), httpd)
                self.assertEqual(sock.timeout_set, 15.0)
                self.assertIn(b"200 OK", sock.out.getvalue())

                # Reject chunked Transfer-Encoding on POST
                sock_chunked = _RecordingSock(
                    b"POST /api/ingest/local HTTP/1.1\r\nHost: localhost\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n"
                )
                httpd.RequestHandlerClass(sock_chunked, ("127.0.0.1", 0), httpd)
                self.assertIn(b"400", sock_chunked.out.getvalue())

                # Reject duplicate Content-Length headers
                sock_dup = _RecordingSock(
                    b"POST /api/ingest/local HTTP/1.1\r\nHost: localhost\r\n"
                    b"Content-Length: 2\r\nContent-Length: 2\r\n\r\n{}"
                )
                httpd.RequestHandlerClass(sock_dup, ("127.0.0.1", 0), httpd)
                self.assertIn(b"400", sock_dup.out.getvalue())
            finally:
                httpd.server_close()

    def test_single_trip_export_queries_once_without_full_table_scan(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "tracks.db"
            db = Database(db_path)
            try:
                db.upsert_vehicle(Vehicle(vin="SYNTH_SEC_TRK1"))
                db.upsert_trip(
                    "SYNTH_SEC_TRK1",
                    Trip(
                        trip_id=77,
                        start_ts_ms=1_770_000_000_000,
                        end_ts_ms=1_770_000_600_000,
                        drive_mileage=5.5,
                        start_location="Home\x00Bad",
                        end_location="Work\x07End",
                        track_points=[{"x": 120.1, "y": 30.1}, {"x": 120.2, "y": 30.2}],
                    ),
                    detail=True,
                )
            finally:
                db.close()

            with mock.patch.object(
                Database, "trips", side_effect=AssertionError("must not full-scan trips table")
            ), mock.patch.object(
                server, "fetch_trip_tracks", wraps=track_export.fetch_trip_tracks
            ) as spy_fetch:
                code, _, body = server.dispatch_request(db_path, "/api/trips/77.gpx", redact=False)
                self.assertEqual(code, 200)
                self.assertEqual(spy_fetch.call_count, 1)
                text = body.decode("utf-8")
                self.assertNotIn("\x00", text)
                self.assertNotIn("\x07", text)


class TestP04PiggybackSentinelAndStaleGuards(unittest.TestCase):
    def test_ecu_sleep_sentinels_bools_and_truthy_stale_never_wake(self) -> None:
        classify = server.CloudPiggybackTrigger.classify_wakeup

        # ECU sleep sentinels must NOT trigger wakeups
        for payload in (
            {"gb_stale": False, "speed_kmh": 255},
            {"gb_stale": False, "speed_kmh": 65535},
            {"gb_stale": False, "speed_kmh": 25.5},
            {"gb_stale": False, "pack_current": 65535},
            {"gb_stale": False, "pack_current": 6553.5},
            {"gb_stale": False, "pack_current": 255},
            {"gb_stale": False, "speed_kmh": True, "pack_current": True},
            {"gb_stale": False, "speed_kmh": float("nan"), "pack_current": float("inf")},
            # Truthy gb_stale representations must always suppress wakeups
            {"gb_stale": True, "speed_kmh": 40.0, "charging": True},
            {"gb_stale": 1, "speed_kmh": 40.0, "charging": True},
            {"gb_stale": "true", "dcdc_on": True, "pack_current": 15.0},
            {"gb_stale": "1", "dcdc_on": True},
            {"gb_stale": "yes", "t4g_event": "gb_active"},
            {"gb_stale": False, "charging": "false", "dcdc_on": "0"},
        ):
            self.assertIsNone(classify(payload), f"must not wake on {payload!r}")

        # Genuine wakeups still work
        self.assertEqual(classify({"gb_stale": False, "speed_kmh": 35.0}), "active")
        self.assertEqual(classify({"gb_stale": "false", "pack_current": -12.0}), "active")
        self.assertEqual(classify({"gb_stale": 0, "dcdc_on": True}), "parked")


class TestP05AtomicUpdateEnvHardening(unittest.TestCase):
    def test_ignores_predictable_tmp_symlink_and_enforces_0600(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / "xpeng.env"
            env_path.write_text("FOO='old'\n", encoding="utf-8")
            victim = Path(td) / "victim.txt"
            victim.write_text("DO_NOT_TOUCH", encoding="utf-8")
            # Pre-plant predictable .env.tmp symlink
            pred_tmp = env_path.with_suffix(env_path.suffix + ".tmp")
            os.symlink(victim, pred_tmp)

            cloud_live.atomic_update_env(env_path, {"FOO": "rotated_val"})
            self.assertEqual(victim.read_text(encoding="utf-8"), "DO_NOT_TOUCH")
            self.assertEqual(stat.S_IMODE(os.stat(env_path).st_mode), 0o600)
            self.assertEqual(cloud_live.load_env_file(env_path)["FOO"], "rotated_val")

    def test_rejects_newlines_and_escapes_single_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / "xpeng.env"
            with self.assertRaises(ValueError):
                cloud_live.atomic_update_env(env_path, {"FOO": "val\nEVIL=1"})
            with self.assertRaises(ValueError):
                cloud_live.atomic_update_env(env_path, {"FOO": "val\rEVIL=1"})
            with self.assertRaises(ValueError):
                cloud_live.atomic_update_env(env_path, {"BAD=KEY": "val"})

            cloud_live.atomic_update_env(env_path, {"QUOTED": "a'b\"c$d"})
            loaded = cloud_live.load_env_file(env_path)
            self.assertEqual(loaded["QUOTED"], "a'b\"c$d")


class TestP06MqttVarintAndSizeCap(unittest.TestCase):
    def test_rejects_overlong_varint_and_oversized_packet_before_alloc(self) -> None:
        # 5 continuation bytes (>4-byte MQTT 3.1.1 varint limit)
        sock_inf = _FakeMqttSock(bytes([0x30, 0x80, 0x80, 0x80, 0x80, 0x01]))
        with self.assertRaises(ProtocolError):
            cloud_live._mqtt_recv_packet(sock_inf)

        # Valid 4-byte varint claiming 2 MiB (> 1 MiB cap) must fail before reading payload
        huge_len = 2 * 1024 * 1024
        sock_huge = _FakeMqttSock(bytes([0x30]) + cloud_live._mqtt_varint(huge_len))
        with self.assertRaises(ProtocolError):
            cloud_live._mqtt_recv_packet(sock_huge)
        self.assertLessEqual(sock_huge.max_recv_req, 1)

        # Normal packet still parses cleanly
        pkt = cloud_live._mqtt_packet(2, 0, b"\x00\x00")
        ptype, flags, body = cloud_live._mqtt_recv_packet(_FakeMqttSock(pkt))
        self.assertEqual((ptype, flags, body), (2, 0, b"\x00\x00"))


class TestP1HardeningFixes(unittest.TestCase):
    def test_p1_open_charging_session_no_stale_lastrowid_and_concurrent_safe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "chg.db"
            db = Database(db_path)
            try:
                vin = "SYNTH_SEC_CHG1"
                db.upsert_vehicle(Vehicle(vin=vin))
                # First open & close a charging session at t=1000
                sid1 = db.open_charging_session(vin, 1000.0, 20.0)
                self.assertEqual(sid1, 1)
                db.update_charging_session(sid1, soc=80.0, close=True, ended_at=2000.0)

                # Insert 10 vehicle_states rows so sqlite3 last_insert_rowid() advances to 10
                for i in range(10):
                    db.add_state(vin, VehicleState(battery_soc=50.0 + i), observed_at=3000.0 + i)

                # Now re-open with duplicate (vin, started_at=1000.0): INSERT OR IGNORE skips
                # Must return sid1 (1), NEVER stale vehicle_states lastrowid (10)!
                sid_dup = db.open_charging_session(vin, 1000.0, 20.0)
                self.assertEqual(sid_dup, sid1)

                # Backfilled out-of-order BMS sample (older timestamp) must NOT be dropped
                ins_new, _ = db.add_local_bms_sample(
                    vin, {"soc_hv": 70.0, "cell_diff_mv": 18}, observed_at=5000.0, min_interval_s=1800.0
                )
                ins_old, _ = db.add_local_bms_sample(
                    vin, {"soc_hv": 70.0, "cell_diff_mv": 18}, observed_at=4000.0, min_interval_s=1800.0
                )
                self.assertTrue(ins_new)
                self.assertTrue(ins_old)
            finally:
                db.close()

            # Concurrent open_charging_session threads observe a single open session ID
            def _open(_i: int) -> int | None:
                conn = Database(db_path)
                try:
                    return conn.open_charging_session("SYNTH_SEC_CHG2", 9000.0, 30.0)
                finally:
                    conn.close()

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                ids = list(pool.map(_open, range(8)))
            self.assertEqual(len(set(ids)), 1)

    def test_p1_secret_repr_redaction(self) -> None:
        acct = cloud_live.MqttAccount(
            client_id="cid1",
            username="usr1",
            password="SUPER_SECRET_MQTT_PW",
            server_ssl="ssl://broker.example:8883",
        )
        self.assertNotIn("SUPER_SECRET_MQTT_PW", repr(acct))

        sess = SessionLifecycle(
            access_token="SECRET_ACCESS_TOK_XYZ",
            refresh_token="SECRET_REFRESH_TOK_XYZ",
        )
        self.assertNotIn("SECRET_ACCESS_TOK_XYZ", repr(sess))
        self.assertNotIn("SECRET_REFRESH_TOK_XYZ", repr(sess))

    def test_p1_csv_formula_neutralization_and_atomic_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            csv_path = Path(td) / "out.csv"
            rows = [
                {
                    "name": "=CMD|' /C calc'!A0",
                    "plus": "+2+3",
                    "at": "@SUM(1+1)",
                    "neg_formula": "-1+1",
                    "neg_num": "-12.5",
                    "tab": "\t=1",
                    "normal": "TEST-PLATE-01",
                }
            ]
            cols = ["name", "plus", "at", "neg_formula", "neg_num", "tab", "normal"]
            export.write_csv(rows, cols, csv_path)
            with csv_path.open(encoding="utf-8", newline="") as fh:
                got = next(csv.DictReader(fh))
            self.assertEqual(got["name"], "'=CMD|' /C calc'!A0")
            self.assertEqual(got["plus"], "'+2+3")
            self.assertEqual(got["at"], "'@SUM(1+1)")
            self.assertEqual(got["neg_formula"], "'-1+1")
            self.assertEqual(got["neg_num"], "-12.5")
            self.assertEqual(got["tab"], "'\t=1")
            self.assertEqual(got["normal"], "TEST-PLATE-01")

            json_path = Path(td) / "out.json"
            export.write_json({"ok": True}, json_path)
            self.assertEqual(json.loads(json_path.read_text(encoding="utf-8")), {"ok": True})

    def test_p1_gb32960_bcc_checksum_cap_cursor_and_cell_alignment(self) -> None:
        # 1. Valid BCC passes strict verify_checksum=True
        valid_frame = _build_gb_frame_with_bcc(
            cells_subsystems=[(1, [3950, 0xFFFF, 3940, 3930])],
            probes=[15, 16, 17],
        )
        parsed = gb32960.parse_gb32960_raw(valid_frame, verify_checksum=True)
        self.assertIsNotNone(parsed)
        self.assertTrue(parsed["checksum_valid"])
        # Cell #2 invalid (0xFFFF) preserved as None so cell #3/#4 indices never shift!
        self.assertEqual(parsed["cells_mv"], [3950, None, 3940, 3930])
        self.assertEqual(parsed["probes_c"], [15, 16, 17])

        # 2. Corrupted non-zero BCC rejected even under default verify_checksum=False
        good_bcc = valid_frame[-1]
        bad_bcc = 0x01 if good_bcc != 0x01 else 0x02
        corrupted = valid_frame[:-1] + bytes([bad_bcc])
        self.assertIsNone(gb32960.parse_gb32960_raw(corrupted))
        self.assertIsNone(gb32960.parse_gb32960_raw(corrupted, verify_checksum=True))

        # 3. 0x00 placeholder rejected when verify_checksum=True (if true BCC != 0)
        if good_bcc != 0:
            zero_bcc = valid_frame[:-1] + b"\x00"
            self.assertIsNone(gb32960.parse_gb32960_raw(zero_bcc, verify_checksum=True))

        # 4. Invalid non-Base64 text rejected strictly
        b64_good = base64.b64encode(valid_frame).decode("ascii")
        self.assertIsNone(gb32960.parse_gb32960_b64_line("!!!NOT_BASE64!!!" + b64_good))

        # 5. Multi-subsystem 0x08 exceeding MAX_GB32960_CELLS must NOT desync trailing 0x09
        big_subsystems = [
            (1, [3900] * 255),
            (256, [3910] * 255),
            (511, [3920] * 20),  # exceeds MAX_GB32960_CELLS (512)
        ]
        capped_frame = _build_gb_frame_with_bcc(
            cells_subsystems=big_subsystems,
            probes=[20, 21, 22, 23],
        )
        parsed_cap = gb32960.parse_gb32960_raw(capped_frame, verify_checksum=True)
        self.assertIsNotNone(parsed_cap)
        self.assertEqual(len(parsed_cap["cells_mv"]), gb32960.MAX_GB32960_CELLS)
        self.assertEqual(parsed_cap["probes_c"], [20, 21, 22, 23])

        # 6. Downstream cell health/report/diff handle None cell slots without crashing
        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / "cells.db")
            try:
                db.upsert_vehicle(Vehicle(vin="SYNTH_SEC_CELL1", vehicle_type_code="F30"))
                snap1 = gb32960._cell_snapshot_record(parsed)
                self.assertIsNotNone(snap1)
                # cell #4 is 3930 mV (min) -> must report index 4, NOT shifted index 3!
                self.assertEqual(snap1["cell_min_idx"], 4)
                db.add_gb32960_cell_snapshot("SYNTH_SEC_CELL1", snap1, observed_at=1_770_000_000.0)
                db.add_gb32960_cell_snapshot("SYNTH_SEC_CELL1", snap1, observed_at=1_770_003_600.0)

                summary = gb32960.build_cell_health_summary(db, vin="SYNTH_SEC_CELL1")
                self.assertTrue(summary["has_data"])
                diff = gb32960.compare_cell_snapshots(db, vin="SYNTH_SEC_CELL1")
                self.assertTrue(diff["has_data"])
                self.assertEqual([c["cell_idx"] for c in diff["per_cell"]], [1, 3, 4])
                html_doc = gb32960.render_bms_cell_report_html(db, vin="SYNTH_SEC_CELL1")
                self.assertIn("<svg", html_doc)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
