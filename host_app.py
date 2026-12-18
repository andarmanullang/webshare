"""Desktop GUI and CLI host client for sharing screen over the internet."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import suppress
import json
import secrets
import string
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from urllib.parse import quote, urlparse

import httpx
import mss
import uvicorn
import websockets

from relay_server import app as relay_app
from screen_capturer import capture_jpeg_frame, list_monitors


def generate_room_id() -> str:
    """Create a readable random room identifier."""
    alphabet = string.ascii_lowercase + string.digits
    part1 = "".join(secrets.choice(alphabet) for _ in range(4))
    part2 = "".join(secrets.choice(alphabet) for _ in range(4))
    return f"room-{part1}-{part2}"


def generate_pin(length: int = 6) -> str:
    """Create a random numeric PIN."""
    return "".join(secrets.choice(string.digits) for _ in range(length))


def build_ws_host_url(server_url: str, room_id: str, pin: str) -> str:
    """Convert an HTTP(S) or WS(S) relay base URL into a host WebSocket URL."""
    cleaned = server_url.strip().strip('"').strip("'").rstrip("/")
    if cleaned and "://" not in cleaned:
        cleaned = f"https://{cleaned}"
    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if scheme == "https":
        ws_scheme = "wss"
    elif scheme == "http":
        ws_scheme = "ws"
    elif scheme in ("ws", "wss"):
        ws_scheme = scheme
    else:
        raise ValueError("URL server harus diawali http://, https://, ws://, atau wss://")

    netloc = parsed.netloc
    if not netloc or any(ch.isspace() for ch in netloc):
        raise ValueError("URL server relay tidak valid.")

    base_path = parsed.path.rstrip("/")
    return (
        f"{ws_scheme}://{netloc}{base_path}"
        f"/ws/host/{quote(room_id, safe='')}?pin={quote(pin, safe='')}"
    )


def build_share_link(server_url: str, room_id: str, pin: str | None = None) -> str:
    """Build the viewer browser link for a shared room."""
    cleaned = server_url.strip().strip('"').strip("'").rstrip("/")
    if cleaned and "://" not in cleaned:
        cleaned = f"https://{cleaned}"
    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if scheme == "wss":
        http_scheme = "https"
    elif scheme == "ws":
        http_scheme = "http"
    elif scheme in ("http", "https"):
        http_scheme = scheme
    else:
        http_scheme = "http"

    if not parsed.netloc or any(ch.isspace() for ch in parsed.netloc):
        raise ValueError("URL server relay tidak valid.")

    base_path = parsed.path.rstrip("/")
    url = f"{http_scheme}://{parsed.netloc}{base_path}/?room={quote(room_id, safe='')}"
    if pin:
        url += f"#pin={quote(pin, safe='')}"
    return url


def build_health_url_from_ws(ws_url: str) -> str:
    """Derive the HTTP(S) /api/health URL from a host WebSocket URL."""
    parsed = urlparse(ws_url)
    http_scheme = "https" if parsed.scheme.lower() == "wss" else "http"
    base_path = parsed.path.split("/ws/host/", 1)[0].rstrip("/")
    return f"{http_scheme}://{parsed.netloc}{base_path}/api/health"


class LocalRelayRunner:
    """Runs the FastAPI relay server in a background thread when requested."""

    def __init__(self, host: str = "0.0.0.0", port: int = 8000) -> None:
        self.host = host
        self.port = port
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.is_running:
            return
        config = uvicorn.Config(
            relay_app,
            host=self.host,
            port=self.port,
            log_level="warning",
            log_config=None,
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if self._server.started:
                return
            if not self._thread.is_alive():
                break
            time.sleep(0.05)

        self.stop()
        raise RuntimeError(
            f"Port {self.port} gagal dijalankan (kemungkinan sudah dipakai proses lain)."
        )

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self._server = None
        self._thread = None


class ScreenStreamWorker:
    """Streams captured frames to the relay WebSocket in a background thread."""

    def __init__(
        self,
        ws_url: str,
        monitor_index: int,
        max_width: int,
        fps: int,
        quality: int,
        on_status: callable,
        on_stats: callable,
        on_stopped: callable,
    ) -> None:
        self.ws_url = ws_url
        self.monitor_index = monitor_index
        self.max_width = max_width
        self.fps = fps
        self.quality = quality
        self.on_status = on_status
        self.on_stats = on_stats
        self.on_stopped = on_stopped

        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run_thread, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _run_thread(self) -> None:
        try:
            asyncio.run(self._stream_loop())
        except Exception as exc:
            self.on_status(f"Error: {exc}", is_error=True)
        finally:
            self.on_stopped()

    async def _wake_remote_relay(self) -> bool:
        """Wake sleeping cloud relays (e.g. Render free tier) before WebSocket connect."""
        parsed = urlparse(self.ws_url)
        if parsed.hostname in ("localhost", "127.0.0.1", "::1"):
            return True

        health_url = build_health_url_from_ws(self.ws_url)
        self.on_status(
            "Menghubungkan & membangunkan server relay (maks. ~60 detik untuk server gratis)...",
            is_error=False,
        )

        deadline = time.monotonic() + 75.0
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(25.0, connect=12.0),
            follow_redirects=True,
        ) as client:
            while not self._stop_event.is_set():
                try:
                    resp = await client.get(health_url)
                    if resp.status_code < 500:
                        return True
                except httpx.ConnectError as exc:
                    msg = str(exc)
                    if "getaddrinfo failed" in msg or "NameResolutionError" in msg:
                        self.on_status(
                            f"Alamat server tidak ditemukan: {parsed.hostname}",
                            is_error=True,
                        )
                        return False
                except httpx.HTTPError:
                    pass

                if time.monotonic() >= deadline:
                    break
                for _ in range(5):
                    if self._stop_event.is_set():
                        return False
                    await asyncio.sleep(0.5)

        if self._stop_event.is_set():
            return False
        self.on_status(
            "Server relay tidak merespons tepat waktu. Coba klik Mulai lagi.",
            is_error=True,
        )
        return False

    async def _stream_loop(self) -> None:
        if not await self._wake_remote_relay():
            return

        self.on_status("Membuka koneksi stream ke server relay...", is_error=False)
        try:
            async with websockets.connect(
                self.ws_url,
                max_size=16 * 1024 * 1024,
                open_timeout=20,
                ping_interval=15,
                ping_timeout=15,
            ) as ws:
                self.on_status("Terhubung & Sedang Berbagi Layar", is_error=False)
                viewer_count = 0
                sent_meta = False
                frames_in_window = 0
                bytes_in_window = 0
                window_start = time.monotonic()

                async def recv_loop() -> None:
                    nonlocal viewer_count
                    while not self._stop_event.is_set():
                        raw = await ws.recv()
                        if isinstance(raw, str):
                            with suppress(json.JSONDecodeError):
                                data = json.loads(raw)
                                if data.get("type") == "stats":
                                    viewer_count = int(data.get("viewers", 0))
                                    self.on_stats(viewer_count, None, None)

                recv_task = asyncio.create_task(recv_loop())

                try:
                    with mss.MSS() as sct:
                        frame_interval = 1.0 / max(1, self.fps)
                        capture_paused = False
                        while not self._stop_event.is_set():
                            t0 = time.monotonic()
                            try:
                                frame_bytes, width, height = capture_jpeg_frame(
                                    sct=sct,
                                    monitor_index=self.monitor_index,
                                    max_width=self.max_width,
                                    quality=self.quality,
                                )
                            except mss.exception.ScreenShotError:
                                if not capture_paused:
                                    capture_paused = True
                                    self.on_status(
                                        "Menunggu akses layar (layar terkunci / UAC)...",
                                        is_error=False,
                                    )
                                await asyncio.sleep(0.5)
                                continue

                            if capture_paused:
                                capture_paused = False
                                self.on_status(
                                    "Terhubung & Sedang Berbagi Layar",
                                    is_error=False,
                                )

                            if not sent_meta:
                                await ws.send(
                                    json.dumps(
                                        {
                                            "type": "meta",
                                            "width": width,
                                            "height": height,
                                            "fps": self.fps,
                                        }
                                    )
                                )
                                sent_meta = True

                            await ws.send(frame_bytes)
                            frames_in_window += 1
                            bytes_in_window += len(frame_bytes)

                            now = time.monotonic()
                            elapsed_window = now - window_start
                            if elapsed_window >= 1.0:
                                actual_fps = frames_in_window / elapsed_window
                                kbps = (bytes_in_window / 1024.0) / elapsed_window
                                self.on_stats(viewer_count, actual_fps, kbps)
                                frames_in_window = 0
                                bytes_in_window = 0
                                window_start = now

                            if recv_task.done():
                                break

                            sleep_time = frame_interval - (time.monotonic() - t0)
                            if sleep_time > 0:
                                await asyncio.sleep(sleep_time)
                finally:
                    recv_task.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await recv_task
        except websockets.exceptions.InvalidStatus as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", "?")
            self.on_status(
                f"Gagal terhubung ke relay (HTTP {status_code}). "
                "Pastikan Relay Lokal aktif dan tunnel masih berjalan.",
                is_error=True,
            )
        except websockets.exceptions.WebSocketException as exc:
            self.on_status(f"Error WebSocket: {exc}", is_error=True)
        except (OSError, TimeoutError) as exc:
            self.on_status(f"Gagal terhubung ke server: {exc}", is_error=True)


class HostDesktopApp:
    """Tkinter desktop UI for hosting a web screen share session."""

    WIDTH_OPTIONS = {
        "Asli (Full Resolution)": 0,
        "1920px (Full HD)": 1920,
        "1280px (HD - Direkomendasikan)": 1280,
        "960px (Hemat Kuota)": 960,
    }

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Web Screen Share - Host")
        self.root.geometry("560x540")
        self.root.resizable(False, False)

        self.local_relay = LocalRelayRunner()
        self.worker: ScreenStreamWorker | None = None
        self.monitors = list_monitors()

        self.server_var = tk.StringVar(value="http://localhost:8000")
        self.room_var = tk.StringVar(value=generate_room_id())
        self.pin_var = tk.StringVar(value=generate_pin())
        self.monitor_var = tk.StringVar(
            value=self.monitors[1]["label"] if len(self.monitors) > 1 else self.monitors[0]["label"]
        )
        self.width_var = tk.StringVar(value="1280px (HD - Direkomendasikan)")
        self.fps_var = tk.IntVar(value=12)
        self.quality_var = tk.IntVar(value=70)
        self.local_relay_var = tk.BooleanVar(value=False)

        self.status_var = tk.StringVar(value="Siap memulai sesi berbagi layar.")
        self.stats_var = tk.StringVar(value="Penonton: 0  |  FPS: 0.0  |  Upload: 0.0 KB/s")
        self._last_viewers = 0
        self._last_fps = 0.0
        self._last_kbps = 0.0
        self._has_worker_error = False

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self) -> None:
        pad = {"padx": 14, "pady": 6}
        container = ttk.Frame(self.root, padding=14)
        container.pack(fill="both", expand=True)

        title = ttk.Label(
            container,
            text="Web Screen Share Host",
            font=("Segoe UI", 15, "bold"),
        )
        title.pack(anchor="w", pady=(0, 4))

        subtitle = ttk.Label(
            container,
            text="Bagikan layar Windows kamu ke browser siapa saja lewat server relay internet.",
            foreground="#475569",
        )
        subtitle.pack(anchor="w", pady=(0, 12))

        form = ttk.LabelFrame(container, text="Konfigurasi Sesi", padding=12)
        form.pack(fill="x", pady=(0, 10))

        ttk.Label(form, text="URL Server Relay:").grid(row=0, column=0, sticky="w", pady=4)
        self.server_entry = ttk.Entry(form, textvariable=self.server_var, width=42)
        self.server_entry.grid(row=0, column=1, columnspan=2, sticky="ew", padx=(8, 0), pady=4)

        self.relay_check = ttk.Checkbutton(
            form,
            text="Jalankan Relay Server Lokal di Port 8000 (gunakan dengan cloudflared/ngrok)",
            variable=self.local_relay_var,
            command=self._toggle_local_relay,
        )
        self.relay_check.grid(row=1, column=0, columnspan=3, sticky="w", pady=(2, 8))

        ttk.Label(form, text="Room ID:").grid(row=2, column=0, sticky="w", pady=4)
        self.room_entry = ttk.Entry(form, textvariable=self.room_var, width=28)
        self.room_entry.grid(row=2, column=1, sticky="ew", padx=(8, 6), pady=4)
        ttk.Button(form, text="Acak", width=8, command=self._regen_room).grid(
            row=2, column=2, pady=4
        )

        ttk.Label(form, text="PIN Akses:").grid(row=3, column=0, sticky="w", pady=4)
        self.pin_entry = ttk.Entry(form, textvariable=self.pin_var, width=28)
        self.pin_entry.grid(row=3, column=1, sticky="ew", padx=(8, 6), pady=4)
        ttk.Button(form, text="Acak", width=8, command=self._regen_pin).grid(
            row=3, column=2, pady=4
        )

        form.columnconfigure(1, weight=1)

        quality_box = ttk.LabelFrame(container, text="Kualitas Layar", padding=12)
        quality_box.pack(fill="x", pady=(0, 12))

        ttk.Label(quality_box, text="Pilih Layar:").grid(row=0, column=0, sticky="w", pady=4)
        monitor_labels = [m["label"] for m in self.monitors]
        self.monitor_combo = ttk.Combobox(
            quality_box,
            textvariable=self.monitor_var,
            values=monitor_labels,
            state="readonly",
            width=36,
        )
        self.monitor_combo.grid(row=0, column=1, sticky="ew", padx=(8, 0), pady=4)

        ttk.Label(quality_box, text="Resolusi Maks:").grid(row=1, column=0, sticky="w", pady=4)
        self.width_combo = ttk.Combobox(
            quality_box,
            textvariable=self.width_var,
            values=list(self.WIDTH_OPTIONS.keys()),
            state="readonly",
            width=36,
        )
        self.width_combo.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=4)

        ttk.Label(quality_box, text="Target FPS (5-25):").grid(row=2, column=0, sticky="w", pady=4)
        fps_frame = ttk.Frame(quality_box)
        fps_frame.grid(row=2, column=1, sticky="ew", padx=(8, 0), pady=4)
        ttk.Scale(
            fps_frame,
            from_=5,
            to=25,
            orient="horizontal",
            variable=self.fps_var,
            command=lambda val: self.fps_var.set(int(float(val))),
        ).pack(side="left", fill="x", expand=True)
        ttk.Label(fps_frame, textvariable=self.fps_var, width=4).pack(side="right")

        ttk.Label(quality_box, text="Kualitas JPEG (40-90):").grid(
            row=3, column=0, sticky="w", pady=4
        )
        q_frame = ttk.Frame(quality_box)
        q_frame.grid(row=3, column=1, sticky="ew", padx=(8, 0), pady=4)
        ttk.Scale(
            q_frame,
            from_=40,
            to=90,
            orient="horizontal",
            variable=self.quality_var,
            command=lambda val: self.quality_var.set(int(float(val))),
        ).pack(side="left", fill="x", expand=True)
        ttk.Label(q_frame, textvariable=self.quality_var, width=4).pack(side="right")

        quality_box.columnconfigure(1, weight=1)

        btn_row = ttk.Frame(container)
        btn_row.pack(fill="x", pady=(0, 12))

        self.start_btn = ttk.Button(
            btn_row,
            text="Mulai Berbagi Layar",
            command=self._toggle_sharing,
        )
        self.start_btn.pack(side="left", fill="x", expand=True, padx=(0, 6))

        ttk.Button(
            btn_row,
            text="Salin Link Penonton",
            command=lambda: self._copy_link(include_pin=True),
        ).pack(side="left", padx=3)

        ttk.Button(
            btn_row,
            text="Salin Link (Tanpa PIN)",
            command=lambda: self._copy_link(include_pin=False),
        ).pack(side="left", padx=(3, 0))

        status_box = ttk.LabelFrame(container, text="Status Live", padding=10)
        status_box.pack(fill="x", **pad)
        self.status_label = ttk.Label(
            status_box,
            textvariable=self.status_var,
            wraplength=490,
            foreground="#0f172a",
        )
        self.status_label.pack(anchor="w")
        ttk.Label(status_box, textvariable=self.stats_var, foreground="#334155").pack(
            anchor="w", pady=(4, 0)
        )

    def _regen_room(self) -> None:
        if self.worker is None:
            self.room_var.set(generate_room_id())

    def _regen_pin(self) -> None:
        if self.worker is None:
            self.pin_var.set(generate_pin())

    def _toggle_local_relay(self) -> None:
        if self.local_relay_var.get():
            try:
                self.local_relay.start()
                self.status_label.config(foreground="#0f172a")
                self.status_var.set("Relay lokal aktif di http://localhost:8000")
            except Exception as exc:
                self.local_relay_var.set(False)
                self.status_label.config(foreground="#dc2626")
                self.status_var.set(f"Gagal menjalankan relay lokal: {exc}")
                messagebox.showerror("Gagal", f"Tidak bisa menjalankan relay lokal: {exc}")
        else:
            self.local_relay.stop()
            self.status_label.config(foreground="#0f172a")
            self.status_var.set("Relay lokal dihentikan.")

    def _selected_monitor_index(self) -> int:
        selected_label = self.monitor_var.get()
        for mon in self.monitors:
            if mon["label"] == selected_label:
                return mon["index"]
        return 1 if len(self.monitors) > 1 else 0

    def _toggle_sharing(self) -> None:
        if self.worker is not None:
            self.worker.stop()
            self.start_btn.config(state="disabled", text="Menghentikan...")
            return

        room_id = self.room_var.get().strip()
        pin = self.pin_var.get().strip()
        server_url = self.server_var.get().strip()

        if not room_id or not pin:
            messagebox.showwarning("Input Kurang", "Room ID dan PIN wajib diisi.")
            return

        try:
            # Validate share URL regardless, so Salin Link Penonton always works cleanly.
            build_share_link(server_url, room_id, pin=pin)
            if self.local_relay_var.get():
                if not self.local_relay.is_running:
                    self.local_relay.start()
                ws_url = build_ws_host_url("http://127.0.0.1:8000", room_id, pin)
            else:
                ws_url = build_ws_host_url(server_url, room_id, pin)
        except (ValueError, RuntimeError) as exc:
            messagebox.showerror("Gagal Memulai", str(exc))
            return

        max_width = self.WIDTH_OPTIONS.get(self.width_var.get(), 1280)
        self._has_worker_error = False
        self.status_label.config(foreground="#0f172a")
        self.start_btn.config(text="Berhenti Berbagi")
        self._set_inputs_enabled(False)

        self.worker = ScreenStreamWorker(
            ws_url=ws_url,
            monitor_index=self._selected_monitor_index(),
            max_width=max_width,
            fps=int(self.fps_var.get()),
            quality=int(self.quality_var.get()),
            on_status=self._handle_worker_status,
            on_stats=self._handle_worker_stats,
            on_stopped=self._handle_worker_stopped,
        )
        self.worker.start()

    def _set_inputs_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        self.server_entry.config(state=state)
        self.relay_check.config(state=state)
        self.room_entry.config(state=state)
        self.pin_entry.config(state=state)
        self.monitor_combo.config(state="readonly" if enabled else "disabled")
        self.width_combo.config(state="readonly" if enabled else "disabled")

    def _handle_worker_status(self, message: str, is_error: bool = False) -> None:
        def update() -> None:
            if is_error:
                self._has_worker_error = True
            self.status_label.config(foreground="#dc2626" if is_error else "#0f172a")
            self.status_var.set(message)

        self.root.after(0, update)

    def _handle_worker_stats(
        self,
        viewers: int,
        fps: float | None,
        kbps: float | None,
    ) -> None:
        def update() -> None:
            self._last_viewers = viewers
            if fps is not None:
                self._last_fps = fps
            if kbps is not None:
                self._last_kbps = kbps
            self.stats_var.set(
                f"Penonton: {self._last_viewers}  |  "
                f"FPS: {self._last_fps:.1f}  |  "
                f"Upload: {self._last_kbps:.1f} KB/s"
            )

        self.root.after(0, update)

    def _handle_worker_stopped(self) -> None:
        def reset() -> None:
            self.worker = None
            self.start_btn.config(state="normal", text="Mulai Berbagi Layar")
            self._set_inputs_enabled(True)
            self._last_viewers = 0
            self._last_fps = 0.0
            self._last_kbps = 0.0
            self.stats_var.set("Penonton: 0  |  FPS: 0.0  |  Upload: 0.0 KB/s")
            if not self._has_worker_error:
                self.status_label.config(foreground="#0f172a")
                self.status_var.set("Sesi berbagi layar berhenti.")

        self.root.after(0, reset)

    def _copy_link(self, include_pin: bool) -> None:
        server_url = self.server_var.get().strip()
        room_id = self.room_var.get().strip()
        pin = self.pin_var.get().strip() if include_pin else None
        if not server_url or not room_id:
            messagebox.showwarning("Data Kurang", "Pastikan Server URL dan Room ID terisi.")
            return
        try:
            link = build_share_link(server_url, room_id, pin=pin)
        except ValueError as exc:
            messagebox.showerror("URL Tidak Valid", str(exc))
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(link)
        self.status_label.config(foreground="#0f172a")
        self.status_var.set(f"Link disalin ke clipboard: {link}")

    def _on_close(self) -> None:
        if self.worker is not None:
            self.worker.stop()
        self.local_relay.stop()
        self.root.destroy()


def run_cli(args: argparse.Namespace) -> None:
    """Run host screen sharing in headless CLI mode."""
    room_id = args.room or generate_room_id()
    pin = args.pin or generate_pin()
    ws_url = build_ws_host_url(args.server, room_id, pin)
    share_url = build_share_link(args.server, room_id, pin)

    print(f"Room ID : {room_id}")
    print(f"PIN     : {pin}")
    print(f"Viewer  : {share_url}")

    stop_done = threading.Event()
    worker = ScreenStreamWorker(
        ws_url=ws_url,
        monitor_index=args.monitor,
        max_width=args.max_width,
        fps=args.fps,
        quality=args.quality,
        on_status=lambda msg, is_error=False: print(f"[STATUS] {msg}"),
        on_stats=lambda v, f, k: (
            print(f"[STATS] viewers={v} fps={f:.1f} upload={k:.1f}KB/s")
            if f is not None
            else None
        ),
        on_stopped=stop_done.set,
    )
    worker.start()
    try:
        while not stop_done.is_set():
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nMenghentikan sesi...")
        worker.stop()
        stop_done.wait(timeout=3.0)


def main() -> None:
    parser = argparse.ArgumentParser(description="Web Screen Share Host")
    parser.add_argument("--cli", action="store_true", help="Jalankan tanpa GUI (mode terminal)")
    parser.add_argument("--server", default="http://localhost:8000", help="URL server relay")
    parser.add_argument("--room", default="", help="Room ID kustom")
    parser.add_argument("--pin", default="", help="PIN akses kustom")
    parser.add_argument("--monitor", type=int, default=1, help="Index monitor (0=semua, 1=utama)")
    parser.add_argument("--max-width", type=int, default=1280, help="Lebar maksimum (0=asli)")
    parser.add_argument("--fps", type=int, default=12, help="Target FPS")
    parser.add_argument("--quality", type=int, default=70, help="Kualitas JPEG (20-95)")
    args = parser.parse_args()

    if args.cli:
        run_cli(args)
    else:
        root = tk.Tk()
        HostDesktopApp(root)
        root.mainloop()


if __name__ == "__main__":
    main()
