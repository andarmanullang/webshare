"""Screen capture and JPEG compression utilities for Windows/desktop hosts."""

from __future__ import annotations

import io
from typing import Any

from PIL import Image
import mss


def list_monitors() -> list[dict[str, Any]]:
    """Return available displays with human-readable labels."""
    result: list[dict[str, Any]] = []
    with mss.MSS() as sct:
        for idx, mon in enumerate(sct.monitors):
            if idx == 0:
                label = f"Semua Monitor ({mon['width']}x{mon['height']})"
            else:
                label = f"Monitor {idx} ({mon['width']}x{mon['height']})"
            result.append(
                {
                    "index": idx,
                    "width": mon["width"],
                    "height": mon["height"],
                    "label": label,
                }
            )
    return result


def encode_image_to_jpeg(
    img: Image.Image,
    max_width: int = 1280,
    quality: int = 70,
) -> tuple[bytes, int, int]:
    """Resize if wider than max_width and encode an RGB Image as JPEG bytes."""
    if max_width > 0 and img.width > max_width:
        scale = max_width / float(img.width)
        new_height = max(1, int(img.height * scale))
        img = img.resize((max_width, new_height), Image.Resampling.BILINEAR)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=max(20, min(95, quality)), optimize=False)
    return buf.getvalue(), img.width, img.height


def capture_jpeg_frame(
    sct: Any,
    monitor_index: int = 1,
    max_width: int = 1280,
    quality: int = 70,
) -> tuple[bytes, int, int]:
    """Capture a monitor screenshot and return (jpeg_bytes, width, height)."""
    monitors = sct.monitors
    if monitor_index < 0 or monitor_index >= len(monitors):
        monitor_index = 1 if len(monitors) > 1 else 0

    raw = sct.grab(monitors[monitor_index])
    img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    return encode_image_to_jpeg(img, max_width=max_width, quality=quality)
