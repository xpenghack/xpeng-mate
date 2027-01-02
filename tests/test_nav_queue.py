"""Tests for multi-stop Gemini itinerary parsing, geocoding, and 4G long-poll nav queue."""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from xpengmate.nav_queue import NavCommandQueue, build_xpengmap_uri, parse_trip_payload
from xpengmate.server import dispatch_post_request, dispatch_request

_FAKE_PLACES: Dict[str, Dict[str, Any]] = {
    "武康大楼": {"name": "武康大楼", "lat": 31.20, "lon": 121.43, "address": "示范路1号"},
    "静安寺": {"name": "静安寺", "lat": 31.22, "lon": 121.44, "address": "示范路2号"},
    "人民广场": {"name": "人民广场", "lat": 31.23, "lon": 121.47, "address": "示范路3号"},
    "东方明珠": {"name": "东方明珠", "lat": 31.24, "lon": 121.50, "address": "示范路4号"},
}


def _mock_geocode(name: str, city: Optional[str]) -> Optional[Dict[str, Any]]:
    for key, val in _FAKE_PLACES.items():
        if key in name:
            return dict(val)
    return None


def test_parse_gemini_fenced_json_multi_stop_itinerary() -> None:
    gemini_reply = """
    给你安排了一条上海经典自驾半日游：
    1. 武康大楼打卡
    2. 静安寺午餐
    3. 东方明珠看夜景

    ```json
    {
      "title": "上海半日游",
      "city": "上海",
      "start_immediately": false,
      "stops": [
        {"name": "武康大楼"},
        {"name": "静安寺"},
        {"name": "东方明珠"}
      ]
    }
    ```
    """
    cmd = parse_trip_payload({"text": gemini_reply}, geocode_fn=_mock_geocode, now_ts=1_800_000_000)
    assert cmd["mode"] == "navi"
    assert cmd["title"] == "上海半日游"
    assert cmd["dest"]["name"] == "东方明珠"
    assert [v["name"] for v in cmd["via"]] == ["武康大楼", "静安寺"]
    assert "武康大楼 → 静安寺 → 东方明珠" in cmd["summary"]

    uri = cmd["xpengmap_uri"]
    assert uri.startswith("xpengmap://map/navi?data=")
    parsed_data = json.loads(urllib.parse.unquote(uri.split("data=", 1)[1]))
    assert parsed_data["dest"]["name"] == "东方明珠"
    assert len(parsed_data["via"]) == 2
    assert parsed_data["via"][0]["name"] == "武康大楼"
    assert parsed_data["isStartNaviImmediately"] is False
    assert parsed_data["route"] is True


def test_parse_arrow_chain_and_map_urls() -> None:
    cmd = parse_trip_payload(
        {"text": "静安寺 -> 人民广场 -> 东方明珠", "city": "上海", "start_immediately": True},
        geocode_fn=_mock_geocode,
    )
    assert cmd["dest"]["name"] == "东方明珠"
    assert [v["name"] for v in cmd["via"]] == ["静安寺", "人民广场"]
    assert cmd["start_immediately"] is True

    # Multiple Amap URLs in one text (synthetic test coordinates)
    links = (
        "1. https://uri.amap.com/marker?position=12.111,34.222&name=静安寺\n"
        "2. https://uri.amap.com/marker?position=12.333,34.444&name=东方明珠"
    )
    cmd2 = parse_trip_payload({"text": links}, geocode_fn=None)
    assert cmd2["dest"]["name"] == "东方明珠"
    assert len(cmd2["via"]) == 1 and cmd2["via"][0]["name"] == "静安寺"
    assert cmd2["via"][0]["lat"] == pytest.approx(34.222, abs=1e-4)


def test_presets_and_search_category_uri() -> None:
    home = parse_trip_payload({"mode": "home"}, geocode_fn=None)
    assert home["xpengmap_uri"] == "xpengmap://map/home"

    chg = parse_trip_payload({"mode": "search", "keyword": "超充站"}, geocode_fn=None)
    assert chg["xpengmap_uri"].startswith("xpengmap://map/search/category?data=")
    payload = json.loads(urllib.parse.unquote(chg["xpengmap_uri"].split("data=", 1)[1]))
    assert payload == {"keyword": "超充站", "category": "0111"}


def test_nav_queue_long_poll_wake_ack_and_http_auth(tmp_path: Path) -> None:
    db_path = tmp_path / "nav.db"
    q = NavCommandQueue(db_path)

    # Unauthorized requests must be rejected with 401
    st, _, _ = dispatch_post_request(
        db_path,
        "/api/nav/send",
        b'{"mode":"home"}',
        headers={},
        ingest_token="secret-tok",
        nav_queue=q,
    )
    assert st == 401

    st_g, _, _ = dispatch_request(
        db_path,
        "/api/nav/pending",
        headers={"Authorization": "Bearer wrong"},
        ingest_token="secret-tok",
        nav_queue=q,
    )
    assert st_g == 401

    # /nav web page renders with zero embedded secrets
    st_ui, ct_ui, body_ui = dispatch_request(db_path, "/nav")
    assert st_ui == 200 and "text/html" in ct_ui
    assert b"secret-tok" not in body_ui and b"/api/nav/send" in body_ui

    # Long-poll wakes up immediately (< 1s) when a command is enqueued
    got: Dict[str, Any] = {}

    def _waiter() -> None:
        t0 = time.monotonic()
        got["cmd"] = q.wait_pending(wait_s=5.0)
        got["elapsed"] = time.monotonic() - t0

    th = threading.Thread(target=_waiter)
    th.start()
    time.sleep(0.15)

    send_body = json.dumps(
        {
            "title": "周末兜风",
            "stops": [
                {"name": "静安寺", "lat": 31.22, "lon": 121.44},
                {"name": "东方明珠", "lat": 31.24, "lon": 121.50},
            ],
        }
    ).encode("utf-8")
    st_s, _, body_s = dispatch_post_request(
        db_path,
        "/api/nav/send",
        send_body,
        headers={"Authorization": "Bearer secret-tok"},
        ingest_token="secret-tok",
        nav_queue=q,
    )
    assert st_s == 200
    sent = json.loads(body_s)
    assert sent["ok"] is True and len(sent["via"]) == 1

    th.join(timeout=3.0)
    assert got["cmd"] is not None
    assert got["cmd"]["cmd_id"] == sent["cmd_id"]
    assert got["elapsed"] < 1.5

    # Ack marks command done so subsequent pending returns None
    st_a, _, body_a = dispatch_post_request(
        db_path,
        "/api/nav/ack",
        json.dumps({"cmd_id": sent["cmd_id"], "ok": True, "detail": "已拉起算路"}).encode("utf-8"),
        headers={"Authorization": "Bearer secret-tok"},
        ingest_token="secret-tok",
        nav_queue=q,
    )
    assert st_a == 200 and json.loads(body_a)["updated"] is True
    assert q.wait_pending(wait_s=0.0) is None

    st_l, _, body_l = dispatch_request(
        db_path,
        "/api/nav/latest?limit=5",
        headers={"Authorization": "Bearer secret-tok"},
        ingest_token="secret-tok",
        nav_queue=q,
    )
    assert st_l == 200
    items = json.loads(body_l)["items"]
    assert len(items) == 1 and items[0]["status"] == "acked" and items[0]["ack_ok"] is True
