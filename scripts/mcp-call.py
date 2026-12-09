#!/usr/bin/env python3
"""Generic stdlib-only Streamable HTTP CLI caller for debugging MCPX tools.

Fits into MCPX alongside `scripts/inspect.sh` and `scripts/e2e-test.py` so agents
and operators can invoke any tool on `/mcp`, `/<server>/mcp`, or `/groups/<group>/mcp`
(with `--stdin` support so OTPs and secrets never appear in shell history or `argv`).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.request
from typing import Any


def _load_env_file(path_str: str) -> dict[str, str]:
    path = Path(path_str)
    if not path.is_file():
        raise FileNotFoundError(f"Env file not found: {path}")

    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.rstrip("\r").strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def _resolve_endpoint(base_url: str, target: str) -> str:
    cleaned = target.strip()
    if cleaned in ("unified", "/mcp", "mcp"):
        return f"{base_url}/mcp"
    if cleaned.startswith("group-"):
        grp = cleaned[len("group-") :]
        return f"{base_url}/groups/{grp}/mcp"
    if cleaned.startswith(("/groups/", "groups/")):
        grp = cleaned.lstrip("/")[len("groups/") :]
        if grp.endswith("/mcp"):
            grp = grp[: -len("/mcp")]
        return f"{base_url}/groups/{grp}/mcp"
    trimmed = cleaned.strip("/")
    if trimmed.endswith("/mcp"):
        trimmed = trimmed[: -len("/mcp")]
    return f"{base_url}/{trimmed}/mcp"


def _parse_mcp_body(raw: str) -> dict[str, Any]:
    text = raw.strip()
    if not text:
        return {}
    if text.startswith("{"):
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed

    last: dict[str, Any] = {}
    for line in text.splitlines():
        if line.startswith("data:"):
            chunk = line[len("data:") :].strip()
            if chunk and chunk != "[DONE]":
                try:
                    parsed = json.loads(chunk)
                    if isinstance(parsed, dict):
                        last = parsed
                except json.JSONDecodeError:
                    continue
    return last


def _post_rpc(
    url: str,
    token: str,
    payload: dict[str, Any],
    session_id: str | None,
    timeout: float,
) -> tuple[dict[str, Any], str | None]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            new_session = resp.headers.get("Mcp-Session-Id") or session_id
            body = resp.read().decode("utf-8", errors="replace")
            return _parse_mcp_body(body), new_session
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"HTTP {exc.code} calling {url}: {err_body}") from exc


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Call an MCPX tool over Streamable HTTP (for debugging & ops).",
    )
    parser.add_argument(
        "target",
        help="Server name (e.g. huji-slurm, mcpx-logs), 'unified', or 'group-<name>'",
    )
    parser.add_argument("tool", help="MCP tool name to call")
    parser.add_argument(
        "args_json",
        nargs="?",
        default="{}",
        help="JSON object of tool arguments (default: '{}')",
    )
    parser.add_argument(
        "--stdin",
        action="store_true",
        help="Read JSON arguments object from stdin (keeps OTPs/secrets out of argv)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=180.0,
        help="HTTP timeout in seconds (default: 180)",
    )
    parser.add_argument(
        "--agent-env",
        default=os.environ.get("AGENT_ENV_FILE", ""),
        help="Optional path to mcpx.agent.env (default: $AGENT_ENV_FILE)",
    )
    parser.add_argument(
        "--mcps-env",
        default=os.environ.get("MCPS_ENV_FILE", ""),
        help="Optional path to mcpx.mcps.env (default: $MCPS_ENV_FILE)",
    )
    parser.add_argument(
        "--raw",
        action="store_true",
        help="Print raw JSON-RPC result object instead of extracted content",
    )
    args = parser.parse_args()

    env_vals = dict(os.environ)
    if args.agent_env:
        env_vals.update(_load_env_file(args.agent_env))
    if args.mcps_env:
        env_vals.update(_load_env_file(args.mcps_env))

    host = (env_vals.get("MCP_SUBDOMAIN") or "").strip() or (env_vals.get("DOMAIN") or "").strip()
    token = (env_vals.get("MCP_BEARER_TOKEN") or "").strip()
    if not host or not token:
        print(
            "ERROR: Set MCP_SUBDOMAIN/DOMAIN and MCP_BEARER_TOKEN (or pass --agent-env and --mcps-env).",
            file=sys.stderr,
        )
        return 2

    base_url = host.rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        base_url = f"https://{base_url}"
    url = _resolve_endpoint(base_url, args.target)

    raw_args = sys.stdin.read() if args.stdin else args.args_json
    try:
        tool_args = json.loads(raw_args.strip() or "{}")
    except json.JSONDecodeError as exc:
        print(f"ERROR: Invalid JSON arguments: {exc}", file=sys.stderr)
        return 2
    if not isinstance(tool_args, dict):
        print("ERROR: Tool arguments must be a JSON object.", file=sys.stderr)
        return 2

    _, sid = _post_rpc(
        url,
        token,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "mcpx-mcp-call", "version": "1.0.0"},
            },
        },
        None,
        args.timeout,
    )
    try:
        _post_rpc(url, token, {"jsonrpc": "2.0", "method": "notifications/initialized"}, sid, args.timeout)
    except RuntimeError:
        pass

    resp, _ = _post_rpc(
        url,
        token,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": args.tool, "arguments": tool_args},
        },
        sid,
        args.timeout,
    )

    if "error" in resp:
        print(json.dumps(resp["error"], indent=2), file=sys.stderr)
        return 1

    result = resp.get("result") or {}
    if args.raw:
        print(json.dumps(result, indent=2))
        return 1 if result.get("isError") else 0

    is_error = bool(result.get("isError"))
    out_stream = sys.stderr if is_error else sys.stdout
    for item in result.get("content") or []:
        if not isinstance(item, dict):
            print(item, file=out_stream)
            continue
        if item.get("type") == "text":
            text = str(item.get("text", ""))
            try:
                parsed = json.loads(text)
                print(json.dumps(parsed, indent=2), file=out_stream)
            except json.JSONDecodeError:
                print(text, file=out_stream)
        else:
            print(json.dumps({k: v for k, v in item.items() if k != "data"}, indent=2), file=out_stream)

    return 1 if is_error else 0


if __name__ == "__main__":
    sys.exit(main())
