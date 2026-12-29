"""Tests for zero-wakeup passive cloud-cache policy, MQTT push decoder, and cadence guard."""

from __future__ import annotations

import ast
import json
import math
import tempfile
import unittest
from pathlib import Path

from xpengmate import endpoints
from xpengmate.car_commands import COMMANDS, EXTENDED_MQTT_COMMANDS
from xpengmate.models import TimestampUnit
from xpengmate.passive_cloud import (
    MAX_PASSIVE_FRAME_BYTES,
    MIN_SAFE_ACTIVE_IDLE_INTERVAL_S,
    PassivePushEvent,
    WakeupRisk,
    assert_zero_wakeup_allowed,
    classify_endpoint_wakeup,
    endpoint_wakeup_policy,
    ingest_passive_push,
    is_zero_wakeup_allowed,
    parse_passive_mqtt_push,
    passive_subscribe_topics,
    validate_poll_cadence,
    zero_wakeup_endpoints,
)
from xpengmate.storage import Database

_DEMO_VIN = "TEST-VIN-001"
_USER_TOPIC = "Xmart/Msg/User/uid-demo-01"
_PUSH_TOPIC = "Xp/Msg/Push/dev-demo-01"


class TestWakeupPolicyRegistry(unittest.TestCase):
    def test_every_registered_endpoint_is_classified_by_name_and_path(self):
        policy = endpoint_wakeup_policy()
        self.assertEqual(set(policy.keys()), set(endpoints.REGISTRY.keys()))

        expected_wakes = {"mona_vehicle_status"}
        expected_unknown = {"mona_repair_mode"}
        expected_zero = set(endpoints.REGISTRY.keys()) - expected_wakes - expected_unknown

        for name in expected_zero:
            ep = endpoints.REGISTRY[name]
            with self.subTest(endpoint=name):
                self.assertEqual(classify_endpoint_wakeup(name), WakeupRisk.ZERO_WAKE_CLOUD_DB)
                self.assertEqual(classify_endpoint_wakeup(ep.path), WakeupRisk.ZERO_WAKE_CLOUD_DB)
                self.assertEqual(
                    classify_endpoint_wakeup(f"https://apps.xiaopeng.com{ep.path}?vin=TEST"),
                    WakeupRisk.ZERO_WAKE_CLOUD_DB,
                )
                self.assertTrue(is_zero_wakeup_allowed(name))
                self.assertEqual(
                    assert_zero_wakeup_allowed(name),
                    WakeupRisk.ZERO_WAKE_CLOUD_DB,
                )

        # mona_vehicle_status lives under RVC gateway and is classified WAKES_VEHICLE.
        self.assertEqual(
            classify_endpoint_wakeup("mona_vehicle_status"),
            WakeupRisk.WAKES_VEHICLE,
        )
        self.assertEqual(
            classify_endpoint_wakeup(endpoints.MONA_VEHICLE_STATUS.path),
            WakeupRisk.WAKES_VEHICLE,
        )

        # mona_repair_mode is an unverified Mona route and stays UNKNOWN (fail-closed).
        self.assertEqual(
            classify_endpoint_wakeup("mona_repair_mode"),
            WakeupRisk.UNKNOWN,
        )
        self.assertEqual(
            classify_endpoint_wakeup(endpoints.MONA_REPAIR_MODE.path),
            WakeupRisk.UNKNOWN,
        )

        safe_names = {ep.name for ep in zero_wakeup_endpoints()}
        self.assertEqual(safe_names, expected_zero)
        self.assertNotIn("mona_vehicle_status", safe_names)
        self.assertNotIn("mona_repair_mode", safe_names)

    def test_shorthand_cloud_db_and_passive_listen_classifications(self):
        cloud_targets = (
            "my_vehicles",
            "trips_list",
            "trip_detail",
            "energy_day_detail",
            "energy_week_summary",
            "charging_latest",
            "latest_charging_record",
            "maintenance_plan",
            "maintenance_records",
            "maintain_status",
            "/biz/v5/secure/teeIndiv4App",
            "/biz/v5/mqtt/createMqttAccount/app",
            "/sso/app/v3/token/refresh",
            "/chargeOrder/orderChargeListV2",
        )
        for target in cloud_targets:
            with self.subTest(target=target):
                self.assertEqual(
                    classify_endpoint_wakeup(target),
                    WakeupRisk.ZERO_WAKE_CLOUD_DB,
                )
                self.assertEqual(
                    assert_zero_wakeup_allowed(target),
                    WakeupRisk.ZERO_WAKE_CLOUD_DB,
                )

        passive_targets = (
            "mqtt:subscribe_only",
            "mqtt:passive_listen",
            "local_ingest",
            "/api/ingest/local",
            "ios_widget_cache",
            _USER_TOPIC,
            _PUSH_TOPIC,
        )
        for target in passive_targets:
            with self.subTest(target=target):
                self.assertEqual(
                    classify_endpoint_wakeup(target),
                    WakeupRisk.PASSIVE_LISTEN_ONLY,
                )
                self.assertEqual(
                    assert_zero_wakeup_allowed(target),
                    WakeupRisk.PASSIVE_LISTEN_ONLY,
                )

    def test_waking_routes_and_commands_are_classified_and_blocked(self):
        waking_targets = [
            "mqtt:st19",
            "mqtt:st=19",
            "mqtt:service_type=19",
            "mqtt:st12",
            "mqtt:st3",
            "mqtt:st5",
            "mqtt:st6",
            "mqtt:st8",
            "mqtt:st9",
            "READ_STATUS_MQTT",
            "READ_SHADE_MQTT",
            "status.read",
            "mqtt:status.read",
            "awakenVehicle",
            "/sp-vowner-mapp/p/api/rvc/v1/awakenVehicle",
            "getVehicleStatus",
            "/sp-vowner-mapp/p/api/rvc/v3/getVehicleStatus",
            "/sp-vowner-mapp/p/api/rvc/v1/anyOtherRvcRoute",
            "rvc:lock",
            "heartbeat",
            "/sp-vowner-mapp/p/api/vehicle/v1/heartbeat",
            "startConditionCheck",
            "/flow/cv2/remote/keyless/maintain/authorize",
            "Xmart/Send/User/uid-demo-01",
            "Xmart/Msg/Tbox/box-01",
            "mqtt:publish",
            "CAR_LOCK",
        ]
        waking_targets.extend(COMMANDS.keys())
        waking_targets.extend(EXTENDED_MQTT_COMMANDS.keys())

        for target in waking_targets:
            with self.subTest(target=target):
                self.assertEqual(
                    classify_endpoint_wakeup(target),
                    WakeupRisk.WAKES_VEHICLE,
                )
                self.assertFalse(is_zero_wakeup_allowed(target))
                with self.assertRaises(PermissionError) as ctx:
                    assert_zero_wakeup_allowed(target)
                self.assertIn("wakes_vehicle", str(ctx.exception))

    def test_unknown_and_malformed_targets_fail_closed(self):
        unknown_targets = (
            "",
            "   ",
            "mona_repair_mode",
            "/sp-vowner-mapp/p/api/mode/v1/maint",
            "/some/unclassified/endpoint",
            "mqtt:st99",
            "Xmart/Msg/User/",
            "Xmart/Msg/User/+",
            "Xmart/Msg/User/a/b",
            "random_action_name",
        )
        for target in unknown_targets:
            with self.subTest(target=target):
                self.assertEqual(classify_endpoint_wakeup(target), WakeupRisk.UNKNOWN)
                self.assertFalse(is_zero_wakeup_allowed(target))
                with self.assertRaises(PermissionError) as ctx:
                    assert_zero_wakeup_allowed(target)
                self.assertIn("fail-closed", str(ctx.exception))

        # Non-string input also fails closed without raising TypeError in classify.
        self.assertEqual(classify_endpoint_wakeup(None), WakeupRisk.UNKNOWN)  # type: ignore[arg-type]
        with self.assertRaises(PermissionError):
            assert_zero_wakeup_allowed(None)  # type: ignore[arg-type]

    def test_passive_subscribe_topics_only_builds_downlink_topics(self):
        topics = passive_subscribe_topics("uid-demo-01", "dev-demo-01")
        self.assertEqual(topics, (_USER_TOPIC, _PUSH_TOPIC))
        for t in topics:
            self.assertEqual(classify_endpoint_wakeup(t), WakeupRisk.PASSIVE_LISTEN_ONLY)
            self.assertNotIn("/Send/", t)

        self.assertEqual(passive_subscribe_topics("uid-demo-01", ""), (_USER_TOPIC,))
        self.assertEqual(passive_subscribe_topics("", "dev-demo-01"), (_PUSH_TOPIC,))

        with self.assertRaises(ValueError):
            passive_subscribe_topics("", "")
        with self.assertRaises(ValueError):
            passive_subscribe_topics("bad+uid", "dev-demo-01")
        with self.assertRaises(ValueError):
            passive_subscribe_topics("uid-demo-01", "bad/#dev")


class TestPassiveMqttDecoder(unittest.TestCase):
    def test_parse_instant_vehicle_snapshot_on_user_topic(self):
        envelope = {
            "msg_id": "msg-1001",
            "service_type": 19,
            "msg_type": 3,
            "vin": _DEMO_VIN,
            "ts": 1700000000000,
            "msg_content": {
                "instant": {
                    "charge": {
                        "battery_soc": 74,
                        "charging_state": 15,  # idle enum on live vehicles
                        "time_to_complete_charge_min": 0,
                    },
                    "odometer": {
                        "total_mileage": 15234.5,
                        "avalible_driving_distance": 388.46,
                        "range_type": 1,
                    },
                    "door": {
                        "driver_door_lock_st": 1,
                        "trunk_ajar_st": 0,
                    },
                    "hvac": {"hvac_on": 0},
                    "tpms": {
                        "tpms_pressure_fl": 245,
                        "tpms_pressure_fr": 701,  # invalid sentinel -> None
                        "tpms_pressure_rl": 250,
                        "tpms_pressure_rr": 0,  # non-positive -> None
                    },
                },
                "interval": {
                    "drive": {
                        "coordType": 2,
                        "coordValid": 1,
                        "latitude": 31.23,
                        "longitude": 121.47,
                    }
                },
            },
        }
        payload = json.dumps(envelope).encode("utf-8")
        event = parse_passive_mqtt_push(_USER_TOPIC, payload)
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.channel, "user_msg")
        self.assertEqual(event.kind, "vehicle_snapshot")
        self.assertEqual(event.vin, _DEMO_VIN)
        self.assertEqual(event.msg_id, "msg-1001")
        self.assertEqual(event.service_type, 19)
        self.assertEqual(event.server_ts_ms, 1700000000000)
        self.assertEqual(event.server_ts_unit, TimestampUnit.MILLISECONDS)
        self.assertEqual(event.received_bytes, len(payload))

        self.assertIsNotNone(event.state)
        assert event.state is not None
        self.assertEqual(event.state.battery_soc, 74.0)
        self.assertEqual(event.state.total_mileage, 15234.5)
        self.assertEqual(event.state.available_distance, 388.5)
        self.assertFalse(event.state.is_charging)
        self.assertEqual(event.state.driver_door_lock_st, 1)
        self.assertEqual(event.state.hvac_on, 0)
        # GCJ-02 -> WGS-84 must shift coordinates slightly.
        self.assertIsNotNone(event.state.latitude)
        self.assertNotEqual(event.state.latitude, 31.23)

        self.assertEqual(event.tires["tire_fl"], 245.0)
        self.assertIsNone(event.tires["tire_fr"])
        self.assertEqual(event.tires["tire_rl"], 250.0)
        self.assertIsNone(event.tires["tire_rr"])

        # Charging section also decoded with charging_state=15 -> not charging.
        self.assertIsNotNone(event.charging)
        assert event.charging is not None
        self.assertFalse(event.charging.is_charging)
        self.assertEqual(event.charging.soc, 74.0)

    def test_parse_stringified_msg_content_and_seconds_timestamp(self):
        inner = {
            "odometer": {"total_mileage": 9900, "avalible_driving_distance": 260},
            "charge": {"battery_soc": 52, "fast_charge_port_status": 1},
            "door": {"driver_door_lock_st": 0},
        }
        envelope = {
            "msgId": "msg-str-02",
            "vin": _DEMO_VIN,
            "timestamp": 1700000100,  # seconds -> scaled to ms
            "msg_content": json.dumps(inner),
        }
        event = parse_passive_mqtt_push(_PUSH_TOPIC, json.dumps(envelope).encode("utf-8"))
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.channel, "device_push")
        self.assertEqual(event.kind, "vehicle_snapshot")
        self.assertEqual(event.server_ts_ms, 1700000100000)
        self.assertEqual(event.server_ts_unit, TimestampUnit.SECONDS_SCALED)
        assert event.state is not None
        self.assertEqual(event.state.battery_soc, 52.0)
        self.assertTrue(event.state.is_charging)

    def test_parse_charging_push_frame(self):
        envelope = {
            "msg_id": "chg-01",
            "vin": _DEMO_VIN,
            "ts": 1700000200000,
            "data": {
                "isCharging": True,
                "soc": 61.5,
                "chargePower": 82.4,
                "chargeVoltage": 540.0,
                "chargeCurrent": 152.5,
                "timeToCompleteCharge": 22,
            },
        }
        event = parse_passive_mqtt_push(_PUSH_TOPIC, json.dumps(envelope).encode("utf-8"))
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.kind, "charging")
        self.assertIsNone(event.state)
        self.assertIsNotNone(event.charging)
        assert event.charging is not None
        self.assertTrue(event.charging.is_charging)
        self.assertEqual(event.charging.soc, 61.5)
        self.assertEqual(event.charging.power, 82.4)
        self.assertEqual(event.charging.voltage, 540.0)
        self.assertEqual(event.charging.current, 152.5)
        self.assertEqual(event.charging.time_to_complete_minutes, 22)

    def test_parse_alarm_and_notification_frames(self):
        alarm_env = {
            "msg_id": "alm-01",
            "vin": _DEMO_VIN,
            "msg_content": {
                "alarmType": "sentry_motion",
                "alarmCode": "SENTRY_01",
                "alarmLevel": 2,
                "alarmMsg": "Sentry motion detected near vehicle",
            },
        }
        alarm_evt = parse_passive_mqtt_push(_USER_TOPIC, json.dumps(alarm_env).encode("utf-8"))
        self.assertIsNotNone(alarm_evt)
        assert alarm_evt is not None
        self.assertEqual(alarm_evt.kind, "alarm")
        self.assertEqual(
            alarm_evt.alarm,
            {
                "code": "SENTRY_01",
                "type": "sentry_motion",
                "level": 2,
                "message": "Sentry motion detected near vehicle",
            },
        )

        notif_env = {
            "msg_id": "ntf-01",
            "vin": _DEMO_VIN,
            "title": "Charge Complete",
            "content": "Vehicle reached 90% target SoC",
            "pushType": "charge_notice",
        }
        notif_evt = parse_passive_mqtt_push(_PUSH_TOPIC, json.dumps(notif_env).encode("utf-8"))
        self.assertIsNotNone(notif_evt)
        assert notif_evt is not None
        self.assertEqual(notif_evt.kind, "notification")
        self.assertEqual(
            notif_evt.notification,
            {
                "title": "Charge Complete",
                "body": "Vehicle reached 90% target SoC",
                "type": "charge_notice",
            },
        )

        minimal_evt = parse_passive_mqtt_push(_USER_TOPIC, b'{"ack": 1}')
        self.assertIsNotNone(minimal_evt)
        assert minimal_evt is not None
        self.assertEqual(minimal_evt.kind, "envelope")

    def test_rejects_disallowed_topics_malformed_and_oversized_frames(self):
        valid_bytes = b'{"msg_id": "ok"}'

        # Disallowed or malformed topics must return None.
        bad_topics = (
            "",
            "   ",
            "Xmart/Send/User/uid-demo-01",
            "Xmart/Msg/Tbox/box-01",
            "Xmart/Msg/User/+",
            "Xmart/Msg/User/#",
            "Xmart/Msg/User/a/b",
            "Xp/Msg/Push/",
            "unrelated/topic",
        )
        for topic in bad_topics:
            with self.subTest(topic=topic):
                self.assertIsNone(parse_passive_mqtt_push(topic, valid_bytes))

        # Malformed payloads must return None without raising.
        bad_payloads = (
            b"",
            b"\xff\xfe\xfd",
            b"{broken json",
            b"[]",
            b"123",
            b'"just a string"',
            b"null",
            b"true",
            None,
            42,
        )
        for payload in bad_payloads:
            with self.subTest(payload=repr(payload)):
                self.assertIsNone(parse_passive_mqtt_push(_USER_TOPIC, payload))  # type: ignore[arg-type]

        # Strictly > 1 MiB frame must be rejected cleanly.
        oversized = b'{"pad":"' + (b"a" * MAX_PASSIVE_FRAME_BYTES) + b'"}'
        self.assertGreater(len(oversized), MAX_PASSIVE_FRAME_BYTES)
        self.assertIsNone(parse_passive_mqtt_push(_USER_TOPIC, oversized))

        # Exact 1 MiB valid JSON frame is accepted.
        prefix = b'{"pad":"'
        suffix = b'"}'
        exact_1mib = prefix + (b"a" * (MAX_PASSIVE_FRAME_BYTES - len(prefix) - len(suffix))) + suffix
        self.assertEqual(len(exact_1mib), MAX_PASSIVE_FRAME_BYTES)
        exact_evt = parse_passive_mqtt_push(_USER_TOPIC, exact_1mib)
        self.assertIsNotNone(exact_evt)
        assert exact_evt is not None
        self.assertEqual(exact_evt.received_bytes, MAX_PASSIVE_FRAME_BYTES)


class TestPassivePushPersistence(unittest.TestCase):
    def test_ingest_passive_push_persists_snapshot_tires_and_poll_log(self):
        envelope = {
            "msg_id": "snap-db-01",
            "service_type": 19,
            "vin": _DEMO_VIN,
            "ts": 1700001000000,
            "msg_content": {
                "instant": {
                    "charge": {"battery_soc": 81, "charging_state": 15, "time_to_complete_charge_min": 0},
                    "odometer": {"total_mileage": 20100, "avalible_driving_distance": 412.2},
                    "door": {"driver_door_lock_st": 1},
                    "hvac": {"hvac_on": 0},
                    "tpms": {
                        "tpms_pressure_fl": 240,
                        "tpms_pressure_fr": 242,
                        "tpms_pressure_rl": 701,
                        "tpms_pressure_rr": 248,
                    },
                },
                "interval": {
                    "drive": {
                        "coordType": 2,
                        "coordValid": 1,
                        "latitude": 31.23,
                        "longitude": 121.47,
                    }
                },
            },
        }
        event = parse_passive_mqtt_push(_USER_TOPIC, json.dumps(envelope).encode("utf-8"))
        assert event is not None

        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / "passive.db")
            try:
                res = ingest_passive_push(db, "", event, observed_at=1700001005.0)
                self.assertEqual(res["vin"], _DEMO_VIN)
                self.assertTrue(res["state_written"])
                self.assertTrue(res["tires_written"])
                self.assertFalse(res["charging_written"])

                row = db.latest_state(_DEMO_VIN)
                self.assertIsNotNone(row)
                assert row is not None
                self.assertEqual(row["battery_soc"], 81.0)
                self.assertEqual(row["total_mileage"], 20100.0)
                self.assertEqual(row["available_distance"], 412.2)
                self.assertEqual(row["charging"], 0)
                self.assertEqual(row["driver_door_lock_st"], 1)
                self.assertEqual(row["tire_fl"], 240.0)
                self.assertEqual(row["tire_fr"], 242.0)
                self.assertIsNone(row["tire_rl"])
                self.assertEqual(row["tire_rr"], 248.0)
                self.assertEqual(row["server_ts_ms"], 1700001000000)
                self.assertEqual(row["server_ts_unit"], "ms")

                polls = db.recent_polls(limit=5)
                self.assertEqual(len(polls), 1)
                self.assertEqual(polls[0]["endpoint"], "mqtt:passive:vehicle_snapshot")
                self.assertEqual(polls[0]["ok"], 1)
            finally:
                db.close()

    def test_ingest_passive_push_opens_updates_and_closes_charging_session(self):
        start_evt = parse_passive_mqtt_push(
            _PUSH_TOPIC,
            json.dumps({
                "msg_id": "chg-start",
                "data": {"isCharging": True, "soc": 30, "chargePower": 65.0, "timeToCompleteCharge": 40},
            }).encode("utf-8"),
        )
        mid_evt = parse_passive_mqtt_push(
            _PUSH_TOPIC,
            json.dumps({
                "msg_id": "chg-mid",
                "data": {"isCharging": True, "soc": 55, "chargePower": 118.5, "timeToCompleteCharge": 20},
            }).encode("utf-8"),
        )
        stop_evt = parse_passive_mqtt_push(
            _PUSH_TOPIC,
            json.dumps({
                "msg_id": "chg-stop",
                "data": {"isCharging": False, "soc": 80, "chargePower": 0.0, "timeToCompleteCharge": 0},
            }).encode("utf-8"),
        )
        assert start_evt and mid_evt and stop_evt

        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / "charge.db")
            try:
                r1 = ingest_passive_push(db, _DEMO_VIN, start_evt, observed_at=1700002000.0)
                r2 = ingest_passive_push(db, _DEMO_VIN, mid_evt, observed_at=1700002600.0)
                r3 = ingest_passive_push(db, _DEMO_VIN, stop_evt, observed_at=1700003200.0)

                self.assertIsNotNone(r1["session_id"])
                self.assertEqual(r1["session_id"], r2["session_id"])
                self.assertEqual(r1["session_id"], r3["session_id"])

                sessions = db.charging_sessions(_DEMO_VIN)
                self.assertEqual(len(sessions), 1)
                sess = sessions[0]
                self.assertEqual(sess["start_soc"], 30.0)
                self.assertEqual(sess["end_soc"], 80.0)
                self.assertEqual(sess["peak_power"], 118.5)
                self.assertEqual(sess["closed"], 1)
                self.assertEqual(sess["ended_at"], 1700003200.0)
                self.assertIsNone(db.open_session(_DEMO_VIN))
            finally:
                db.close()

    def test_ingest_passive_push_validates_inputs_and_never_touches_private_conn(self):
        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / "guard.db")
            try:
                with self.assertRaises(TypeError):
                    ingest_passive_push(db, _DEMO_VIN, {"not": "an event"})  # type: ignore[arg-type]

                evt_no_vin = parse_passive_mqtt_push(_USER_TOPIC, b'{"title":"Hi","body":"Note"}')
                assert evt_no_vin is not None
                with self.assertRaises(ValueError):
                    ingest_passive_push(db, "", evt_no_vin)

                # Crafted event with forbidden outbound topic must fail closed.
                bad_evt = PassivePushEvent(
                    topic="Xmart/Send/User/uid-demo-01",
                    channel="user_msg",
                    kind="envelope",
                    vin=_DEMO_VIN,
                )
                with self.assertRaises(PermissionError):
                    ingest_passive_push(db, _DEMO_VIN, bad_evt)
            finally:
                db.close()

        # Verify passive_cloud.py never accesses Database._conn via AST scan.
        mod_path = Path(__file__).resolve().parents[1] / "src" / "xpengmate" / "passive_cloud.py"
        tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
        conn_refs = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute) and node.attr == "_conn"
        ]
        self.assertEqual(conn_refs, [], f"passive_cloud.py must never touch _conn: {conn_refs}")


class TestPollCadenceGuard(unittest.TestCase):
    def test_active_mode_rejects_under_1800s_explaining_12s_tbox_wakeup_hazard(self):
        for bad_idle in (60, 300, 900, 1799):
            with self.subTest(idle_interval_s=bad_idle):
                with self.assertRaises(ValueError) as ctx:
                    validate_poll_cadence(
                        mode="active",
                        idle_interval_s=bad_idle,
                        max_idle_interval_s=21600,
                    )
                msg = str(ctx.exception)
                self.assertIn("1800", msg)
                self.assertIn("+12s", msg)
                self.assertIn("T-Box", msg)

    def test_active_mode_explicit_override_allows_with_warning(self):
        decision = validate_poll_cadence(
            mode="active",
            idle_interval_s=600,
            max_idle_interval_s=3600,
            allow_aggressive_wake=True,
        )
        self.assertTrue(decision.allowed)
        self.assertTrue(decision.overridden)
        self.assertEqual(len(decision.warnings), 1)
        self.assertIn("+12s", decision.warnings[0])

    def test_active_mode_safe_and_recommended_intervals(self):
        # At exact 1800s floor: allowed, with advisory recommendation warning.
        at_floor = validate_poll_cadence(
            mode="active",
            idle_interval_s=MIN_SAFE_ACTIVE_IDLE_INTERVAL_S,
            max_idle_interval_s=21600,
        )
        self.assertTrue(at_floor.allowed)
        self.assertFalse(at_floor.overridden)
        self.assertEqual(len(at_floor.warnings), 1)

        # At recommended 3600s / 21600s: clean with zero warnings.
        recommended = validate_poll_cadence(
            mode="active",
            idle_interval_s=3600,
            max_idle_interval_s=21600,
        )
        self.assertTrue(recommended.allowed)
        self.assertFalse(recommended.overridden)
        self.assertEqual(recommended.warnings, ())

    def test_passive_and_cloud_cache_modes_allow_short_intervals(self):
        for mode in ("passive-mqtt", "cloud-cache"):
            with self.subTest(mode=mode):
                decision = validate_poll_cadence(
                    mode=mode,
                    idle_interval_s=300,
                    max_idle_interval_s=900,
                )
                self.assertTrue(decision.allowed)
                self.assertFalse(decision.overridden)
                self.assertEqual(decision.warnings, ())

    def test_hybrid_mode_and_invalid_arguments(self):
        clean_hybrid = validate_poll_cadence(
            mode="hybrid",
            idle_interval_s=900,
            max_idle_interval_s=21600,
        )
        self.assertTrue(clean_hybrid.allowed)
        self.assertEqual(clean_hybrid.warnings, ())

        warn_hybrid = validate_poll_cadence(
            mode="hybrid",
            idle_interval_s=900,
            max_idle_interval_s=3600,
        )
        self.assertTrue(warn_hybrid.allowed)
        self.assertEqual(len(warn_hybrid.warnings), 1)

        with self.assertRaises(ValueError):
            validate_poll_cadence(mode="bogus", idle_interval_s=3600, max_idle_interval_s=21600)
        with self.assertRaises(ValueError):
            validate_poll_cadence(mode="active", idle_interval_s=0, max_idle_interval_s=3600)
        with self.assertRaises(ValueError):
            validate_poll_cadence(mode="active", idle_interval_s=-10, max_idle_interval_s=3600)
        with self.assertRaises(ValueError):
            validate_poll_cadence(mode="active", idle_interval_s=math.nan, max_idle_interval_s=3600)
        with self.assertRaises(ValueError):
            validate_poll_cadence(mode="active", idle_interval_s=3600, max_idle_interval_s=1800)
        with self.assertRaises(ValueError):
            validate_poll_cadence(mode="active", idle_interval_s=True, max_idle_interval_s=3600)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
