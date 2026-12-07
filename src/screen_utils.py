from __future__ import annotations

from collections.abc import Callable
import io
from pathlib import Path
from PIL import Image, ImageGrab

MAX_TELEGRAM_DIMENSION_SUM = 9500


def _grab_default() -> Image.Image:
    try:
        return ImageGrab.grab(all_screens=False)
    except OSError:
        return ImageGrab.grab(all_screens=True)


def _prepare_screen_image(grabber: Callable[[], Image.Image] | None = None) -> Image.Image:
    fn = grabber or _grab_default
    img = fn()

    if img.mode != "RGB":
        img = img.convert("RGB")

    w, h = img.size
    if (w + h) > MAX_TELEGRAM_DIMENSION_SUM and (w + h) > 0:
        scale = MAX_TELEGRAM_DIMENSION_SUM / float(w + h)
        new_size = (max(1, int(w * scale)), max(1, int(h * scale)))
        img = img.resize(new_size, Image.Resampling.LANCZOS)
    return img


def capture_screen_bytes(
    grabber: Callable[[], Image.Image] | None = None,
) -> bytes:
    """Capture the screen and encode as JPEG strictly in RAM without touching disk."""
    img = _prepare_screen_image(grabber=grabber)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88, optimize=True)
    return buf.getvalue()


def capture_screen_png(
    output_path: Path,
    grabber: Callable[[], Image.Image] | None = None,
) -> Path:
    """Capture the screen and save an optimized RGB image to `output_path`."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    img = _prepare_screen_image(grabber=grabber)
    ext = output_path.suffix.lower()
    if ext in {".jpg", ".jpeg"}:
        img.save(output_path, format="JPEG", quality=88, optimize=True)
    else:
        img.save(output_path, format="PNG", optimize=True)
    return output_path
