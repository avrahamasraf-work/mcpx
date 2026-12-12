---
name: gemini-sound
description: Generate spoken WAV audio from text using Google Gemini TTS and optionally upload to Google Drive with a shareable public link.
server: gemini-sound
---
# Gemini Sound (`gemini-sound`)

Use this skill to synthesize speech/audio via the `gemini-sound` server.

## Available Tools

- `gemini_sound_list_voices()` — returns the supported prebuilt Gemini voices:
  `Kore` (default), `Puck`, `Charon`, `Fenrir`, `Aoede`, `Leda`, `Orus`, `Zephyr`.
- `gemini_generate_sound(text, voice="Kore", model=None, save_to_drive=False, drive_filename=None, drive_folder_id=None, share_public=True)`:
  - `text`: prompt or script to synthesize into spoken audio.
  - `voice`: one of the prebuilt voice names above (defaults to `Kore`).
  - `model`: optional Gemini TTS model override (defaults to `GEMINI_SOUND_MODEL` or `gemini-3.8-flash-tts`).
  - `save_to_drive`: set `true` to upload the generated WAV file to Google Drive and return Drive metadata (`file_id`, `file_name`, `bytes`, `web_view_link`, `download_link`, `public`) alongside the audio.
  - `drive_filename`: optional custom filename (auto-suffixed `.wav` if omitted; defaults to timestamped `gemini-sound-*.wav`).
  - `drive_folder_id`: optional destination Drive folder ID (defaults to `GOOGLE_DRIVE_FOLDER_ID` or Drive root).
  - `share_public`: when `save_to_drive=true`, grants anyone-with-link read access (default `true`).

## Output Format

- Returns MCP `AudioContent` (`mimeType: "audio/wav"`, base64-encoded RIFF/WAVE payload; raw PCM responses are automatically wrapped with a WAV header).
- When `save_to_drive=true`, appends a second `TextContent` JSON block containing `web_view_link` and `download_link`.
- Over REST (`POST /gemini-sound/gemini_generate_sound`), `result` contains the content array (audio item plus optional Drive JSON text item).
