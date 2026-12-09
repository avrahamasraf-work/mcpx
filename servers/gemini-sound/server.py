# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "mcp>=2.0.0",
#   "google-genai>=1.0.0",
#   "google-auth>=2.29.0",
#   "httpx>=0.27.0",
# ]
# ///
"""MCPX stdio MCP server for generating speech/audio via the Google Gemini API.

Launched by mcpx-gateway via `uv run --script /servers/gemini-sound/server.py` and
exposed behind Caddy HTTPS + Bearer auth at `/gemini-sound/mcp`. Uses
GEMINI_TOKEN from the gateway environment, optionally saves generated WAV audio
to Google Drive with a public link, and logs to
`<MCPX_LOG_DIR>/servers/gemini-sound.log` plus stderr.
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
from functools import lru_cache
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import mimetypes
import os
from pathlib import Path
import re
import secrets
import sys
from typing import Any
import wave

import httpx
from mcp import types as mcp_types
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

SERVER_NAME = "gemini-sound"
DEFAULT_MODEL = (
    (os.environ.get("GEMINI_SOUND_MODEL") or "").strip() or "gemini-3.8-flash-tts"
)
DEFAULT_VOICE = "Kore"
DEFAULT_PCM_RATE = 24000
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3

GOOGLE_OAUTH_TOKEN_URI = "https://oauth2.googleapis.com/token"
GOOGLE_DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
GOOGLE_DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"

RATE_PATTERN = re.compile(r"rate=(\d+)", re.IGNORECASE)

PREBUILT_VOICES: tuple[str, ...] = (
    "Kore",
    "Puck",
    "Charon",
    "Fenrir",
    "Aoede",
    "Leda",
    "Orus",
    "Zephyr",
)


def _configure_logging() -> logging.Logger:
    logger = logging.getLogger(SERVER_NAME)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    if logger.handlers:
        return logger

    formatter = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(formatter)
    logger.addHandler(stderr_handler)

    log_dir = Path((os.environ.get("MCPX_LOG_DIR") or "").strip() or "/var/log/mcpx")
    log_file = log_dir / "servers" / f"{SERVER_NAME}.log"
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_file,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
    except OSError as exc:
        logger.warning("File logging disabled (%s): %s", log_file, exc)

    return logger


logger = _configure_logging()
mcp = MCPServer(SERVER_NAME)

_drive_creds_lock = asyncio.Lock()
_drive_creds_key: tuple[str, str, str, str] | None = None
_drive_creds: Any = None


@lru_cache(maxsize=1)
def _build_client(api_key: str) -> object:
    from google import genai

    return genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})


def _get_client() -> object:
    api_key = (os.environ.get("GEMINI_TOKEN") or "").strip()
    if not api_key:
        raise ToolError(
            "GEMINI_TOKEN is not set. Add it to mcpx.mcps.env before calling gemini-sound tools."
        )
    return _build_client(api_key)


def _extract_audio_from_response(response: object) -> tuple[bytes, str]:
    candidates = getattr(response, "candidates", None) or []
    for candidate in candidates:
        content = getattr(candidate, "content", None)
        parts = getattr(content, "parts", None) or []
        for part in parts:
            inline_data = getattr(part, "inline_data", None)
            if inline_data is None:
                continue
            raw_data = getattr(inline_data, "data", None)
            if not raw_data:
                continue
            audio_bytes = (
                base64.b64decode(raw_data) if isinstance(raw_data, str) else bytes(raw_data)
            )
            mime_type = (getattr(inline_data, "mime_type", None) or "").strip()
            return audio_bytes, mime_type
    raise ToolError("Gemini response did not include any inline audio data.")


def _parse_sample_rate(mime_type: str) -> int:
    match = RATE_PATTERN.search(mime_type)
    if match:
        rate = int(match.group(1))
        if rate > 0:
            return rate
    return DEFAULT_PCM_RATE


def _is_raw_pcm(mime_type: str, audio_bytes: bytes) -> bool:
    if len(audio_bytes) >= 12 and audio_bytes[:4] == b"RIFF" and audio_bytes[8:12] == b"WAVE":
        return False
    normalized = mime_type.strip().lower()
    if not normalized:
        return True
    base_mime = normalized.split(";", 1)[0].strip()
    return base_mime in ("audio/l16", "audio/pcm", "audio/raw") or "pcm" in base_mime


def _wrap_pcm_as_wav(pcm_bytes: bytes, sample_rate: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm_bytes)
    return buffer.getvalue()


def _drive_credential_spec() -> tuple[str, str, str, str]:
    client_id = (os.environ.get("GOOGLE_DRIVE_CLIENT_ID") or "").strip()
    client_secret = (os.environ.get("GOOGLE_DRIVE_CLIENT_SECRET") or "").strip()
    refresh_token = (os.environ.get("GOOGLE_DRIVE_REFRESH_TOKEN") or "").strip()
    token_uri = (os.environ.get("GOOGLE_DRIVE_TOKEN_URI") or "").strip() or GOOGLE_OAUTH_TOKEN_URI

    if not (client_id and client_secret and refresh_token):
        raise ToolError(
            "Google Drive credentials are not configured. Set "
            "GOOGLE_DRIVE_CLIENT_ID, GOOGLE_DRIVE_CLIENT_SECRET, and GOOGLE_DRIVE_REFRESH_TOKEN "
            "in mcpx.mcps.env."
        )
    return client_id, client_secret, refresh_token, token_uri


def _build_drive_credentials(spec: tuple[str, str, str, str] | None = None) -> Any:
    """Build Google Drive OAuth 2.0 credentials from environment variables."""
    from google.oauth2 import credentials as oauth2_credentials

    client_id, client_secret, refresh_token, token_uri = spec or _drive_credential_spec()
    return oauth2_credentials.Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri=token_uri,
        client_id=client_id,
        client_secret=client_secret,
    )


async def _get_drive_access_token() -> str:
    global _drive_creds, _drive_creds_key
    from google.auth.transport.requests import Request

    spec = _drive_credential_spec()

    async with _drive_creds_lock:
        if (
            _drive_creds is not None
            and _drive_creds_key == spec
            and getattr(_drive_creds, "valid", False)
            and getattr(_drive_creds, "token", None)
        ):
            return str(_drive_creds.token)

        if _drive_creds is None or _drive_creds_key != spec:
            _drive_creds = _build_drive_credentials(spec)
            _drive_creds_key = spec

        creds = _drive_creds

        def _refresh() -> str:
            creds.refresh(Request())
            token = getattr(creds, "token", None)
            if not token:
                raise ToolError("Failed to obtain Google Drive access token.")
            return str(token)

        try:
            return await asyncio.to_thread(_refresh)
        except ToolError:
            raise
        except Exception as exc:
            raise ToolError(
                "Google Drive token refresh failed. Check GOOGLE_DRIVE_CLIENT_ID, "
                "GOOGLE_DRIVE_CLIENT_SECRET, and GOOGLE_DRIVE_REFRESH_TOKEN."
            ) from exc


def _build_drive_filename(drive_filename: str | None, mime_type: str) -> str:
    ext = ".wav" if mime_type == "audio/wav" else (mimetypes.guess_extension(mime_type) or ".wav")
    cleaned = (drive_filename or "").strip()
    if cleaned:
        cleaned = Path(cleaned).name
        if "." not in cleaned:
            cleaned = f"{cleaned}{ext}"
        return cleaned
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"gemini-sound-{stamp}-{secrets.token_hex(3)}{ext}"


async def _upload_to_google_drive(
    audio_bytes: bytes,
    mime_type: str,
    drive_filename: str | None,
    drive_folder_id: str | None,
    share_public: bool,
) -> dict[str, object]:
    access_token = await _get_drive_access_token()
    filename = _build_drive_filename(drive_filename, mime_type)
    folder_id = (drive_folder_id or "").strip() or (
        os.environ.get("GOOGLE_DRIVE_FOLDER_ID") or ""
    ).strip()

    metadata: dict[str, object] = {
        "name": filename,
        "mimeType": mime_type,
    }
    if folder_id:
        metadata["parents"] = [folder_id]

    boundary = f"mcpx-{secrets.token_hex(12)}"
    metadata_bytes = json.dumps(metadata).encode("utf-8")
    multipart_body = (
        f"--{boundary}\r\n"
        f"Content-Type: application/json; charset=UTF-8\r\n\r\n"
    ).encode("utf-8") + metadata_bytes + (
        f"\r\n--{boundary}\r\n"
        f"Content-Type: {mime_type}\r\n\r\n"
    ).encode("utf-8") + audio_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

    auth_headers = {"Authorization": f"Bearer {access_token}"}

    async with httpx.AsyncClient(timeout=60.0) as http_client:
        upload_resp = await http_client.post(
            GOOGLE_DRIVE_UPLOAD_URL,
            params={
                "uploadType": "multipart",
                "supportsAllDrives": "true",
                "fields": "id,name,webViewLink,webContentLink",
            },
            headers={
                **auth_headers,
                "Content-Type": f"multipart/related; boundary={boundary}",
            },
            content=multipart_body,
        )
        if upload_resp.status_code >= 400:
            raise ToolError(
                f"Google Drive upload failed (HTTP {upload_resp.status_code}): "
                f"{upload_resp.text[:500]}"
            )
        file_info = upload_resp.json()
        file_id = file_info["id"]

        if share_public:
            perm_resp = await http_client.post(
                f"{GOOGLE_DRIVE_FILES_URL}/{file_id}/permissions",
                params={"supportsAllDrives": "true"},
                headers={**auth_headers, "Content-Type": "application/json"},
                json={"role": "reader", "type": "anyone"},
            )
            if perm_resp.status_code >= 400:
                raise ToolError(
                    f"Google Drive public sharing failed for file {file_id} "
                    f"(HTTP {perm_resp.status_code}): {perm_resp.text[:500]}"
                )

    web_view_link = file_info.get("webViewLink") or f"https://drive.google.com/file/d/{file_id}/view"
    download_link = (
        file_info.get("webContentLink")
        or f"https://drive.google.com/uc?id={file_id}&export=download"
    )
    logger.info(
        "Uploaded sound to Google Drive file_id=%s name=%s public=%s folder=%s",
        file_id,
        file_info.get("name", filename),
        share_public,
        folder_id or "root",
    )
    return {
        "file_id": file_id,
        "file_name": file_info.get("name", filename),
        "mime_type": mime_type,
        "bytes": len(audio_bytes),
        "public": share_public,
        "web_view_link": web_view_link,
        "download_link": download_link,
    }


@mcp.tool()
async def gemini_generate_sound(
    text: str,
    voice: str = DEFAULT_VOICE,
    model: str | None = None,
    save_to_drive: bool = False,
    drive_filename: str | None = None,
    drive_folder_id: str | None = None,
    share_public: bool = True,
) -> list[mcp_types.AudioContent | mcp_types.TextContent]:
    """Generate spoken audio from text using Google Gemini and return playable WAV audio.

    Args:
        text: The text prompt or script to synthesize into audio.
        voice: Gemini prebuilt voice name (defaults to Kore).
        model: Optional Gemini TTS model name (defaults to GEMINI_SOUND_MODEL or gemini-3.8-flash-tts).
        save_to_drive: If true, upload the generated audio to Google Drive and return the link alongside the audio.
        drive_filename: Optional filename for the Google Drive file (defaults to timestamped gemini-sound-*.wav).
        drive_folder_id: Optional Google Drive folder ID (defaults to GOOGLE_DRIVE_FOLDER_ID env var or Drive root).
        share_public: When save_to_drive is true, grant anyone-with-link read access (defaults to true).
    """
    from google.genai import types as genai_types

    chosen_model = (model or "").strip() or DEFAULT_MODEL
    chosen_voice = (voice or "").strip() or DEFAULT_VOICE

    logger.info(
        "Generating sound model=%s voice=%s text_len=%d save_to_drive=%s",
        chosen_model,
        chosen_voice,
        len(text),
        save_to_drive,
    )

    try:
        client = _get_client()
        config = genai_types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=genai_types.SpeechConfig(
                voice_config=genai_types.VoiceConfig(
                    prebuilt_voice_config=genai_types.PrebuiltVoiceConfig(
                        voice_name=chosen_voice
                    )
                )
            ),
        )

        response = await client.aio.models.generate_content(
            model=chosen_model,
            contents=text,
            config=config,
        )

        raw_bytes, mime_type = _extract_audio_from_response(response)
        if _is_raw_pcm(mime_type, raw_bytes):
            wav_bytes = _wrap_pcm_as_wav(raw_bytes, _parse_sample_rate(mime_type))
            output_mime = "audio/wav"
        else:
            wav_bytes = raw_bytes
            base_mime = mime_type.split(";", 1)[0].strip().lower()
            output_mime = "audio/wav" if base_mime in ("", "audio/wav", "audio/x-wav") else base_mime
    except ToolError as exc:
        logger.warning("Failed generating sound model=%s voice=%s: %s", chosen_model, chosen_voice, exc)
        raise
    except Exception as exc:
        logger.exception("Failed generating sound model=%s voice=%s", chosen_model, chosen_voice)
        raise ToolError(f"Gemini TTS generation failed: {exc}") from exc

    logger.info(
        "Generated sound model=%s voice=%s input_mime=%s output_mime=%s bytes=%d",
        chosen_model,
        chosen_voice,
        mime_type or "unknown",
        output_mime,
        len(wav_bytes),
    )

    encoded_audio = base64.b64encode(wav_bytes).decode("ascii")
    results: list[mcp_types.AudioContent | mcp_types.TextContent] = [
        mcp_types.AudioContent(
            type="audio",
            data=encoded_audio,
            mimeType=output_mime,
        )
    ]

    if save_to_drive:
        try:
            drive_result = await _upload_to_google_drive(
                audio_bytes=wav_bytes,
                mime_type=output_mime,
                drive_filename=drive_filename,
                drive_folder_id=drive_folder_id,
                share_public=share_public,
            )
            drive_result["model"] = chosen_model
            drive_result["voice"] = chosen_voice
            results.append(
                mcp_types.TextContent(
                    type="text",
                    text=json.dumps(drive_result, indent=2),
                )
            )
        except ToolError as exc:
            logger.warning("Failed uploading generated sound to Google Drive: %s", exc)
            raise
        except Exception as exc:
            logger.exception("Failed uploading generated sound to Google Drive")
            raise ToolError(f"Google Drive upload failed: {exc}") from exc

    return results


@mcp.tool()
def gemini_sound_list_voices() -> list[str]:
    """Return the list of supported Gemini prebuilt voice names for audio generation."""
    return list(PREBUILT_VOICES)


if __name__ == "__main__":
    logger.info("Starting %s MCP server (default_model=%s)", SERVER_NAME, DEFAULT_MODEL)
    mcp.run(transport="stdio")
