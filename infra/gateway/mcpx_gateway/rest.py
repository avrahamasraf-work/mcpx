"""Direct REST HTTP endpoints for mcpx-gateway tools and skills.

Fits into MCPX as the non-MCP HTTP dispatch layer inside `app.py`, handling
`GET /<server>`, `POST /<server>/<tool>`, `GET /skills`, and `POST /skills/<tool>`
against `UpstreamRegistry` and `SkillRegistry` without logging sensitive payloads.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from mcp import types
from mcp.shared.exceptions import McpError
from starlette.requests import Request
from starlette.responses import JSONResponse

from mcpx_gateway.config import GatewayConfig
from mcpx_gateway.skills import SkillRegistry
from mcpx_gateway.upstream import UpstreamRegistry

logger = logging.getLogger("mcpx-gateway.rest")

MAX_REST_BODY_BYTES = 1024 * 1024


def format_tool_result(
    server_name: str,
    tool_name: str,
    result: types.CallToolResult,
) -> tuple[int, dict[str, Any]]:
    """Convert an MCP CallToolResult into an HTTP status code and ergonomic JSON body."""
    raw_content = [
        item.model_dump(mode="json", by_alias=True, exclude_none=True)
        for item in result.content
    ]

    if result.isError:
        err_texts = [
            str(item.get("text", "")).strip()
            for item in raw_content
            if item.get("type") == "text" and str(item.get("text", "")).strip()
        ]
        err_msg = "\n".join(err_texts) if err_texts else "Tool execution failed"
        return 400, {
            "ok": False,
            "server": server_name,
            "tool": tool_name,
            "isError": True,
            "error": err_msg,
            "content": raw_content,
        }

    data: Any
    if result.structuredContent is not None:
        if set(result.structuredContent.keys()) == {"result"}:
            data = result.structuredContent["result"]
        else:
            data = result.structuredContent
    elif len(raw_content) == 1 and raw_content[0].get("type") == "text":
        text = str(raw_content[0].get("text", ""))
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            data = text
    elif raw_content and all(item.get("type") == "text" for item in raw_content):
        data = [item.get("text", "") for item in raw_content]
    else:
        data = raw_content

    return 200, {
        "ok": True,
        "server": server_name,
        "tool": tool_name,
        "result": data,
        "content": raw_content,
    }


async def _read_json_object_body(
    request: Request,
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > MAX_REST_BODY_BYTES:
            return None, JSONResponse(
                {
                    "ok": False,
                    "error": "payload_too_large",
                    "message": f"Request body exceeds {MAX_REST_BODY_BYTES} bytes",
                },
                status_code=413,
            )
        chunks.append(chunk)

    raw_bytes = b"".join(chunks)
    if not raw_bytes.strip():
        return {}, None

    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None, JSONResponse(
            {
                "ok": False,
                "error": "invalid_json",
                "message": "Request body must be valid UTF-8 JSON",
            },
            status_code=400,
        )

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return None, JSONResponse(
            {
                "ok": False,
                "error": "invalid_json",
                "message": f"Invalid JSON body: {exc.msg}",
            },
            status_code=400,
        )

    if not isinstance(parsed, dict):
        return None, JSONResponse(
            {
                "ok": False,
                "error": "invalid_arguments",
                "message": "Request body must be a JSON object",
            },
            status_code=400,
        )

    return parsed, None


def _mcp_error_response(exc: McpError, server_name: str, tool_name: str) -> JSONResponse:
    code = exc.error.code
    msg = exc.error.message
    lower_msg = msg.lower()
    if code == types.INVALID_PARAMS:
        status_code, err_code = 400, "invalid_params"
    elif "timed out" in lower_msg:
        status_code, err_code = 504, "upstream_timeout"
    elif "unavailable" in lower_msg:
        status_code, err_code = 503, "server_unavailable"
    else:
        status_code, err_code = 502, "upstream_error"
    return JSONResponse(
        {
            "ok": False,
            "server": server_name,
            "tool": tool_name,
            "error": err_code,
            "message": msg,
        },
        status_code=status_code,
    )


def _method_not_allowed(allowed: str, message: str) -> JSONResponse:
    return JSONResponse(
        {
            "ok": False,
            "error": "method_not_allowed",
            "message": message,
        },
        status_code=405,
        headers={"Allow": allowed},
    )


def is_rest_path(path: str, config: GatewayConfig) -> bool:
    """Return True if path targets `/skills`, `/<server>`, `/skills/<tool>`, or `/<server>/<tool>`."""
    if "//" in path:
        return False
    segments = [s for s in path.strip("/").split("/") if s]
    if not segments or len(segments) > 2 or ".." in segments:
        return False
    target = segments[0]
    return target == "skills" or target in config.servers


async def handle_rest_request(
    request: Request,
    config: GatewayConfig,
    registry: UpstreamRegistry,
    skills: SkillRegistry,
) -> JSONResponse | None:
    """Dispatch REST discovery (`GET /<server>`) and tool calls (`POST /<server>/<tool>`)."""
    raw_path = request.url.path
    if "//" in raw_path:
        return None
    segments = [s for s in raw_path.strip("/").split("/") if s]
    if not segments or len(segments) > 2 or ".." in segments:
        return None

    target = segments[0]

    if len(segments) == 1:
        if target == "skills":
            if request.method != "GET":
                return _method_not_allowed("GET", "Use GET /skills to list available skills")
            all_skills = skills.all_skills()
            tools = [
                skills.build_list_skills_tool("list_skills", all_skills),
                skills.build_get_skill_tool("get_skill", all_skills),
            ]
            return JSONResponse(
                {
                    "server": "skills",
                    "skills": [
                        {
                            "name": s.name,
                            "description": s.description,
                            "server": s.server,
                            "files": list(s.files),
                            "uri": f"skill://{s.name}/SKILL.md",
                        }
                        for s in all_skills
                    ],
                    "tools": [
                        {
                            "name": t.name,
                            "description": t.description,
                            "inputSchema": t.inputSchema,
                            "endpoint": f"/skills/{t.name}",
                        }
                        for t in tools
                    ],
                },
                status_code=200,
            )

        if target in config.servers:
            if request.method != "GET":
                return _method_not_allowed("GET", f"Use GET /{target} to list server tools")
            client = registry.get(target)
            healthy = bool(client and client.healthy)
            raw_tools = list(client.tools) if healthy and client else []
            server_skills = skills.skills_for_server(target)
            if server_skills and not any(t.name == "get_skill" for t in raw_tools):
                primary = next((s for s in server_skills if s.name == target), server_skills[0])
                raw_tools.append(skills.build_get_skill_tool("get_skill", server_skills, default_skill=primary))
            return JSONResponse(
                {
                    "server": target,
                    "healthy": healthy,
                    "tools": [
                        {
                            "name": t.name,
                            "description": t.description,
                            "inputSchema": t.inputSchema,
                            "endpoint": f"/{target}/{t.name}",
                        }
                        for t in raw_tools
                    ],
                },
                status_code=200,
            )

        return None

    tool_name = segments[1]

    if target == "skills":
        if request.method != "POST":
            return _method_not_allowed("POST", f"Use POST /skills/{tool_name} to invoke skill tool")
        all_skills = skills.all_skills()
        if tool_name not in ("list_skills", "get_skill"):
            return JSONResponse(
                {
                    "ok": False,
                    "server": "skills",
                    "tool": tool_name,
                    "error": "tool_not_found",
                    "message": f"Unknown tool '{tool_name}' on 'skills'",
                    "available_tools": ["list_skills", "get_skill"],
                },
                status_code=404,
            )
        args, err_resp = await _read_json_object_body(request)
        if err_resp is not None or args is None:
            return err_resp
        started = time.perf_counter()
        try:
            res = (
                skills.call_list_skills(all_skills)
                if tool_name == "list_skills"
                else skills.call_get_skill(args, all_skills)
            )
        except McpError as exc:
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            resp = _mcp_error_response(exc, "skills", tool_name)
            logger.info("REST POST /skills/%s -> HTTP %d (%.1fms)", tool_name, resp.status_code, elapsed_ms)
            return resp
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        status_code, payload = format_tool_result("skills", tool_name, res)
        logger.info("REST POST /skills/%s -> HTTP %d (%.1fms)", tool_name, status_code, elapsed_ms)
        return JSONResponse(payload, status_code=status_code)

    if target in config.servers:
        if request.method != "POST":
            return _method_not_allowed("POST", f"Use POST /{target}/{tool_name} to invoke tool")

        client = registry.get(target)
        server_skills = skills.skills_for_server(target)
        upstream_owns_get_skill = bool(
            client and client.healthy and any(t.name == "get_skill" for t in client.tools)
        )

        if tool_name == "get_skill" and server_skills and not upstream_owns_get_skill:
            primary = next((s for s in server_skills if s.name == target), server_skills[0])
            args, err_resp = await _read_json_object_body(request)
            if err_resp is not None or args is None:
                return err_resp
            started = time.perf_counter()
            try:
                res = skills.call_get_skill(args, server_skills, default_skill=primary)
            except McpError as exc:
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                resp = _mcp_error_response(exc, target, tool_name)
                logger.info("REST POST /%s/%s -> HTTP %d (%.1fms)", target, tool_name, resp.status_code, elapsed_ms)
                return resp
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            status_code, payload = format_tool_result(target, tool_name, res)
            logger.info("REST POST /%s/%s -> HTTP %d (%.1fms)", target, tool_name, status_code, elapsed_ms)
            return JSONResponse(payload, status_code=status_code)

        if client is None or not client.healthy:
            return JSONResponse(
                {
                    "ok": False,
                    "server": target,
                    "tool": tool_name,
                    "error": "server_unavailable",
                    "message": f"Upstream server '{target}' is unavailable",
                },
                status_code=503,
            )

        available_tools = [t.name for t in client.tools]
        if server_skills and "get_skill" not in available_tools:
            available_tools.append("get_skill")

        if tool_name not in {t.name for t in client.tools}:
            return JSONResponse(
                {
                    "ok": False,
                    "server": target,
                    "tool": tool_name,
                    "error": "tool_not_found",
                    "message": f"Unknown tool '{tool_name}' on server '{target}'",
                    "available_tools": available_tools,
                },
                status_code=404,
            )

        args, err_resp = await _read_json_object_body(request)
        if err_resp is not None or args is None:
            return err_resp

        started = time.perf_counter()
        try:
            res = await client.call_tool(tool_name, args)
        except McpError as exc:
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            resp = _mcp_error_response(exc, target, tool_name)
            logger.info("REST POST /%s/%s -> HTTP %d (%.1fms)", target, tool_name, resp.status_code, elapsed_ms)
            return resp
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        status_code, payload = format_tool_result(target, tool_name, res)
        logger.info("REST POST /%s/%s -> HTTP %d (%.1fms)", target, tool_name, status_code, elapsed_ms)
        return JSONResponse(payload, status_code=status_code)

    return None
