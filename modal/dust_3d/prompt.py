"""Exact Dust prompt formatting and Sandflow image preprocessing helpers.

Fits into MCPX's `dust-3d` Modal service as the shared preprocessing contract
used by `mcp_endpoint` before invoking `DustModel`. Matches the
`Sandflow/dust-research-v1-9b` model card, `chat_template.jinja`, and
`Sandflow-ai/comfyui-dust` (`generate/prompt.py` and `generate/views.py`).
"""

from __future__ import annotations

import base64
import binascii
import io
import ipaddress
import json
import math
import re
import socket
from typing import Any
from urllib.parse import urlparse

SYSTEM_PROMPT = "You are a Sandflow 3D model."
VISION_TOKEN = "<|vision_start|><|image_pad|><|vision_end|>"
VALID_FORMS: tuple[str, ...] = ("parts", "flat")
MAX_IMAGES = 4
PHOTO_MAX_PIXELS = 512 * 512
SIZE_FACTOR = 32
DEFAULT_MAX_IMAGE_BYTES = 20 * 1024 * 1024
_DATA_URI_RE = re.compile(r"^data:image/[a-zA-Z0-9.+-]+;base64,(.+)$", re.DOTALL)


def _require_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer without decimal points, got {value!r}")
    return value


def build_header(
    form: str = "parts",
    joints: bool = False,
    bbox: dict[str, Any] | None = None,
    largest_dimension: int | None = None,
) -> dict[str, Any]:
    """Build the Dust JSON header with exact key order and integer dimensions (mm, z-up)."""
    if form not in VALID_FORMS:
        raise ValueError(f"form must be one of {VALID_FORMS}, got {form!r}")
    if bbox is not None and largest_dimension is not None:
        raise ValueError("Specify either 'bbox' or 'largest_dimension', never both.")

    header: dict[str, Any] = {
        "task": "generate",
        "lang": "sand3d",
        "version": "1.x.x",
        "form": form,
        "joints": bool(joints),
    }

    if bbox is not None:
        if not isinstance(bbox, dict) or set(bbox.keys()) != {"min", "max"}:
            raise ValueError("bbox must be an object with exact keys 'min' and 'max'.")
        raw_min = bbox["min"]
        raw_max = bbox["max"]
        if not (isinstance(raw_min, (list, tuple)) and len(raw_min) == 3):
            raise ValueError("bbox.min must be a 3-element list of integers [x, y, z].")
        if not (isinstance(raw_max, (list, tuple)) and len(raw_max) == 3):
            raise ValueError("bbox.max must be a 3-element list of integers [x, y, z].")
        min_vals = [_require_int(v, f"bbox.min[{i}]") for i, v in enumerate(raw_min)]
        max_vals = [_require_int(v, f"bbox.max[{i}]") for i, v in enumerate(raw_max)]
        for i in range(3):
            if min_vals[i] >= max_vals[i]:
                raise ValueError(
                    f"bbox.min[{i}] ({min_vals[i]}) must be strictly less than bbox.max[{i}] ({max_vals[i]})."
                )
        header["bbox"] = {"min": min_vals, "max": max_vals}
    elif largest_dimension is not None:
        dim = _require_int(largest_dimension, "largest_dimension")
        if dim <= 0:
            raise ValueError(f"largest_dimension must be a positive integer, got {dim}.")
        header["largest_dimension"] = dim

    return header


def format_header_json(header: dict[str, Any]) -> str:
    """Serialize a Dust header dict as one-line compact JSON with no spaces."""
    return json.dumps(header, separators=(",", ":"), ensure_ascii=False)


def build_prompt(
    num_images: int = 0,
    text: str | None = None,
    *,
    form: str = "parts",
    joints: bool = False,
    bbox: dict[str, Any] | None = None,
    largest_dimension: int | None = None,
) -> str:
    """Build the exact Qwen3.5/Dust chat prompt without a `<think>` block."""
    cleaned_text = (text or "").strip()
    has_images = num_images > 0
    has_text = bool(cleaned_text)

    if has_images and has_text:
        raise ValueError("Provide either 1-4 images OR a text description, never both.")
    if not has_images and not has_text:
        raise ValueError("Provide either 1-4 images or a non-empty text description.")
    if num_images < 0 or num_images > MAX_IMAGES:
        raise ValueError(f"Dust supports between 1 and {MAX_IMAGES} images, got {num_images}.")

    header = build_header(
        form=form,
        joints=joints,
        bbox=bbox,
        largest_dimension=largest_dimension,
    )
    header_json = format_header_json(header)
    body = "\n".join([VISION_TOKEN] * num_images) if has_images else cleaned_text
    user_content = f"{header_json}\n\n{body}"
    return (
        f"<|im_start|>system\n{SYSTEM_PROMPT}<|im_end|>\n"
        f"<|im_start|>user\n{user_content}<|im_end|>\n"
        f"<|im_start|>assistant\n"
    )


def photo_size(width: int, height: int) -> tuple[int, int]:
    """Compute target (width, height): multiples of 32 and width * height <= 512^2."""
    if min(width, height) <= 0 or max(width, height) / min(width, height) > 200:
        raise ValueError(f"Unsupported image dimensions / aspect ratio: {width}x{height}")
    w = max(SIZE_FACTOR, round(width / SIZE_FACTOR) * SIZE_FACTOR)
    h = max(SIZE_FACTOR, round(height / SIZE_FACTOR) * SIZE_FACTOR)
    if w * h > PHOTO_MAX_PIXELS:
        beta = math.sqrt(width * height / PHOTO_MAX_PIXELS)
        w = max(SIZE_FACTOR, math.floor(width / beta / SIZE_FACTOR) * SIZE_FACTOR)
        h = max(SIZE_FACTOR, math.floor(height / beta / SIZE_FACTOR) * SIZE_FACTOR)
    return int(w), int(h)


def preprocess_image(image_bytes: bytes) -> bytes:
    """Flatten alpha onto white RGB, resize with LANCZOS to `photo_size`, return PNG bytes."""
    from PIL import Image

    with Image.open(io.BytesIO(image_bytes)) as raw:
        rgba = raw.convert("RGBA")
        rgb = Image.new("RGB", rgba.size, "white")
        rgb.paste(rgba, mask=rgba.getchannel("A"))
        target = photo_size(*rgb.size)
        resized = rgb.resize(target, Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        resized.save(buf, format="PNG")
        return buf.getvalue()


def _is_disallowed_ip(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _assert_safe_public_host(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Image URL scheme must be http or https, got {parsed.scheme!r}")
    host = parsed.hostname
    if not host:
        raise ValueError(f"Image URL is missing a hostname: {url!r}")
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve image host '{host}': {exc}") from exc
    if not infos:
        raise ValueError(f"No DNS records found for image host '{host}'")
    for info in infos:
        ip_addr = info[4][0]
        if _is_disallowed_ip(ip_addr):
            raise ValueError(f"Image URL host '{host}' resolves to a disallowed IP address.")


async def fetch_and_decode_image(
    source: str,
    *,
    max_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
    timeout_s: float = 20.0,
) -> bytes:
    """Decode an image supplied as an http(s) URL, data URI, or raw base64 string."""
    import httpx

    cleaned = (source or "").strip()
    if not cleaned:
        raise ValueError("Image entry must be a non-empty URL, data URI, or base64 string.")

    if cleaned.startswith(("http://", "https://")):
        _assert_safe_public_host(cleaned)
        async with httpx.AsyncClient(timeout=timeout_s, follow_redirects=False) as client:
            async with client.stream("GET", cleaned) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location", "")
                    if not location:
                        raise ValueError("Image URL returned a redirect with no Location header.")
                    _assert_safe_public_host(location)
                    async with client.stream("GET", location) as redirected:
                        redirected.raise_for_status()
                        return await _read_capped_stream(redirected, max_bytes)
                resp.raise_for_status()
                return await _read_capped_stream(resp, max_bytes)

    match = _DATA_URI_RE.match(cleaned)
    raw_b64 = match.group(1) if match else cleaned
    raw_b64 = "".join(raw_b64.split())
    try:
        decoded = base64.b64decode(raw_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"Invalid base64 image payload: {exc}") from exc
    if not decoded:
        raise ValueError("Decoded base64 image payload is empty.")
    if len(decoded) > max_bytes:
        raise ValueError(f"Decoded image exceeds maximum allowed size ({max_bytes} bytes).")
    return decoded


async def _read_capped_stream(response: Any, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"Downloaded image exceeds maximum allowed size ({max_bytes} bytes).")
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        raise ValueError("Downloaded image body is empty.")
    return data
