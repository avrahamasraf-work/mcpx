---
name: dust-3d
description: Generate editable Sand3D Python programs and downloadable 3D models (GLB/OBJ/STL/USDA) from 1-4 images or text using Sandflow Dust on Modal, or execute edited Sand3D programs on CPU.
---
# Dust 3D (`dust-3d`)

Cloud MCP server deployed on **Modal** (`modal/dust_3d/app.py`) powered by `Sandflow/dust-research-v1-9b` (CC BY-NC 4.0, non-commercial research weights).

## Authentication (Modal Proxy Auth)

The `/mcp` endpoint is protected at Modal's edge with `requires_proxy_auth=True` (unauthenticated calls return `401`). Clients can pass either:
- Separate headers: `Modal-Key: <MODAL_KEY>` and `Modal-Secret: <MODAL_SECRET>` (`wk-...` / `ws-...`)
- Combined Bearer header: `Authorization: Bearer <MODAL_KEY>.<MODAL_SECRET>`

Download links (`glb_url`) point to the separate `files_endpoint` with HMAC-SHA256 expiring signatures (`/files/<id>.<ext>?exp=...&sig=...`) so browsers and 3D viewers can fetch artifacts without receiving Modal credentials.

## Available Tools

- `generate_3d(images=None, text=None, form="parts", joints=False, largest_dimension=None, bbox=None, export_format="glb", strict_booleans=True, timeout_s=120, memory_mb=6144)`
  - Accepts **either** 1–4 `images` (HTTP(S) URLs, data URIs, or base64 strings) **or** a `text` description — never both.
  - `form`: `"parts"` (default, one function per part) or `"flat"` (single CAD feature tree).
  - `joints`: boolean (`false` by default).
  - `largest_dimension`: optional positive integer (mm) **or** `bbox`: `{"min":[x,y,z],"max":[x,y,z]}` (integer mm, never both).
  - `export_format`: `"glb"` (default), `"obj"`, `"stl"`, or `"usda"`.
  - Retries Sand3D execution failures at temperatures `0.0 -> 0.3 -> 0.5`.
  - Returns `{status, program, glb_url, export_format, bytes, attempts, temperature_used, details, error}`.
- `run_sand3d(program, form="auto", joints=False, export_format="glb", strict_booleans=True, timeout_s=120, memory_mb=6144)`
  - Executes an edited Sand3D Python program inside an ephemeral, networkless, secretless CPU Modal Sandbox — **never wakes the GPU**.
  - Returns `{status, glb_url, export_format, bytes, details, error}`.
