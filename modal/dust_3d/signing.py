"""HMAC-SHA256 expiring download URL signing and verification for `dust-3d`.

Fits into MCPX's `dust-3d` Modal service so browsers and 3D viewers can fetch
exported GLB/OBJ/STL/USDA artifacts from `files_endpoint` without receiving
Modal Proxy Auth credentials. Uses only Python stdlib with constant-time checks.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from urllib.parse import urlencode

ARTIFACT_NAME_RE = re.compile(r"^[a-f0-9]{32}\.(glb|obj|stl|usda)$")
CONTENT_TYPES: dict[str, str] = {
    "glb": "model/gltf-binary",
    "obj": "text/plain; charset=utf-8",
    "stl": "model/stl",
    "usda": "text/plain; charset=utf-8",
}


def _compute_signature(filename: str, exp: int, secret: str) -> str:
    payload = f"{filename}:{exp}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def sign_download_url(
    base_url: str,
    filename: str,
    secret: str,
    ttl_s: int = 86400,
    *,
    now: int | None = None,
) -> str:
    """Return an expiring HMAC-signed URL for a validated artifact filename."""
    if not ARTIFACT_NAME_RE.fullmatch(filename):
        raise ValueError(f"Invalid artifact filename: {filename!r}")
    if not secret:
        raise ValueError("Download signing secret is not configured.")
    exp = int(time.time() if now is None else now) + max(1, int(ttl_s))
    sig = _compute_signature(filename, exp, secret)
    query = urlencode({"exp": str(exp), "sig": sig})
    return f"{base_url.rstrip('/')}/files/{filename}?{query}"


def verify_download_request(
    filename: str,
    exp: str | None,
    sig: str | None,
    secret: str,
    *,
    now: int | None = None,
) -> bool:
    """Validate artifact filename, expiry timestamp, and HMAC signature."""
    if not secret or not exp or not sig:
        return False
    if not ARTIFACT_NAME_RE.fullmatch(filename):
        return False
    if not exp.isdigit():
        return False
    exp_int = int(exp)
    current = int(time.time() if now is None else now)
    if exp_int < current:
        return False
    expected_sig = _compute_signature(filename, exp_int, secret)
    return hmac.compare_digest(sig, expected_sig)
