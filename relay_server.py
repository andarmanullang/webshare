"""WebSocket relay and static web server for internet screen sharing."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
import hmac
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

ROOM_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{3,32}$")
BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
STATIC_DIR = BASE_DIR / "static"


@dataclass
class Room:
    """Represents an active screen-sharing session hosted by one presenter."""

    room_id: str
    pin: str
    host_ws: WebSocket
    created_at: float = field(default_factory=time.time)
    meta: dict[str, Any] = field(default_factory=dict)
    viewers: dict[WebSocket, asyncio.Queue[bytes]] = field(default_factory=dict)
    frame_count: int = 0


class RoomManager:
    """Thread-safe/async-safe registry for active screen-sharing rooms."""

    def __init__(self) -> None:
        self._rooms: dict[str, Room] = {}

    def get(self, room_id: str) -> Room | None:
        return self._rooms.get(room_id)

    def create(self, room_id: str, pin: str, host_ws: WebSocket) -> Room | None:
        if room_id in self._rooms:
            return None
        room = Room(room_id=room_id, pin=pin, host_ws=host_ws)
        self._rooms[room_id] = room
        return room

    def remove(self, room_id: str, host_ws: WebSocket | None = None) -> Room | None:
        room = self._rooms.get(room_id)
        if room is None:
            return None
        if host_ws is not None and room.host_ws is not host_ws:
            return None
        return self._rooms.pop(room_id, None)

    def room_count(self) -> int:
        return len(self._rooms)


def create_app() -> FastAPI:
    """Create and configure the FastAPI relay application."""
    app = FastAPI(title="Web Screen Share Relay", version="1.0.0")
    manager = RoomManager()
    app.state.room_manager = manager

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "active_rooms": manager.room_count()}

    @app.get("/api/rooms/{room_id}")
    async def room_status(room_id: str) -> JSONResponse:
        if not ROOM_ID_PATTERN.match(room_id):
            return JSONResponse(
                status_code=400,
                content={"exists": False, "error": "Invalid room ID format"},
            )
        room = manager.get(room_id)
        if room is None:
            return JSONResponse(
                status_code=404,
                content={"exists": False, "active": False, "viewer_count": 0},
            )
        return JSONResponse(
            content={
                "exists": True,
                "active": True,
                "viewer_count": len(room.viewers),
                "requires_pin": bool(room.pin),
                "meta": room.meta,
            }
        )

    async def notify_host_stats(room: Room) -> None:
        payload = json.dumps({"type": "stats", "viewers": len(room.viewers)})
        with suppress(Exception):
            await room.host_ws.send_text(payload)

    def enqueue_latest_frame(queue: asyncio.Queue[bytes], frame: bytes) -> None:
        """Keep only the newest frame per viewer so slow connections never lag."""
        if queue.full():
            with suppress(asyncio.QueueEmpty):
                queue.get_nowait()
        with suppress(asyncio.QueueFull):
            queue.put_nowait(frame)

    @app.websocket("/ws/host/{room_id}")
    async def host_ws(websocket: WebSocket, room_id: str, pin: str = "") -> None:
        if not ROOM_ID_PATTERN.match(room_id):
            await websocket.close(code=4000, reason="Invalid room ID")
            return
        if not pin:
            await websocket.close(code=4001, reason="PIN is required")
            return
        if manager.get(room_id) is not None:
            await websocket.close(code=4009, reason="Room ID already active")
            return

        await websocket.accept()
        room = manager.create(room_id=room_id, pin=pin, host_ws=websocket)
        if room is None:
            await websocket.close(code=4009, reason="Room ID already active")
            return

        await notify_host_stats(room)

        try:
            while True:
                message = await websocket.receive()
                msg_type = message.get("type")
                if msg_type == "websocket.disconnect":
                    break

                frame = message.get("bytes")
                if frame is not None:
                    room.frame_count += 1
                    for queue in list(room.viewers.values()):
                        enqueue_latest_frame(queue, frame)
                    continue

                text = message.get("text")
                if text is not None:
                    await _handle_host_text(room, websocket, text)
        except WebSocketDisconnect:
            pass
        finally:
            removed = manager.remove(room_id, host_ws=websocket)
            if removed is not None:
                for viewer_ws in list(removed.viewers.keys()):
                    with suppress(Exception):
                        await viewer_ws.close(code=4000, reason="Host ended sharing")

    async def _handle_host_text(
        room: Room, websocket: WebSocket, raw_text: str
    ) -> None:
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError:
            return
        msg_kind = data.get("type")
        if msg_kind == "ping":
            with suppress(Exception):
                await websocket.send_text(json.dumps({"type": "pong"}))
        elif msg_kind == "meta":
            room.meta = {
                "width": data.get("width"),
                "height": data.get("height"),
                "fps": data.get("fps"),
            }
            payload = json.dumps({"type": "meta", **room.meta})
            for viewer_ws in list(room.viewers.keys()):
                with suppress(Exception):
                    await viewer_ws.send_text(payload)

    @app.websocket("/ws/viewer/{room_id}")
    async def viewer_ws(websocket: WebSocket, room_id: str, pin: str = "") -> None:
        if not ROOM_ID_PATTERN.match(room_id):
            await websocket.close(code=4000, reason="Invalid room ID")
            return

        room = manager.get(room_id)
        if room is None:
            await websocket.close(code=4004, reason="Room not found or offline")
            return

        if not hmac.compare_digest(room.pin, pin):
            await websocket.close(code=4003, reason="Invalid PIN")
            return

        await websocket.accept()
        frame_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=1)
        room.viewers[websocket] = frame_queue
        await notify_host_stats(room)

        if room.meta:
            with suppress(Exception):
                await websocket.send_text(json.dumps({"type": "meta", **room.meta}))

        async def sender_loop() -> None:
            while True:
                frame = await frame_queue.get()
                await websocket.send_bytes(frame)

        async def receiver_loop() -> None:
            while True:
                raw_text = await websocket.receive_text()
                with suppress(json.JSONDecodeError):
                    data = json.loads(raw_text)
                    if data.get("type") == "ping":
                        await websocket.send_text(json.dumps({"type": "pong"}))

        sender_task = asyncio.create_task(sender_loop())
        receiver_task = asyncio.create_task(receiver_loop())

        try:
            done, pending = await asyncio.wait(
                {sender_task, receiver_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
            for task in done:
                exc = task.exception()
                if exc and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                    raise exc
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        finally:
            room.viewers.pop(websocket, None)
            await notify_host_stats(room)

    return app


app = create_app()


def main() -> None:
    """Run the relay server using Uvicorn."""
    import argparse
    import uvicorn

    default_port = int(os.environ.get("PORT", "8000"))
    parser = argparse.ArgumentParser(description="Web Screen Share Relay Server")
    parser.add_argument("--host", default="0.0.0.0", help="Bind address")
    parser.add_argument("--port", type=int, default=default_port, help="Port to listen on")
    args = parser.parse_args()

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
