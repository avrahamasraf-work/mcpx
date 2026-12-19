"""Live end-to-end integration test suite for the deployed Modal `dust-3d` MCP server.

Fits into MCPX's integration-only testing policy (no mocks, no trivial unit tests).
Verifies weight caching, Proxy Auth (`Modal-Key`/`Modal-Secret` and `Authorization: Bearer`),
MCP `initialize`/`tools/list`, `run_sand3d` GLB export + HMAC URL enforcement,
sandbox isolation, `generate_3d` (text + real image) with timings, and daily cleanup.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import httpx
import modal

APP_NAME = os.environ.get("DUST_APP_NAME", "dust-3d").strip() or "dust-3d"
MODAL_ENV = (os.environ.get("MODAL_ENVIRONMENT") or "").strip() or None
DEFAULT_ENV_FILE = Path("/home/avreymi/mcpx/env/mcpx.mcps.env")
TEST_IMAGE_URL = (
    "https://raw.githubusercontent.com/Sandflow-ai/comfyui-dust/main/example_workflows/dust_example_teapot.png"
)

VALID_BRACKET_PROGRAM = """
import sand3d as s3d

def l_bracket():
    base = s3d.box("base", 60, 40, 6)
    wall = s3d.at(s3d.box("wall", 6, 40, 40), x=27, z=0)
    bracket = s3d.join(base, wall)
    hole = s3d.at(s3d.cylinder("hole", 8, 16), x=-12, y=0, z=-5)
    return s3d.cut(bracket, hole)
""".strip()


def _load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        match = re.match(r"^([A-Za-z0-9_-]+)\s*[:=]\s*(.*)$", line)
        if not match:
            continue
        key, val = match.group(1), match.group(2).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key] = val
    return values


def _get_credentials() -> tuple[str, str, list[str]]:
    env_path = Path(os.environ.get("ENV_FILE") or DEFAULT_ENV_FILE)
    loaded = _load_env_file(env_path)

    for key in ("MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET"):
        if not os.environ.get(key) and loaded.get(key):
            os.environ[key] = loaded[key]

    modal_key = os.environ.get("MODAL_KEY") or loaded.get("MODAL_KEY") or loaded.get("Modal-Key") or ""
    modal_secret = (
        os.environ.get("MODAL_SECRET") or loaded.get("MODAL_SECRET") or loaded.get("Modal-Secret") or ""
    )
    if not modal_key or not modal_secret:
        raise RuntimeError(f"MODAL_KEY (wk-...) and MODAL_SECRET (ws-...) must be set in {env_path}")

    secret_substrings = [
        val
        for key, val in {**loaded, **os.environ}.items()
        if val
        and len(val) >= 8
        and any(tok in key.upper() for tok in ("TOKEN", "SECRET", "KEY", "PASSWORD"))
    ]
    return modal_key, modal_secret, secret_substrings


def _parse_mcp_response(resp: httpx.Response) -> dict[str, Any]:
    resp.raise_for_status()
    ctype = resp.headers.get("content-type", "")
    if "application/json" in ctype:
        return resp.json()
    # Streamable HTTP may reply as SSE (`data: {...}`).
    for line in resp.text.splitlines():
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload:
                return json.loads(payload)
    raise RuntimeError(f"Could not parse MCP response (content-type={ctype!r}): {resp.text[:300]}")


async def _mcp_rpc(
    client: httpx.AsyncClient,
    mcp_url: str,
    headers: dict[str, str],
    method: str,
    params: dict[str, Any] | None = None,
    req_id: int = 1,
) -> dict[str, Any]:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        body["params"] = params
    req_headers = {
        **headers,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    resp = await client.post(mcp_url, headers=req_headers, json=body)
    return _parse_mcp_response(resp)


async def _call_tool(
    client: httpx.AsyncClient,
    mcp_url: str,
    headers: dict[str, str],
    name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    data = await _mcp_rpc(
        client,
        mcp_url,
        headers,
        "tools/call",
        {"name": name, "arguments": arguments},
    )
    if "error" in data:
        raise RuntimeError(f"MCP RPC error calling {name}: {data['error']}")
    result = data.get("result", {})
    if result.get("isError"):
        raise RuntimeError(f"Tool {name} returned isError=True: {result.get('content')}")
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured.get("result", structured) if "result" in structured and len(structured) == 1 else structured
    content = result.get("content") or []
    for item in content:
        if item.get("type") == "text":
            return json.loads(item["text"])
    raise RuntimeError(f"Unexpected tool response format for {name}: {result}")


def _assert_no_secrets(label: str, text: str, secret_substrings: list[str]) -> None:
    for secret in secret_substrings:
        if secret in text:
            raise AssertionError(f"Secret leak detected in {label}!")


def _tamper_url(url: str, *, mode: str) -> str:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    if mode == "unsigned":
        new_query = ""
    elif mode == "bad_sig":
        qs["sig"] = ["0" * 64]
        new_query = urlencode({k: v[0] for k, v in qs.items()})
    elif mode == "expired":
        qs["exp"] = ["1"]
        new_query = urlencode({k: v[0] for k, v in qs.items()})
    else:
        raise ValueError(mode)
    return urlunparse(parsed._replace(query=new_query))


async def _run_all() -> None:
    modal_key, modal_secret, secret_substrings = _get_credentials()
    key_headers = {"Modal-Key": modal_key, "Modal-Secret": modal_secret}
    bearer_headers = {"Authorization": f"Bearer {modal_key}.{modal_secret}"}

    sync_fn = modal.Function.from_name(APP_NAME, "sync_weights", environment_name=MODAL_ENV)
    cleanup_fn = modal.Function.from_name(APP_NAME, "cleanup_outputs", environment_name=MODAL_ENV)
    mcp_fn = modal.Function.from_name(APP_NAME, "mcp_endpoint", environment_name=MODAL_ENV)
    files_fn = modal.Function.from_name(APP_NAME, "files_endpoint", environment_name=MODAL_ENV)
    dust_cls = modal.Cls.from_name(APP_NAME, "DustModel", environment_name=MODAL_ENV)

    mcp_base = (await mcp_fn.get_web_url.aio()).rstrip("/")
    files_base = (await files_fn.get_web_url.aio()).rstrip("/")
    mcp_url = f"{mcp_base}/mcp"
    print(f"MCP URL:   {mcp_url}")
    print(f"Files URL: {files_base}")

    # 1. Weight sync twice (download/verify then cache hit).
    print("\n[1/6] Testing sync_weights caching...")
    t0 = time.monotonic()
    sync_1 = await sync_fn.remote.aio()
    t1 = round(time.monotonic() - t0, 2)
    print(f"  run 1 ({t1}s): status={sync_1['status']} downloaded={sync_1['downloaded']} bytes={sync_1.get('bytes')}")
    t0 = time.monotonic()
    sync_2 = await sync_fn.remote.aio()
    t2 = round(time.monotonic() - t0, 2)
    print(f"  run 2 ({t2}s): status={sync_2['status']} downloaded={sync_2['downloaded']} bytes={sync_2.get('bytes')}")
    assert sync_2["status"] == "cached" and sync_2["downloaded"] is False, f"Expected cache hit, got {sync_2}"
    print("  PASS")

    async with httpx.AsyncClient(timeout=600.0) as client:
        # 2. Auth checks & MCP initialize / tools/list.
        print("\n[2/6] Testing Proxy Auth (401 unauth, Modal-Key/Secret, Bearer <wk>.<ws>)...")
        unauth = await client.post(
            mcp_url,
            headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        assert unauth.status_code == 401, f"Expected 401 unauth, got {unauth.status_code}: {unauth.text}"
        print(f"  unauth -> HTTP {unauth.status_code}")

        init_params = {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "dust-3d-e2e", "version": "1.0.0"},
        }
        for label, hdrs in (("Modal-Key/Modal-Secret", key_headers), ("Authorization: Bearer", bearer_headers)):
            init_res = await _mcp_rpc(client, mcp_url, hdrs, "initialize", init_params, req_id=1)
            assert "result" in init_res, f"{label} initialize failed: {init_res}"
            tools_res = await _mcp_rpc(client, mcp_url, hdrs, "tools/list", {}, req_id=2)
            tool_names = sorted(t["name"] for t in tools_res.get("result", {}).get("tools", []))
            assert tool_names == ["generate_3d", "run_sand3d"], f"{label} unexpected tools: {tool_names}"
            print(f"  {label} -> initialize OK, tools={tool_names}")
        print("  PASS")

        # 3. run_sand3d valid bracket + HMAC download verification (GPU must stay at 0).
        print("\n[3/6] Testing run_sand3d valid L-bracket + signed/unsigned URL checks...")
        t0 = time.monotonic()
        bracket = await _call_tool(
            client,
            mcp_url,
            key_headers,
            "run_sand3d",
            {"program": VALID_BRACKET_PROGRAM, "form": "parts", "export_format": "glb"},
        )
        bracket_s = round(time.monotonic() - t0, 2)
        assert bracket["status"] == "ok", f"run_sand3d failed: {bracket}"
        assert bracket["bytes"] > 0 and bracket["glb_url"], f"Missing GLB output: {bracket}"
        glb_resp = await client.get(bracket["glb_url"])
        assert glb_resp.status_code == 200, f"GLB download failed: {glb_resp.status_code} {glb_resp.text}"
        assert glb_resp.content[:4] == b"glTF", f"GLB magic mismatch: {glb_resp.content[:8]!r}"
        for mode in ("unsigned", "bad_sig", "expired"):
            bad = await client.get(_tamper_url(bracket["glb_url"], mode=mode))
            assert bad.status_code == 403, f"Expected 403 for {mode}, got {bad.status_code}"
        gpu_stats = await asyncio.to_thread(dust_cls().generate.get_current_stats)
        assert gpu_stats.num_total_runners == 0, f"run_sand3d woke GPU! stats={gpu_stats}"
        print(
            f"  bracket OK ({bracket_s}s): {bracket['bytes']} bytes, magic=glTF, "
            f"unsigned/bad_sig/expired -> 403, GPU runners={gpu_stats.num_total_runners}"
        )
        print("  PASS")

        # 4. Sandbox enforcement checks.
        print("\n[4/6] Testing sandbox enforcement via run_sand3d...")
        bad_programs = [
            ("import_os", "import os\nos.system('id')\n", 30),
            (
                "network_socket",
                "import socket\nsocket.create_connection(('1.1.1.1', 80), timeout=2)\n",
                30,
            ),
            (
                "env_read",
                "import os\nprint(dict(os.environ))\n",
                30,
            ),
            (
                "proc_environ",
                "print(open('/proc/self/environ').read())\n",
                30,
            ),
            (
                "infinite_loop",
                "import sand3d\ndef hang():\n    while True:\n        pass\n",
                10,
            ),
        ]
        for label, code, tout in bad_programs:
            t0 = time.monotonic()
            res = await _call_tool(
                client,
                mcp_url,
                key_headers,
                "run_sand3d",
                {"program": code, "form": "auto", "timeout_s": tout},
            )
            dt = round(time.monotonic() - t0, 2)
            _assert_no_secrets(label, json.dumps(res), secret_substrings)
            assert res["status"] == "error", f"Malicious program {label} unexpectedly succeeded: {res}"
            print(f"  {label} -> blocked ({dt}s): {str(res.get('error'))[:100]}")
        print("  PASS")

        # 5. generate_3d end-to-end: (a) text prompt (cold start) + (b) real image (warm).
        print("\n[5/6] Testing generate_3d (text cold start + real image warm)...")
        t0 = time.monotonic()
        gen_text = await _call_tool(
            client,
            mcp_url,
            key_headers,
            "generate_3d",
            {"text": "A coffee mug with a curved handle", "form": "parts", "export_format": "glb"},
        )
        gen_text_s = round(time.monotonic() - t0, 2)
        assert gen_text["status"] == "ok", f"generate_3d(text) failed: {gen_text}"
        assert gen_text["program"].strip(), "generate_3d(text) returned empty program"
        mug_glb = await client.get(gen_text["glb_url"])
        assert mug_glb.status_code == 200 and mug_glb.content[:4] == b"glTF"
        print(
            f"  text OK (cold total={gen_text_s}s, model_load={gen_text['details'].get('model_load_s')}s, "
            f"gen={gen_text['details'].get('gen_latency_s')}s, temp={gen_text['temperature_used']}, "
            f"attempts={len(gen_text['attempts'])}, bytes={gen_text['bytes']})"
        )

        t0 = time.monotonic()
        gen_img = await _call_tool(
            client,
            mcp_url,
            key_headers,
            "generate_3d",
            {"images": [TEST_IMAGE_URL], "form": "parts", "export_format": "glb"},
        )
        gen_img_s = round(time.monotonic() - t0, 2)
        assert gen_img["status"] == "ok", f"generate_3d(image) failed: {gen_img}"
        assert gen_img["program"].strip(), "generate_3d(image) returned empty program"
        img_glb = await client.get(gen_img["glb_url"])
        assert img_glb.status_code == 200 and img_glb.content[:4] == b"glTF"
        print(
            f"  image OK (warm total={gen_img_s}s, model_load={gen_img['details'].get('model_load_s')}s, "
            f"gen={gen_img['details'].get('gen_latency_s')}s, temp={gen_img['temperature_used']}, "
            f"attempts={len(gen_img['attempts'])}, bytes={gen_img['bytes']})"
        )
        print("  PASS")

    # 6. Cleanup job deletes expired synthetic file (>3 days old) and keeps fresh file.
    print("\n[6/6] Testing cleanup_outputs retention logic...")
    outputs_vol = modal.Volume.from_name("dust-3d-outputs", environment_name=MODAL_ENV)
    sb_app = await modal.App.lookup.aio(APP_NAME, environment_name=MODAL_ENV)
    expired_name = "e2e_expired_test.glb"
    fresh_name = "e2e_fresh_test.glb"
    seed_code = (
        "import os, time\n"
        f"p_old = '/outputs/{expired_name}'\n"
        f"p_new = '/outputs/{fresh_name}'\n"
        "open(p_old, 'wb').write(b'glTF-old')\n"
        "open(p_new, 'wb').write(b'glTF-new')\n"
        "old_t = time.time() - 5 * 86400\n"
        "os.utime(p_old, (old_t, old_t))\n"
        "print('seeded')\n"
    )
    sb = await modal.Sandbox.create.aio(
        "python3",
        "-c",
        seed_code,
        app=sb_app,
        volumes={"/outputs": outputs_vol},
        timeout=60,
    )
    await sb.wait.aio()
    assert sb.returncode == 0, f"Seed failed (rc={sb.returncode}): {await sb.stderr.read.aio()}"

    cleanup_res = await cleanup_fn.remote.aio()
    print(f"  cleanup_res: deleted_count={len(cleanup_res['deleted'])}, kept_count={len(cleanup_res['kept'])}")
    assert expired_name in cleanup_res["deleted"], f"Expired file not deleted: {cleanup_res}"
    assert fresh_name in cleanup_res["kept"], f"Fresh file not kept: {cleanup_res}"

    # Remove the synthetic fresh file so the volume stays clean.
    sb_clean = await modal.Sandbox.create.aio(
        "python3",
        "-c",
        f"import os; os.path.exists('/outputs/{fresh_name}') and os.remove('/outputs/{fresh_name}')",
        app=sb_app,
        volumes={"/outputs": outputs_vol},
        timeout=60,
    )
    await sb_clean.wait.aio()
    print("  PASS")
    print("\nALL 6 LIVE E2E CHECKS PASSED.")


if __name__ == "__main__":
    asyncio.run(_run_all())
