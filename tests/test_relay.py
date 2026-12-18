"""Automated tests for the Web Screen Share relay server and host utilities."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from types import SimpleNamespace

from fastapi.testclient import TestClient
from PIL import Image
import pytest
from starlette.websockets import WebSocketDisconnect

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from host_app import build_health_url_from_ws, build_share_link, build_ws_host_url
from relay_server import create_app
from screen_capturer import capture_jpeg_frame, encode_image_to_jpeg, list_monitors


@pytest.fixture()
def client() -> TestClient:
    app = create_app()
    return TestClient(app)


def test_health_and_static_index(client: TestClient) -> None:
    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok", "active_rooms": 0}

    page = client.get("/")
    assert page.status_code == 200
    assert "Web Screen Share" in page.text


def test_room_status_not_found_and_invalid(client: TestClient) -> None:
    missing = client.get("/api/rooms/missing-room")
    assert missing.status_code == 404
    assert missing.json()["exists"] is False

    invalid = client.get("/api/rooms/x")
    assert invalid.status_code == 400


def test_host_and_viewer_relay_flow(client: TestClient) -> None:
    with client.websocket_connect("/ws/host/demo-room?pin=123456") as host_ws:
        initial_stats = json.loads(host_ws.receive_text())
        assert initial_stats == {"type": "stats", "viewers": 0}

        status = client.get("/api/rooms/demo-room")
        assert status.status_code == 200
        assert status.json()["active"] is True
        assert status.json()["requires_pin"] is True

        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect("/ws/viewer/demo-room?pin=000000"):
                pass
        assert exc_info.value.code == 4003

        with client.websocket_connect("/ws/viewer/demo-room?pin=123456") as viewer1:
            stats1 = json.loads(host_ws.receive_text())
            assert stats1 == {"type": "stats", "viewers": 1}

            host_ws.send_text(
                json.dumps({"type": "meta", "width": 1280, "height": 720, "fps": 12})
            )
            meta_msg = json.loads(viewer1.receive_text())
            assert meta_msg == {
                "type": "meta",
                "width": 1280,
                "height": 720,
                "fps": 12,
            }

            sample_frame = b"\xff\xd8\xff\xe0SAMPLE_FRAME_1"
            host_ws.send_bytes(sample_frame)
            assert viewer1.receive_bytes() == sample_frame

            with client.websocket_connect("/ws/viewer/demo-room?pin=123456") as viewer2:
                stats2 = json.loads(host_ws.receive_text())
                assert stats2 == {"type": "stats", "viewers": 2}
                meta2 = json.loads(viewer2.receive_text())
                assert meta2["width"] == 1280

                sample_frame_2 = b"\xff\xd8\xff\xe0SAMPLE_FRAME_2"
                host_ws.send_bytes(sample_frame_2)
                assert viewer1.receive_bytes() == sample_frame_2
                assert viewer2.receive_bytes() == sample_frame_2

            stats_after_leave = json.loads(host_ws.receive_text())
            assert stats_after_leave == {"type": "stats", "viewers": 1}

    after_host_close = client.get("/api/rooms/demo-room")
    assert after_host_close.status_code == 404


def test_duplicate_host_rejected(client: TestClient) -> None:
    with client.websocket_connect("/ws/host/shared-room?pin=654321"):
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect("/ws/host/shared-room?pin=999999"):
                pass
        assert exc_info.value.code == 4009


def test_url_helpers() -> None:
    assert (
        build_ws_host_url("https://share.example.com", "room-1", "123456")
        == "wss://share.example.com/ws/host/room-1?pin=123456"
    )
    assert (
        build_ws_host_url("http://localhost:8000/", "room-1", "123456")
        == "ws://localhost:8000/ws/host/room-1?pin=123456"
    )
    assert (
        build_share_link("https://share.example.com", "room-1", "123456")
        == "https://share.example.com/?room=room-1#pin=123456"
    )
    assert (
        build_share_link("wss://share.example.com", "room-1", None)
        == "https://share.example.com/?room=room-1"
    )
    assert (
        build_ws_host_url('"https://share.example.com/"', "room-1", "123456")
        == "wss://share.example.com/ws/host/room-1?pin=123456"
    )
    assert (
        build_share_link("share.example.com", "room-1", "123456")
        == "https://share.example.com/?room=room-1#pin=123456"
    )
    with pytest.raises(ValueError):
        build_ws_host_url("not a valid url", "room-1", "123456")
    with pytest.raises(ValueError):
        build_ws_host_url("ftp://example.com", "room-1", "123456")
    assert (
        build_health_url_from_ws("wss://web-screen-share.onrender.com/ws/host/room-1?pin=123456")
        == "https://web-screen-share.onrender.com/api/health"
    )
    assert (
        build_health_url_from_ws("ws://localhost:8000/sub/ws/host/room-1?pin=123456")
        == "http://localhost:8000/sub/api/health"
    )


def test_screen_capturer() -> None:
    monitors = list_monitors()
    assert len(monitors) >= 1
    assert "width" in monitors[0] and "height" in monitors[0]

    sample_img = Image.new("RGB", (1920, 1080), color=(30, 120, 210))
    frame, width, height = encode_image_to_jpeg(sample_img, max_width=640, quality=60)
    assert frame.startswith(b"\xff\xd8\xff")
    assert (width, height) == (640, 360)

    fake_bgra = b"\x10\x20\x30\xff" * (1280 * 720)

    class FakeSCT:
        monitors = [
            {"left": 0, "top": 0, "width": 1280, "height": 720},
            {"left": 0, "top": 0, "width": 1280, "height": 720},
        ]

        def grab(self, _monitor):
            return SimpleNamespace(size=(1280, 720), bgra=fake_bgra)

    cap_frame, cap_w, cap_h = capture_jpeg_frame(
        FakeSCT(), monitor_index=1, max_width=640, quality=70
    )
    assert cap_frame.startswith(b"\xff\xd8\xff")
    assert (cap_w, cap_h) == (640, 360)
