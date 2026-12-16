#!/usr/bin/env python3
"""Live end-to-end integration tests and latency profiler for mcpx-gateway.

Fits into MCPX as the automated verification step run after `scripts/deploy-vm.sh` or
`scripts/mcp-servers.sh deploy`, and standalone against HTTPS or local `:9000`.
Exercises auth, OAuth 2.1, `/_healthz` & `/_readyz`, `/mcp` (unified), `/<server>/mcp`,
`/groups/<group>/mcp`, and multi-iteration p95 latency budgets.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import math
import os
import re
import secrets
import ssl
import statistics
import subprocess
import sys
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional


@dataclass
class HttpResult:
    status: int
    headers: dict[str, str]
    body: str
    elapsed_ms: float


@dataclass
class ProfileSummary:
    name: str
    samples_ms: list[float] = field(default_factory=list)

    @property
    def min_ms(self) -> float:
        return min(self.samples_ms)

    @property
    def avg_ms(self) -> float:
        return statistics.fmean(self.samples_ms)

    @property
    def p50_ms(self) -> float:
        return percentile(self.samples_ms, 50)

    @property
    def p95_ms(self) -> float:
        return percentile(self.samples_ms, 95)

    @property
    def max_ms(self) -> float:
        return max(self.samples_ms)


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return ordered[int(k)]
    return ordered[f] * (c - k) + ordered[c] * (k - f)


_CONN_POOL: dict[tuple[str, str, int], http.client.HTTPConnection] = {}


def _get_connection(scheme: str, host: str, port: int, timeout: float) -> http.client.HTTPConnection:
    key = (scheme, host, port)
    conn = _CONN_POOL.get(key)
    if conn is not None:
        conn.timeout = timeout
        if conn.sock is not None:
            conn.sock.settimeout(timeout)
        return conn
    if scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=timeout)
    elif scheme == "http":
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    else:
        raise ValueError(f"Unsupported URL scheme: {scheme}")
    _CONN_POOL[key] = conn
    return conn


def _drop_connection(scheme: str, host: str, port: int) -> None:
    conn = _CONN_POOL.pop((scheme, host, port), None)
    if conn is not None:
        try:
            conn.close()
        except OSError:
            pass


def http_request(
    url: str,
    method: str = "GET",
    headers: Optional[dict[str, str]] = None,
    payload: Optional[dict[str, Any]] = None,
    raw_body: Optional[bytes] = None,
    timeout: float = 30.0,
) -> HttpResult:
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    host = parsed.hostname or ""
    port = parsed.port or (443 if scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    req_headers = dict(headers or {})
    data: Optional[bytes] = raw_body
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req_headers.setdefault("Connection", "keep-alive")

    for attempt in range(2):
        conn = _get_connection(scheme, host, port, timeout)
        start = time.perf_counter()
        try:
            conn.request(method, path, body=data, headers=req_headers)
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", errors="replace")
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            if resp.will_close or "close" in resp_headers.get("connection", "").lower():
                _drop_connection(scheme, host, port)
            return HttpResult(resp.status, resp_headers, body, elapsed_ms)
        except (
            http.client.RemoteDisconnected,
            http.client.BadStatusLine,
            http.client.CannotSendRequest,
            http.client.ResponseNotReady,
            BrokenPipeError,
            ConnectionResetError,
            ssl.SSLEOFError,
        ):
            _drop_connection(scheme, host, port)
            if attempt == 1:
                raise
        except Exception:
            _drop_connection(scheme, host, port)
            raise
    raise RuntimeError("Unreachable")


def parse_mcp_response(res: HttpResult) -> dict[str, Any]:
    """Parse either direct JSON or SSE-framed `data: {...}` Streamable HTTP responses."""
    text = res.body.strip()
    if not text:
        return {}
    if text.startswith("{"):
        return json.loads(text)

    # Streamable HTTP may return text/event-stream with one or more `data:` lines.
    last_json: Optional[dict[str, Any]] = None
    for line in text.splitlines():
        if line.startswith("data:"):
            candidate = line[len("data:") :].strip()
            if not candidate or candidate == "[DONE]":
                continue
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    last_json = parsed
            except json.JSONDecodeError:
                continue
    if last_json is not None:
        return last_json
    raise AssertionError(f"Could not parse MCP response (HTTP {res.status}): {text[:400]}")


class McpStreamableClient:
    """Minimal Streamable HTTP MCP client for E2E protocol verification."""

    def __init__(self, endpoint_url: str, bearer_token: str, timeout: float = 30.0) -> None:
        self.endpoint_url = endpoint_url
        self.bearer_token = bearer_token
        self.timeout = timeout
        self.session_id: Optional[str] = None
        self.init_result: dict[str, Any] = {}
        self._req_id = 0

    def _headers(self) -> dict[str, str]:
        hdrs = {
            "Authorization": f"Bearer {self.bearer_token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.session_id:
            hdrs["Mcp-Session-Id"] = self.session_id
        return hdrs

    def rpc(
        self,
        method: str,
        params: Optional[dict[str, Any]] = None,
        allow_error: bool = False,
    ) -> tuple[dict[str, Any], float]:
        self._req_id += 1
        payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": self._req_id,
            "method": method,
        }
        if params is not None:
            payload["params"] = params

        res = http_request(
            self.endpoint_url,
            method="POST",
            headers=self._headers(),
            payload=payload,
            timeout=self.timeout,
        )
        if res.status != 200:
            raise AssertionError(
                f"MCP RPC {method} on {self.endpoint_url} failed with HTTP {res.status}: {res.body[:400]}"
            )
        if "mcp-session-id" in res.headers:
            self.session_id = res.headers["mcp-session-id"]

        parsed = parse_mcp_response(res)
        if "error" in parsed and not allow_error:
            raise AssertionError(f"MCP RPC {method} returned JSON-RPC error: {parsed['error']}")
        return parsed, res.elapsed_ms

    def notify(self, method: str, params: Optional[dict[str, Any]] = None) -> float:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        res = http_request(
            self.endpoint_url,
            method="POST",
            headers=self._headers(),
            payload=payload,
            timeout=self.timeout,
        )
        if res.status not in (200, 202, 204):
            raise AssertionError(
                f"MCP notification {method} failed with HTTP {res.status}: {res.body[:300]}"
            )
        return res.elapsed_ms

    def initialize(self) -> float:
        resp, ms = self.rpc(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "mcpx-e2e-test", "version": "1.0.0"},
            },
        )
        self.init_result = resp.get("result", {})
        self.notify("notifications/initialized")
        return ms

    def list_tools(self) -> tuple[list[dict[str, Any]], float]:
        resp, ms = self.rpc("tools/list", {})
        tools = resp.get("result", {}).get("tools", [])
        return tools, ms

    def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], float]:
        resp, ms = self.rpc("tools/call", {"name": name, "arguments": arguments})
        return resp.get("result", {}), ms

    def list_resources(self) -> tuple[list[dict[str, Any]], float]:
        resp, ms = self.rpc("resources/list", {})
        resources = resp.get("result", {}).get("resources", [])
        return resources, ms

    def read_resource(self, uri: str) -> tuple[dict[str, Any], float]:
        resp, ms = self.rpc("resources/read", {"uri": uri})
        return resp.get("result", {}), ms


DEFAULT_SERVERS = ["context7", "uv-time", "gemini-sound", "mcpx-logs", "twitterapi", "huji-slurm"]
DEFAULT_GROUPS = ["ops"]


def discover_enabled_servers() -> list[str]:
    """Query `scripts/mcp-servers.sh list` for enabled servers, falling back to defaults."""
    helper = Path(__file__).resolve().parent / "mcp-servers.sh"
    if helper.is_file():
        try:
            out = subprocess.check_output(
                ["bash", str(helper), "list"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
            servers = [line.strip() for line in out.splitlines() if line.strip()]
            if servers:
                return servers
        except (OSError, subprocess.SubprocessError):
            pass
    return list(DEFAULT_SERVERS)


def discover_enabled_groups() -> list[str]:
    """Query `scripts/mcp-servers.sh list-groups` for enabled groups, falling back to defaults."""
    helper = Path(__file__).resolve().parent / "mcp-servers.sh"
    if helper.is_file():
        try:
            out = subprocess.check_output(
                ["bash", str(helper), "list-groups"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
            return [line.strip() for line in out.splitlines() if line.strip()]
        except (OSError, subprocess.SubprocessError):
            pass
    return list(DEFAULT_GROUPS)


def _assert_rfc9728_challenge(res: HttpResult, label: str) -> str:
    www_auth = res.headers.get("www-authenticate", "")
    match = re.search(r'resource_metadata="([^"]+)"', www_auth)
    assert match, f"Missing RFC 9728 resource_metadata in WWW-Authenticate for {label}: {www_auth!r}"
    return match.group(1)


def run_security_and_health_checks(
    base_url: str,
    token: str,
    oauth_password: str,
    probe_server: str,
    probe_group: Optional[str],
    probe_rest_path: str,
    skip_oauth: bool,
) -> None:
    print("==> Security & Auth integration tests")
    rpc_probe = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}

    if not skip_oauth:
        r_no_auth = http_request(f"{base_url}/_healthz")
        assert r_no_auth.status == 401, f"Expected 401 for unauthenticated /_healthz, got {r_no_auth.status}"
        _assert_rfc9728_challenge(r_no_auth, "GET /_healthz")
        print(f"    PASS  GET /_healthz (no token)              -> HTTP 401 + RFC 9728 ({r_no_auth.elapsed_ms:.1f} ms)")

        r_bad_auth = http_request(f"{base_url}/_healthz", headers={"Authorization": "Bearer invalid-token"})
        assert r_bad_auth.status == 401, f"Expected 401 for bad token on /_healthz, got {r_bad_auth.status}"
        _assert_rfc9728_challenge(r_bad_auth, "GET /_healthz (bad token)")
        print(f"    PASS  GET /_healthz (wrong token)           -> HTTP 401 + RFC 9728 ({r_bad_auth.elapsed_ms:.1f} ms)")

        if oauth_password:
            oauth_as_bearer = {"Authorization": f"Bearer {oauth_password}"}
            for label, method, path, body in (
                ("GET /_healthz", "GET", "/_healthz", None),
                ("POST /mcp", "POST", "/mcp", rpc_probe),
                (f"POST {probe_rest_path}", "POST", probe_rest_path, {}),
            ):
                r_sep = http_request(f"{base_url}{path}", method=method, headers=oauth_as_bearer, payload=body)
                assert r_sep.status == 401, (
                    f"Expected 401 when using MCP_OAUTH_PASSWORD as Bearer on {label}, got {r_sep.status}"
                )
            print("    PASS  Token separation (OAuth password rejected as Bearer on health/MCP/REST) -> HTTP 401")

    r_unified_no_auth = http_request(f"{base_url}/mcp", method="POST", payload=rpc_probe)
    assert r_unified_no_auth.status == 401, (
        f"Expected 401 for unauthenticated /mcp, got {r_unified_no_auth.status}"
    )
    if not skip_oauth:
        _assert_rfc9728_challenge(r_unified_no_auth, "POST /mcp")
    print(f"    PASS  POST /mcp (no token)                  -> HTTP 401 ({r_unified_no_auth.elapsed_ms:.1f} ms)")

    if skip_oauth:
        r_unified_bad_auth = http_request(
            f"{base_url}/mcp",
            method="POST",
            headers={"Authorization": "Bearer invalid-token"},
            payload=rpc_probe,
        )
        assert r_unified_bad_auth.status == 401, (
            f"Expected 401 for bad token on /mcp, got {r_unified_bad_auth.status}"
        )
        print(f"    PASS  POST /mcp (wrong token)               -> HTTP 401 ({r_unified_bad_auth.elapsed_ms:.1f} ms)")

    r_mcp_no_auth = http_request(f"{base_url}/{probe_server}/mcp", method="POST", payload=rpc_probe)
    assert r_mcp_no_auth.status == 401, (
        f"Expected 401 for unauthenticated /{probe_server}/mcp, got {r_mcp_no_auth.status}"
    )
    if not skip_oauth:
        _assert_rfc9728_challenge(r_mcp_no_auth, f"POST /{probe_server}/mcp")
    print(
        f"    PASS  POST /{probe_server}/mcp (no token)     -> HTTP 401 ({r_mcp_no_auth.elapsed_ms:.1f} ms)"
    )

    if probe_group:
        r_grp_no_auth = http_request(f"{base_url}/groups/{probe_group}/mcp", method="POST", payload=rpc_probe)
        assert r_grp_no_auth.status == 401, (
            f"Expected 401 for unauthenticated /groups/{probe_group}/mcp, got {r_grp_no_auth.status}"
        )
        if not skip_oauth:
            _assert_rfc9728_challenge(r_grp_no_auth, f"POST /groups/{probe_group}/mcp")
        print(
            f"    PASS  POST /groups/{probe_group}/mcp (no token) -> HTTP 401 ({r_grp_no_auth.elapsed_ms:.1f} ms)"
        )

    auth_headers = {"Authorization": f"Bearer {token}"}
    r_health = http_request(f"{base_url}/_healthz", headers=auth_headers)
    assert r_health.status == 200, f"Expected 200 for /_healthz with token, got {r_health.status}: {r_health.body}"
    health_json = json.loads(r_health.body)
    assert health_json.get("status") == "ok", f"Unexpected /_healthz payload: {health_json}"
    assert isinstance(health_json.get("serverCount"), int), f"Missing serverCount in /_healthz: {health_json}"
    assert isinstance(health_json.get("groupCount"), int), f"Missing groupCount in /_healthz: {health_json}"
    assert isinstance(health_json.get("skillCount"), int), f"Missing skillCount in /_healthz: {health_json}"
    print(
        f"    PASS  GET /_healthz (authorized)            -> HTTP 200 ({r_health.elapsed_ms:.1f} ms) "
        f"servers={health_json.get('serverCount')} groups={health_json.get('groupCount')} "
        f"skills={health_json.get('skillCount')}"
    )

    r_ready = http_request(f"{base_url}/_readyz", headers=auth_headers)
    assert r_ready.status == 200, f"Expected 200 for /_readyz with token, got {r_ready.status}: {r_ready.body}"
    ready_json = json.loads(r_ready.body)
    assert not ready_json.get("unhealthy"), f"Unhealthy servers reported: {ready_json}"
    print(
        f"    PASS  GET /_readyz (authorized)             -> HTTP 200 ({r_ready.elapsed_ms:.1f} ms) "
        f"status={ready_json.get('status')}"
    )


def run_oauth_e2e(
    base_url: str,
    bearer_token: str,
    consent_password: str,
    probe_server: str,
    probe_group: Optional[str],
    active_servers: list[str],
    oauth_client_id: str = "",
    oauth_client_secret: str = "",
) -> None:
    print("\n==> E2E test: MCP Authorization (OAuth 2.1 discovery, DCR, PKCE, JWT, refresh, revoke)")

    # 1. Internal forward_auth verifier must not be publicly reachable.
    r_verify = http_request(f"{base_url}/oauth/verify")
    assert r_verify.status == 404, f"Expected 404 for public /oauth/verify, got {r_verify.status}"
    print(f"    PASS  GET /oauth/verify (public blocked) -> HTTP 404 ({r_verify.elapsed_ms:.1f} ms)")

    # 2. Unauthenticated MCP call must advertise RFC 9728 resource_metadata.
    r_unauth = http_request(
        f"{base_url}/mcp",
        method="POST",
        payload={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert r_unauth.status == 401, f"Expected 401 for unauthenticated /mcp, got {r_unauth.status}"
    metadata_url = _assert_rfc9728_challenge(r_unauth, "POST /mcp")

    # 3. Protected Resource Metadata (RFC 9728) -> Authorization Server Metadata (RFC 8414).
    r_prm = http_request(metadata_url)
    assert r_prm.status == 200, f"Protected resource metadata failed: HTTP {r_prm.status} {r_prm.body}"
    prm = json.loads(r_prm.body)
    auth_servers = prm.get("authorization_servers") or []
    assert auth_servers, f"No authorization_servers in PRM: {prm}"
    issuer = auth_servers[0].rstrip("/")

    r_as = http_request(f"{issuer}/.well-known/oauth-authorization-server")
    assert r_as.status == 200, f"Authorization server metadata failed: HTTP {r_as.status} {r_as.body}"
    as_meta = json.loads(r_as.body)
    assert "S256" in (as_meta.get("code_challenge_methods_supported") or []), f"PKCE S256 missing: {as_meta}"
    reg_url = as_meta["registration_endpoint"]
    authz_url = as_meta["authorization_endpoint"]
    token_url = as_meta["token_endpoint"]
    revoke_url = as_meta["revocation_endpoint"]
    print(f"    PASS  Discovery (RFC 9728 + RFC 8414)    -> issuer={issuer}")

    # 4. Dynamic Client Registration (RFC 7591).
    redirect_uri = "http://127.0.0.1:43210/callback"
    r_reg = http_request(
        reg_url,
        method="POST",
        payload={
            "client_name": "mcpx-e2e-oauth-test",
            "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": "none",
        },
    )
    assert r_reg.status == 201, f"DCR failed: HTTP {r_reg.status} {r_reg.body}"
    client_id = json.loads(r_reg.body)["client_id"]
    print(f"    PASS  POST /oauth/register (DCR)         -> client_id={client_id}")

    # 5. Authorization Code + PKCE (S256) consent flow (gateway-scoped resource=issuer).
    code_verifier = secrets.token_urlsafe(48)
    code_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    state = secrets.token_hex(12)

    authz_query = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": "mcp:tools",
            "resource": issuer,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    )
    r_form = http_request(f"{authz_url}?{authz_query}")
    assert r_form.status == 200, f"GET /oauth/authorize failed: HTTP {r_form.status} {r_form.body[:300]}"
    csrf_match = re.search(r'name="csrf_token"\s+value="([^"]+)"', r_form.body)
    assert csrf_match, "Missing csrf_token in consent HTML"
    csrf_token = csrf_match.group(1)

    # Negative check: static MCP_BEARER_TOKEN must NEVER authorize the OAuth 2.1 consent screen.
    bad_pw_body = urllib.parse.urlencode(
        {
            "csrf_token": csrf_token,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": "mcp:tools",
            "resource": issuer,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "password": bearer_token,
            "action": "approve",
        }
    ).encode("utf-8")
    r_wrong_pw = http_request(
        authz_url,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        raw_body=bad_pw_body,
    )
    assert r_wrong_pw.status == 401, (
        f"Expected 401 when submitting static Bearer token to OAuth consent screen, got {r_wrong_pw.status}"
    )
    csrf_retry_match = re.search(r'name="csrf_token"\s+value="([^"]+)"', r_wrong_pw.body)
    assert csrf_retry_match, "Missing csrf_token in consent retry HTML"
    csrf_token = csrf_retry_match.group(1)
    print("    PASS  Consent separation (static Bearer token rejected on /oauth/authorize) -> HTTP 401")

    form_body = urllib.parse.urlencode(
        {
            "csrf_token": csrf_token,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": "mcp:tools",
            "resource": issuer,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "password": consent_password,
            "action": "approve",
        }
    ).encode("utf-8")
    r_approve = http_request(
        authz_url,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        raw_body=form_body,
    )
    assert r_approve.status == 302, f"Expected 302 from POST /oauth/authorize, got {r_approve.status}"
    loc = r_approve.headers.get("location", "")
    loc_qs = urllib.parse.parse_qs(urllib.parse.urlsplit(loc).query)
    assert loc_qs.get("state", [""])[0] == state, f"OAuth state mismatch: {loc}"
    auth_code = loc_qs.get("code", [""])[0]
    assert auth_code, f"Missing authorization code in redirect: {loc}"

    # 6. Token exchange with PKCE verifier.
    token_body = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": auth_code,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
            "resource": issuer,
        }
    ).encode("utf-8")
    r_tok = http_request(
        token_url,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        raw_body=token_body,
    )
    assert r_tok.status == 200, f"Token exchange failed: HTTP {r_tok.status} {r_tok.body}"
    tok_json = json.loads(r_tok.body)
    access_token = tok_json["access_token"]
    refresh_token = tok_json["refresh_token"]
    print(f"    PASS  OAuth 2.1 PKCE code -> JWT         -> token_type={tok_json.get('token_type')}")

    # 7. Real MCP initialize + tools/list + REST call authenticated ONLY by the OAuth 2.1 JWT.
    jwt_targets = [
        ("unified /mcp", f"{base_url}/mcp"),
        (f"/{probe_server}/mcp", f"{base_url}/{probe_server}/mcp"),
    ]
    if probe_group:
        jwt_targets.append((f"/groups/{probe_group}/mcp", f"{base_url}/groups/{probe_group}/mcp"))

    for label, target_url in jwt_targets:
        oauth_client = McpStreamableClient(target_url, access_token)
        init_ms = oauth_client.initialize()
        tools, list_ms = oauth_client.list_tools()
        assert tools, f"Expected non-empty tools list via OAuth JWT on {label}"
        print(
            f"    PASS  MCP via OAuth JWT ({label}) -> "
            f"init={init_ms:.1f}ms tools/list={list_ms:.1f}ms count={len(tools)}"
        )

    rest_jwt_path = "/uv-time/get_current_time" if "uv-time" in active_servers else "/skills/list_skills"
    rest_jwt_body = {"timezone": "UTC"} if "uv-time" in active_servers else {}
    r_rest_jwt = http_request(
        f"{base_url}{rest_jwt_path}",
        method="POST",
        headers={"Authorization": f"Bearer {access_token}"},
        payload=rest_jwt_body,
    )
    assert r_rest_jwt.status == 200, (
        f"REST call with OAuth JWT failed: HTTP {r_rest_jwt.status} {r_rest_jwt.body}"
    )
    rest_jwt_json = json.loads(r_rest_jwt.body)
    assert rest_jwt_json.get("ok") is True, f"Unexpected REST OAuth JWT response: {rest_jwt_json}"
    print(f"    PASS  REST via OAuth JWT ({rest_jwt_path}) -> HTTP 200 ({r_rest_jwt.elapsed_ms:.1f} ms)")

    # 8. Refresh token rotation & replay protection.
    refresh_body = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        }
    ).encode("utf-8")
    r_ref = http_request(
        token_url,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        raw_body=refresh_body,
    )
    assert r_ref.status == 200, f"Refresh token exchange failed: HTTP {r_ref.status} {r_ref.body}"
    new_refresh = json.loads(r_ref.body)["refresh_token"]
    assert new_refresh != refresh_token, "Refresh token was not rotated"

    r_replay = http_request(
        token_url,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        raw_body=refresh_body,
    )
    assert r_replay.status == 400, f"Expected 400 on replayed refresh token, got {r_replay.status}"

    # 9. Revocation (RFC 7009).
    r_rev = http_request(
        revoke_url,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        raw_body=urllib.parse.urlencode({"token": new_refresh}).encode("utf-8"),
    )
    assert r_rev.status == 200, f"Token revocation failed: HTTP {r_rev.status}"
    print("    PASS  Refresh rotation + replay block + RFC 7009 revoke")

    # 10. Optional pre-registered static OAuth client credentials check.
    if oauth_client_id and oauth_client_secret:
        static_redirect = "http://127.0.0.1:43211/callback"
        static_verifier = secrets.token_urlsafe(48)
        static_challenge = base64.urlsafe_b64encode(
            hashlib.sha256(static_verifier.encode("ascii")).digest()
        ).rstrip(b"=").decode("ascii")
        static_state = secrets.token_hex(12)

        static_query = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": oauth_client_id,
                "redirect_uri": static_redirect,
                "state": static_state,
                "scope": "mcp:tools",
                "resource": issuer,
                "code_challenge": static_challenge,
                "code_challenge_method": "S256",
            }
        )
        r_static_form = http_request(f"{authz_url}?{static_query}")
        assert r_static_form.status == 200, (
            f"Static client GET /oauth/authorize failed: HTTP {r_static_form.status} {r_static_form.body[:300]}"
        )
        static_csrf_match = re.search(r'name="csrf_token"\s+value="([^"]+)"', r_static_form.body)
        assert static_csrf_match, "Missing csrf_token in static client consent HTML"

        static_form_body = urllib.parse.urlencode(
            {
                "csrf_token": static_csrf_match.group(1),
                "client_id": oauth_client_id,
                "redirect_uri": static_redirect,
                "state": static_state,
                "scope": "mcp:tools",
                "resource": issuer,
                "code_challenge": static_challenge,
                "code_challenge_method": "S256",
                "password": consent_password,
                "action": "approve",
            }
        ).encode("utf-8")
        r_static_approve = http_request(
            authz_url,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            raw_body=static_form_body,
        )
        assert r_static_approve.status == 302, (
            f"Expected 302 for static client consent, got {r_static_approve.status}"
        )
        static_loc = r_static_approve.headers.get("location", "")
        static_code = urllib.parse.parse_qs(urllib.parse.urlsplit(static_loc).query).get("code", [""])[0]
        assert static_code, f"Missing code in static client redirect: {static_loc}"

        r_bad_secret = http_request(
            token_url,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            raw_body=urllib.parse.urlencode(
                {
                    "grant_type": "authorization_code",
                    "code": static_code,
                    "client_id": oauth_client_id,
                    "client_secret": "wrong-static-secret",
                    "redirect_uri": static_redirect,
                    "code_verifier": static_verifier,
                    "resource": issuer,
                }
            ).encode("utf-8"),
        )
        assert r_bad_secret.status == 401, (
            f"Expected 401 for wrong static client_secret, got {r_bad_secret.status}"
        )

        r_static_tok = http_request(
            token_url,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            raw_body=urllib.parse.urlencode(
                {
                    "grant_type": "authorization_code",
                    "code": static_code,
                    "client_id": oauth_client_id,
                    "client_secret": oauth_client_secret,
                    "redirect_uri": static_redirect,
                    "code_verifier": static_verifier,
                    "resource": issuer,
                }
            ).encode("utf-8"),
        )
        assert r_static_tok.status == 200, (
            f"Static client token exchange failed: HTTP {r_static_tok.status} {r_static_tok.body}"
        )
        static_tok_json = json.loads(r_static_tok.body)
        static_access = static_tok_json["access_token"]
        static_refresh = static_tok_json["refresh_token"]

        r_static_skills = http_request(
            f"{base_url}/skills",
            headers={"Authorization": f"Bearer {static_access}"},
        )
        assert r_static_skills.status == 200, (
            f"GET /skills with static OAuth client JWT failed: HTTP {r_static_skills.status}"
        )
        http_request(
            revoke_url,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            raw_body=urllib.parse.urlencode({"token": static_refresh}).encode("utf-8"),
        )
        print(f"    PASS  Static OAuth client ({oauth_client_id}) secret check + JWT + revoke")


def run_uv_time_e2e(base_url: str, token: str) -> McpStreamableClient:
    print("\n==> E2E test: uv-time (verifies uv/uvx stdio MCP end-to-end)")
    client = McpStreamableClient(f"{base_url}/uv-time/mcp", token)
    init_ms = client.initialize()
    tools, list_ms = client.list_tools()
    tool_names = [t.get("name") for t in tools]
    assert "get_current_time" in tool_names, f"Expected get_current_time in uv-time tools, got {tool_names}"

    result, call_ms = client.call_tool("get_current_time", {"timezone": "UTC"})
    assert not result.get("isError"), f"uv-time tool returned error: {result}"
    content = result.get("content", [])
    assert content and any("UTC" in str(c.get("text", "")) or "datetime" in str(c.get("text", "")) for c in content), (
        f"Unexpected uv-time response: {result}"
    )
    print(
        f"    PASS  uv-time initialize={init_ms:.1f}ms tools/list={list_ms:.1f}ms "
        f"get_current_time={call_ms:.1f}ms tools={tool_names}"
    )
    return client


def run_context7_e2e(base_url: str, token: str) -> McpStreamableClient:
    print("\n==> E2E test: context7 (remote Streamable HTTP MCP)")
    client = McpStreamableClient(f"{base_url}/context7/mcp", token)
    init_ms = client.initialize()
    tools, list_ms = client.list_tools()
    tool_names = [t.get("name") for t in tools]
    assert "resolve-library-id" in tool_names, f"Expected resolve-library-id in context7 tools, got {tool_names}"

    # Inspect schema to provide required params cleanly across Context7 versions.
    resolve_tool = next(t for t in tools if t.get("name") == "resolve-library-id")
    props = resolve_tool.get("inputSchema", {}).get("properties", {})
    args: dict[str, Any] = {"libraryName": "fastapi"}
    if "query" in props:
        args["query"] = "FastAPI routing and dependencies"

    result, call_ms = client.call_tool("resolve-library-id", args)
    assert not result.get("isError"), f"context7 resolve-library-id returned error: {result}"
    text_blob = " ".join(str(c.get("text", "")) for c in result.get("content", []))
    assert len(text_blob.strip()) > 20, f"Expected non-empty Context7 docs resolution, got: {result}"
    print(
        f"    PASS  context7 initialize={init_ms:.1f}ms tools/list={list_ms:.1f}ms "
        f"resolve-library-id={call_ms:.1f}ms tools={tool_names}"
    )
    return client


def run_mcpx_logs_e2e(base_url: str, token: str) -> McpStreamableClient:
    print("\n==> E2E test: mcpx-logs (gateway and server log inspection MCP)")
    client = McpStreamableClient(f"{base_url}/mcpx-logs/mcp", token)
    init_ms = client.initialize()
    tools, list_ms = client.list_tools()
    tool_names = [t.get("name") for t in tools]
    assert "list_log_sources" in tool_names, f"Expected list_log_sources in mcpx-logs tools, got {tool_names}"
    assert "get_logs" in tool_names, f"Expected get_logs in mcpx-logs tools, got {tool_names}"

    sources_res, sources_ms = client.call_tool("list_log_sources", {})
    assert not sources_res.get("isError"), f"mcpx-logs list_log_sources returned error: {sources_res}"
    sources_text = " ".join(str(c.get("text", "")) for c in sources_res.get("content", [])).strip()
    assert sources_text, f"Expected non-empty log sources output, got: {sources_res}"

    gw_res, gw_ms = client.call_tool("get_logs", {"source": "mcpx-gateway", "lines": 20})
    assert not gw_res.get("isError"), f"mcpx-logs get_logs(mcpx-gateway) returned error: {gw_res}"
    assert gw_res.get("content"), f"Expected content from get_logs(mcpx-gateway), got: {gw_res}"

    self_res, self_ms = client.call_tool("get_logs", {"source": "mcpx-logs", "lines": 20})
    assert not self_res.get("isError"), f"mcpx-logs get_logs(mcpx-logs) returned error: {self_res}"
    assert self_res.get("content"), f"Expected content from get_logs(mcpx-logs), got: {self_res}"

    print(
        f"    PASS  mcpx-logs initialize={init_ms:.1f}ms tools/list={list_ms:.1f}ms "
        f"list_log_sources={sources_ms:.1f}ms get_logs(mcpx-gateway)={gw_ms:.1f}ms "
        f"get_logs(mcpx-logs)={self_ms:.1f}ms tools={tool_names}"
    )
    return client


def run_gemini_sound_e2e(base_url: str, token: str, call_generate: bool) -> McpStreamableClient:
    print("\n==> E2E test: gemini-sound (local uv Gemini TTS/audio MCP)")
    client = McpStreamableClient(f"{base_url}/gemini-sound/mcp", token, timeout=90.0)
    init_ms = client.initialize()
    tools, list_ms = client.list_tools()
    tool_names = [t.get("name") for t in tools]
    assert "gemini_generate_sound" in tool_names, (
        f"Expected gemini_generate_sound in gemini-sound tools, got {tool_names}"
    )
    assert "gemini_sound_list_voices" in tool_names, (
        f"Expected gemini_sound_list_voices in gemini-sound tools, got {tool_names}"
    )

    voices_res, voices_ms = client.call_tool("gemini_sound_list_voices", {})
    assert not voices_res.get("isError"), f"gemini_sound_list_voices returned error: {voices_res}"
    voices_text = " ".join(str(c.get("text", "")) for c in voices_res.get("content", [])).strip()
    assert voices_text, f"Expected non-empty voice list from gemini_sound_list_voices, got: {voices_res}"

    gen_tool = next(t for t in tools if t.get("name") == "gemini_generate_sound")
    props = gen_tool.get("inputSchema", {}).get("properties", {})
    for drive_param in ("save_to_drive", "drive_filename", "drive_folder_id", "share_public"):
        assert drive_param in props, (
            f"Expected {drive_param!r} in gemini_generate_sound inputSchema, got {sorted(props)}"
        )
    assert "output_format" in props, (
        f"Expected 'output_format' in gemini_generate_sound inputSchema, got {sorted(props)}"
    )
    fmt_schema = props["output_format"]
    assert fmt_schema.get("default") == "mp3", (
        f"Expected output_format default 'mp3', got: {fmt_schema}"
    )
    assert {"mp3", "wav"}.issubset(set(fmt_schema.get("enum") or [])), (
        f"Expected output_format enum containing mp3 and wav, got: {fmt_schema}"
    )

    if call_generate:
        if "text" in props:
            gen_args: dict[str, Any] = {"text": "MCPX audio check."}
        elif "prompt" in props:
            gen_args = {"prompt": "MCPX audio check."}
        else:
            required = gen_tool.get("inputSchema", {}).get("required", [])
            first_key = required[0] if required else next(iter(props), "text")
            gen_args = {first_key: "MCPX audio check."}

        gen_res, gen_ms = client.call_tool("gemini_generate_sound", gen_args)
        assert not gen_res.get("isError"), f"gemini_generate_sound returned error: {gen_res}"
        audio_items = [c for c in gen_res.get("content", []) if c.get("type") == "audio"]
        assert audio_items, f"Expected AudioContent item from gemini_generate_sound, got: {gen_res}"

        audio = audio_items[0]
        mime = str(audio.get("mimeType", ""))
        assert mime == "audio/mpeg", f"Expected audio/mpeg mimeType, got: {mime!r}"
        raw_b64 = audio.get("data", "")
        assert isinstance(raw_b64, str) and raw_b64, "AudioContent data is empty"
        mp3_bytes = base64.b64decode(raw_b64)
        is_valid_mp3 = len(mp3_bytes) >= 128 and (
            mp3_bytes[:3] == b"ID3"
            or (
                mp3_bytes[0] == 0xFF
                and (mp3_bytes[1] & 0xE0) == 0xE0
                and ((mp3_bytes[1] >> 1) & 0x03) == 1
            )
        )
        assert is_valid_mp3, (
            f"Decoded audio is not a valid MP3 file (len={len(mp3_bytes)}, header={mp3_bytes[:12]!r})"
        )
        print(
            f"    PASS  gemini-sound initialize={init_ms:.1f}ms tools/list={list_ms:.1f}ms "
            f"list_voices={voices_ms:.1f}ms gemini_generate_sound={gen_ms:.1f}ms "
            f"mp3_bytes={len(mp3_bytes)} mime={mime}"
        )
    else:
        print(
            f"    PASS  gemini-sound initialize={init_ms:.1f}ms tools/list={list_ms:.1f}ms "
            f"list_voices={voices_ms:.1f}ms tools={tool_names}"
        )
    return client


def _parse_tool_json(result: dict[str, Any], label: str) -> dict[str, Any]:
    assert not result.get("isError"), f"{label} returned error: {result}"
    text = " ".join(str(c.get("text", "")) for c in result.get("content", [])).strip()
    assert text, f"Expected non-empty content from {label}, got: {result}"
    parsed = json.loads(text)
    assert isinstance(parsed, dict), f"Expected JSON object from {label}, got: {type(parsed).__name__}"
    return parsed


def run_twitterapi_e2e(base_url: str, token: str) -> McpStreamableClient:
    print("\n==> E2E test: twitterapi (local uv TwitterAPI.io read MCP)")
    client = McpStreamableClient(f"{base_url}/twitterapi/mcp", token, timeout=45.0)
    init_ms = client.initialize()
    tools, list_ms = client.list_tools()
    tool_names = [t.get("name") for t in tools]
    expected_tools = [
        "search_users",
        "get_user",
        "get_user_tweets",
        "search_tweets",
        "get_tweet_replies",
        "get_tweet_thread",
    ]
    for expected in expected_tools:
        assert expected in tool_names, f"Expected {expected} in twitterapi tools, got {tool_names}"

    search_users_res, su_ms = client.call_tool("search_users", {"query": "OpenAI"})
    search_users_data = _parse_tool_json(search_users_res, "twitterapi search_users")
    assert search_users_data.get("users"), f"Expected matching users from search_users: {search_users_data}"

    get_user_res, gu_ms = client.call_tool("get_user", {"username": "OpenAI"})
    get_user_data = _parse_tool_json(get_user_res, "twitterapi get_user")
    assert str(get_user_data.get("username", "")).lower() == "openai", (
        f"Unexpected get_user response: {get_user_data}"
    )

    user_tweets_res, ut_ms = client.call_tool("get_user_tweets", {"username": "OpenAI"})
    user_tweets_data = _parse_tool_json(user_tweets_res, "twitterapi get_user_tweets")
    tweets = user_tweets_data.get("tweets") or []
    assert tweets, f"Expected tweets from get_user_tweets: {user_tweets_data}"
    sample_tweet = next(
        (t for t in tweets if (t.get("metrics") or {}).get("replies", 0) > 0),
        tweets[0],
    )
    sample_tweet_id = str(sample_tweet.get("id", ""))
    assert sample_tweet_id.isdigit(), f"Expected numeric tweet id in get_user_tweets: {sample_tweet}"

    search_tweets_res, st_ms = client.call_tool(
        "search_tweets",
        {"query": "from:OpenAI", "query_type": "Latest"},
    )
    search_tweets_data = _parse_tool_json(search_tweets_res, "twitterapi search_tweets")
    assert search_tweets_data.get("tweets"), f"Expected tweets from search_tweets: {search_tweets_data}"

    replies_res, rep_ms = client.call_tool(
        "get_tweet_replies",
        {"tweet_id": sample_tweet_id, "sort_by": "Relevance"},
    )
    replies_data = _parse_tool_json(replies_res, "twitterapi get_tweet_replies")
    assert isinstance(replies_data.get("replies"), list), (
        f"Expected replies list from get_tweet_replies: {replies_data}"
    )

    thread_res, thr_ms = client.call_tool("get_tweet_thread", {"tweet_id": sample_tweet_id})
    thread_data = _parse_tool_json(thread_res, "twitterapi get_tweet_thread")
    assert isinstance(thread_data.get("tweets"), list), (
        f"Expected tweets list from get_tweet_thread: {thread_data}"
    )

    print(
        f"    PASS  twitterapi initialize={init_ms:.1f}ms tools/list={list_ms:.1f}ms "
        f"search_users={su_ms:.1f}ms get_user={gu_ms:.1f}ms get_user_tweets={ut_ms:.1f}ms "
        f"search_tweets={st_ms:.1f}ms get_tweet_replies={rep_ms:.1f}ms(n={len(replies_data['replies'])}) "
        f"get_tweet_thread={thr_ms:.1f}ms(n={len(thread_data['tweets'])})"
    )
    return client


def run_huji_slurm_e2e(
    base_url: str,
    token: str,
    logs_client: Optional[McpStreamableClient] = None,
) -> McpStreamableClient:
    print("\n==> E2E test: huji-slurm (local uv HUJI Slurm SSH MCP, disconnected check)")
    client = McpStreamableClient(f"{base_url}/huji-slurm/mcp", token, timeout=45.0)
    init_ms = client.initialize()
    tools, list_ms = client.list_tools()
    tool_names = [t.get("name") for t in tools]
    expected_tools = [
        "connect",
        "connection_status",
        "disconnect",
        "set_job_env",
        "submit_job",
        "job_status",
        "list_jobs",
        "cancel_job",
        "read_file",
        "cluster_info",
    ]
    for expected in expected_tools:
        assert expected in tool_names, f"Expected {expected} in huji-slurm tools, got {tool_names}"

    status_res, st_ms = client.call_tool("connection_status", {})
    status_data = _parse_tool_json(status_res, "huji-slurm connection_status")
    assert status_data.get("status") == "down" and status_data.get("connected") is False, (
        f"Expected huji-slurm connection_status down before connect, got: {status_data}"
    )
    job_env = status_data.get("job_env")
    assert isinstance(job_env, dict), f"Expected job_env object in connection_status: {status_data}"
    assert isinstance(job_env.get("names"), list) and isinstance(job_env.get("count"), int), (
        f"Unexpected job_env shape in connection_status: {job_env}"
    )
    assert "set_at" in job_env and job_env.get("set_in_current_connection") is False, (
        f"Expected set_at key and set_in_current_connection=False when down: {job_env}"
    )

    jobs_res, lj_ms = client.call_tool("list_jobs", {})
    assert jobs_res.get("isError") is True, (
        f"Expected list_jobs while disconnected to return isError=True, got: {jobs_res}"
    )
    err_text = " ".join(str(c.get("text", "")) for c in jobs_res.get("content", []))
    assert "not connected: ask the user for a new OTP and call connect" in err_text, (
        f"Unexpected disconnected error message from list_jobs: {err_text!r}"
    )

    canary = f"e2e-canary-{secrets.token_hex(8)}"
    env_res, env_ms = client.call_tool("set_job_env", {"env": {"E2E_CANARY_KEY": canary}})
    assert env_res.get("isError") is True, (
        f"Expected set_job_env while disconnected to return isError=True, got: {env_res}"
    )
    env_err_text = " ".join(str(c.get("text", "")) for c in env_res.get("content", []))
    assert "not connected: ask the user for a new OTP and call connect" in env_err_text, (
        f"Unexpected disconnected error message from set_job_env: {env_err_text!r}"
    )
    assert canary not in env_err_text, "Canary secret leaked in set_job_env disconnected error!"

    if logs_client is not None:
        for log_source in ("huji-slurm", "mcpx-gateway"):
            log_res, _ = logs_client.call_tool("get_logs", {"source": log_source, "lines": 100})
            assert not log_res.get("isError"), f"get_logs({log_source}) failed: {log_res}"
            log_text = " ".join(str(c.get("text", "")) for c in log_res.get("content", []))
            assert canary not in log_text, f"Canary secret leaked in {log_source} logs!"

    print(
        f"    PASS  huji-slurm initialize={init_ms:.1f}ms tools/list={list_ms:.1f}ms "
        f"connection_status={st_ms:.1f}ms(down) list_jobs_guard={lj_ms:.1f}ms "
        f"set_job_env_guard={env_ms:.1f}ms tools={tool_names}"
    )
    return client


def run_generic_server_e2e(base_url: str, token: str, server_name: str) -> McpStreamableClient:
    print(f"\n==> E2E test: {server_name} (generic Streamable HTTP MCP)")
    client = McpStreamableClient(f"{base_url}/{server_name}/mcp", token)
    init_ms = client.initialize()
    tools, list_ms = client.list_tools()
    tool_names = [t.get("name") for t in tools]
    assert tool_names, f"Expected at least one tool from {server_name}, got empty list"
    print(f"    PASS  {server_name} initialize={init_ms:.1f}ms tools/list={list_ms:.1f}ms tools={tool_names}")
    return client


def run_unified_e2e(base_url: str, token: str, active_servers: list[str]) -> McpStreamableClient:
    print("\n==> E2E test: unified /mcp (all enabled servers namespaced as <server>__<tool>)")
    client = McpStreamableClient(f"{base_url}/mcp", token)
    init_ms = client.initialize()
    tools, list_ms = client.list_tools()
    tool_names = [t.get("name", "") for t in tools]

    for srv in active_servers:
        prefix = f"{srv}__"
        assert any(name.startswith(prefix) for name in tool_names), (
            f"Expected at least one '{prefix}*' tool on /mcp for enabled server '{srv}', got {tool_names}"
        )

    expected_by_server = {
        "uv-time": ["uv-time__get_current_time"],
        "mcpx-logs": ["mcpx-logs__list_log_sources", "mcpx-logs__get_logs"],
        "context7": ["context7__resolve-library-id"],
        "gemini-sound": ["gemini-sound__gemini_sound_list_voices", "gemini-sound__gemini_generate_sound"],
        "twitterapi": [
            "twitterapi__search_users",
            "twitterapi__get_user",
            "twitterapi__get_user_tweets",
            "twitterapi__search_tweets",
            "twitterapi__get_tweet_replies",
            "twitterapi__get_tweet_thread",
        ],
        "huji-slurm": [
            "huji-slurm__connect",
            "huji-slurm__connection_status",
            "huji-slurm__disconnect",
            "huji-slurm__set_job_env",
            "huji-slurm__submit_job",
            "huji-slurm__job_status",
            "huji-slurm__list_jobs",
            "huji-slurm__cancel_job",
            "huji-slurm__read_file",
            "huji-slurm__cluster_info",
        ],
    }
    for srv in active_servers:
        for expected in expected_by_server.get(srv, []):
            assert expected in tool_names, f"Expected '{expected}' on /mcp, got {tool_names}"

    call_timings: list[str] = []
    if "uv-time" in active_servers:
        res, ms = client.call_tool("uv-time__get_current_time", {"timezone": "UTC"})
        assert not res.get("isError"), f"unified uv-time__get_current_time failed: {res}"
        content = res.get("content", [])
        assert content and any("UTC" in str(c.get("text", "")) or "datetime" in str(c.get("text", "")) for c in content), (
            f"Unexpected unified uv-time response: {res}"
        )
        call_timings.append(f"uv-time__get_current_time={ms:.1f}ms")

    if "mcpx-logs" in active_servers:
        res, ms = client.call_tool("mcpx-logs__list_log_sources", {})
        assert not res.get("isError"), f"unified mcpx-logs__list_log_sources failed: {res}"
        text = " ".join(str(c.get("text", "")) for c in res.get("content", [])).strip()
        assert text, f"Expected non-empty unified list_log_sources output, got: {res}"
        call_timings.append(f"mcpx-logs__list_log_sources={ms:.1f}ms")

    if "context7" in active_servers:
        resolve_tool = next(t for t in tools if t.get("name") == "context7__resolve-library-id")
        props = resolve_tool.get("inputSchema", {}).get("properties", {})
        c7_args: dict[str, Any] = {"libraryName": "fastapi"}
        if "query" in props:
            c7_args["query"] = "FastAPI routing and dependencies"
        res, ms = client.call_tool("context7__resolve-library-id", c7_args)
        assert not res.get("isError"), f"unified context7__resolve-library-id failed: {res}"
        text_blob = " ".join(str(c.get("text", "")) for c in res.get("content", []))
        assert len(text_blob.strip()) > 20, f"Expected non-empty unified Context7 response, got: {res}"
        call_timings.append(f"context7__resolve-library-id={ms:.1f}ms")

    print(
        f"    PASS  unified /mcp initialize={init_ms:.1f}ms tools/list={list_ms:.1f}ms "
        f"count={len(tool_names)} {' '.join(call_timings)}"
    )
    return client


def run_ops_group_e2e(base_url: str, token: str) -> McpStreamableClient:
    print("\n==> E2E test: group /groups/ops/mcp (allow-list isolation & negative call rejection)")
    client = McpStreamableClient(f"{base_url}/groups/ops/mcp", token)
    init_ms = client.initialize()
    tools, list_ms = client.list_tools()
    tool_names = [t.get("name", "") for t in tools]

    allowed_expected = [
        "uv-time__get_current_time",
        "mcpx-logs__list_log_sources",
        "mcpx-logs__get_logs",
    ]
    for name in allowed_expected:
        assert name in tool_names, f"Expected '{name}' in /groups/ops/mcp tools, got {tool_names}"

    disallowed_expected = [
        "uv-time__convert_time",
        "gemini-sound__gemini_sound_list_voices",
        "context7__resolve-library-id",
    ]
    for name in disallowed_expected:
        assert name not in tool_names, f"Disallowed tool '{name}' leaked into /groups/ops/mcp: {tool_names}"

    time_res, time_ms = client.call_tool("uv-time__get_current_time", {"timezone": "UTC"})
    assert not time_res.get("isError"), f"ops uv-time__get_current_time failed: {time_res}"
    content = time_res.get("content", [])
    assert content and any("UTC" in str(c.get("text", "")) or "datetime" in str(c.get("text", "")) for c in content), (
        f"Unexpected ops uv-time response: {time_res}"
    )

    logs_res, logs_ms = client.call_tool("mcpx-logs__list_log_sources", {})
    assert not logs_res.get("isError"), f"ops mcpx-logs__list_log_sources failed: {logs_res}"
    logs_text = " ".join(str(c.get("text", "")) for c in logs_res.get("content", [])).strip()
    assert logs_text, f"Expected non-empty ops list_log_sources output, got: {logs_res}"

    # Negative test: disallowed tool must be cleanly rejected.
    denied_resp, deny_ms = client.rpc(
        "tools/call",
        {
            "name": "uv-time__convert_time",
            "arguments": {"source_timezone": "UTC", "time": "12:00", "target_timezone": "America/New_York"},
        },
        allow_error=True,
    )
    is_rejected = ("error" in denied_resp) or (denied_resp.get("result", {}).get("isError") is True)
    assert is_rejected, f"Expected disallowed tool uv-time__convert_time to be rejected on /groups/ops/mcp: {denied_resp}"

    print(
        f"    PASS  /groups/ops/mcp initialize={init_ms:.1f}ms tools/list={list_ms:.1f}ms "
        f"get_current_time={time_ms:.1f}ms list_log_sources={logs_ms:.1f}ms "
        f"disallowed_reject={deny_ms:.1f}ms tools={tool_names}"
    )
    return client


def run_generic_group_e2e(base_url: str, token: str, group_name: str) -> McpStreamableClient:
    print(f"\n==> E2E test: group /groups/{group_name}/mcp")
    client = McpStreamableClient(f"{base_url}/groups/{group_name}/mcp", token)
    init_ms = client.initialize()
    tools, list_ms = client.list_tools()
    tool_names = [t.get("name") for t in tools]
    assert tool_names, f"Expected at least one tool from group '{group_name}', got empty list"
    print(
        f"    PASS  /groups/{group_name}/mcp initialize={init_ms:.1f}ms "
        f"tools/list={list_ms:.1f}ms tools={tool_names}"
    )
    return client


def run_skills_e2e(
    base_url: str,
    token: str,
    active_servers: list[str],
    active_groups: list[str],
) -> None:
    print("\n==> E2E test: Built-in Skills (per-server MCP, unified /mcp, group /groups/*/mcp)")
    expected_all_skills = {"huji-slurm", "gemini-sound", "twitterapi", "mcpx-logs", "mcpx-rest"}
    skilled_servers = [s for s in ("huji-slurm", "gemini-sound", "twitterapi", "mcpx-logs") if s in active_servers]
    checked_isolation = False

    for srv in skilled_servers:
        client = McpStreamableClient(f"{base_url}/{srv}/mcp", token)
        init_ms = client.initialize()
        instructions = str(client.init_result.get("instructions") or "")
        assert "get_skill" in instructions, (
            f"Expected initialize instructions on /{srv}/mcp to mention get_skill, got: {instructions!r}"
        )

        tools, list_ms = client.list_tools()
        tool_names = [t.get("name") for t in tools]
        assert "get_skill" in tool_names, f"Expected get_skill on /{srv}/mcp, got {tool_names}"

        skill_res, call_ms = client.call_tool("get_skill", {})
        assert not skill_res.get("isError"), f"get_skill on /{srv}/mcp returned error: {skill_res}"
        tool_text = " ".join(str(c.get("text", "")) for c in skill_res.get("content", [])).strip()
        assert srv in tool_text and "#" in tool_text, f"Unexpected get_skill output on /{srv}/mcp: {tool_text[:200]}"

        resources, r_list_ms = client.list_resources()
        uris = [str(r.get("uri")) for r in resources]
        expected_uri = f"skill://{srv}/SKILL.md"
        assert expected_uri in uris, f"Expected resource {expected_uri} on /{srv}/mcp, got {uris}"

        read_res, r_read_ms = client.read_resource(expected_uri)
        contents = read_res.get("contents") or []
        assert contents and str(contents[0].get("text", "")).strip() == tool_text, (
            f"Resource {expected_uri} did not match get_skill output on /{srv}/mcp"
        )

        if not checked_isolation:
            bad_res, _ = client.rpc(
                "tools/call",
                {"name": "get_skill", "arguments": {"name": "mcpx-rest"}},
                allow_error=True,
            )
            assert ("error" in bad_res) or (bad_res.get("result", {}).get("isError") is True), (
                f"Expected cross-server skill fetch on /{srv}/mcp to fail, got: {bad_res}"
            )
            checked_isolation = True

        print(
            f"    PASS  /{srv}/mcp skill init={init_ms:.1f}ms tools/list={list_ms:.1f}ms "
            f"get_skill={call_ms:.1f}ms res_list={r_list_ms:.1f}ms res_read={r_read_ms:.1f}ms"
        )

    if "uv-time" in active_servers:
        uv_client = McpStreamableClient(f"{base_url}/uv-time/mcp", token)
        uv_client.initialize()
        uv_tools, _ = uv_client.list_tools()
        uv_tool_names = [t.get("name") for t in uv_tools]
        assert "get_skill" not in uv_tool_names, (
            f"Did not expect get_skill on /uv-time/mcp without matching skill: {uv_tool_names}"
        )
        print("    PASS  /uv-time/mcp omits get_skill (no uv-time skill)")

    # Unified /mcp skills
    unified = McpStreamableClient(f"{base_url}/mcp", token)
    unified.initialize()
    uni_tools, _ = unified.list_tools()
    uni_names = [t.get("name") for t in uni_tools]
    assert "skills__list_skills" in uni_names and "skills__get_skill" in uni_names, (
        f"Expected skills__list_skills & skills__get_skill on /mcp, got {uni_names}"
    )
    list_res, uni_list_ms = unified.call_tool("skills__list_skills", {})
    list_data = _parse_tool_json(list_res, "unified skills__list_skills")
    listed_names = {s.get("name") for s in list_data.get("skills", [])}
    missing = expected_all_skills - listed_names
    assert not missing, f"Missing skills in unified skills__list_skills: {missing} (got {listed_names})"

    rest_skill_res, uni_get_ms = unified.call_tool("skills__get_skill", {"name": "mcpx-rest"})
    assert not rest_skill_res.get("isError"), f"unified skills__get_skill(mcpx-rest) failed: {rest_skill_res}"
    rest_skill_text = " ".join(str(c.get("text", "")) for c in rest_skill_res.get("content", [])).strip()
    assert "/<server-name>/<tool_name>" in rest_skill_text, (
        f"Unexpected mcpx-rest skill text on /mcp: {rest_skill_text[:200]}"
    )

    uni_resources, _ = unified.list_resources()
    uni_uris = [str(r.get("uri")) for r in uni_resources]
    assert "skill://mcpx-rest/SKILL.md" in uni_uris, f"Missing skill://mcpx-rest/SKILL.md in /mcp resources: {uni_uris}"
    uni_read, _ = unified.read_resource("skill://mcpx-rest/SKILL.md")
    assert str(uni_read.get("contents", [{}])[0].get("text", "")).strip() == rest_skill_text
    print(
        f"    PASS  unified /mcp skills (count={len(listed_names)} "
        f"list={uni_list_ms:.1f}ms get(mcpx-rest)={uni_get_ms:.1f}ms)"
    )

    # Group /groups/ops/mcp scoped skills
    if "ops" in active_groups:
        ops = McpStreamableClient(f"{base_url}/groups/ops/mcp", token)
        ops.initialize()
        ops_tools, _ = ops.list_tools()
        ops_names = [t.get("name") for t in ops_tools]
        assert "skills__list_skills" in ops_names and "skills__get_skill" in ops_names, (
            f"Expected skills tools in /groups/ops/mcp, got {ops_names}"
        )
        ops_list_res, _ = ops.call_tool("skills__list_skills", {})
        ops_skill_names = {s.get("name") for s in _parse_tool_json(ops_list_res, "ops skills__list_skills").get("skills", [])}
        assert "mcpx-logs" in ops_skill_names, f"Expected mcpx-logs skill in ops group: {ops_skill_names}"
        for forbidden in ("huji-slurm", "gemini-sound"):
            assert forbidden not in ops_skill_names, (
                f"Skill '{forbidden}' leaked into /groups/ops/mcp: {ops_skill_names}"
            )

        ops_get_res, _ = ops.call_tool("skills__get_skill", {"name": "mcpx-logs"})
        assert not ops_get_res.get("isError"), f"ops skills__get_skill(mcpx-logs) failed: {ops_get_res}"

        denied_skill, _ = ops.rpc(
            "tools/call",
            {"name": "skills__get_skill", "arguments": {"name": "huji-slurm"}},
            allow_error=True,
        )
        assert ("error" in denied_skill) or (denied_skill.get("result", {}).get("isError") is True), (
            f"Expected disallowed skill huji-slurm to be rejected in /groups/ops/mcp: {denied_skill}"
        )
        print(f"    PASS  /groups/ops/mcp scoped skills (allowed={sorted(ops_skill_names)})")


def run_rest_e2e(
    base_url: str,
    token: str,
    oauth_password: str,
    active_servers: list[str],
    logs_client: Optional[McpStreamableClient],
    skip_oauth: bool,
) -> None:
    print("\n==> E2E test: Direct REST API (GET /<server>, POST /<server>/<tool>, /skills)")
    auth_headers = {"Authorization": f"Bearer {token}"}
    probe_srv = "uv-time" if "uv-time" in active_servers else active_servers[0]

    # 1. Auth enforcement
    r_no_auth_get = http_request(f"{base_url}/{probe_srv}")
    assert r_no_auth_get.status == 401, (
        f"Expected 401 for unauthenticated GET /{probe_srv}, got {r_no_auth_get.status}"
    )
    if not skip_oauth:
        _assert_rfc9728_challenge(r_no_auth_get, f"GET /{probe_srv}")

    r_no_auth_post = http_request(f"{base_url}/skills/list_skills", method="POST", payload={})
    assert r_no_auth_post.status == 401, (
        f"Expected 401 for unauthenticated POST /skills/list_skills, got {r_no_auth_post.status}"
    )
    r_bad_tok = http_request(
        f"{base_url}/skills/list_skills",
        method="POST",
        headers={"Authorization": "Bearer invalid-token"},
        payload={},
    )
    assert r_bad_tok.status == 401, f"Expected 401 for bad token on REST, got {r_bad_tok.status}"
    if not skip_oauth and oauth_password:
        r_oauth_pw = http_request(
            f"{base_url}/skills/list_skills",
            method="POST",
            headers={"Authorization": f"Bearer {oauth_password}"},
            payload={},
        )
        assert r_oauth_pw.status == 401, (
            f"Expected 401 when using MCP_OAUTH_PASSWORD as Bearer on REST, got {r_oauth_pw.status}"
        )
    print("    PASS  REST auth guard (no token, bad token, OAuth password) -> HTTP 401")

    # 2. Discovery endpoints
    r_skills = http_request(f"{base_url}/skills", headers=auth_headers)
    assert r_skills.status == 200, f"GET /skills failed: HTTP {r_skills.status} {r_skills.body}"
    skills_doc = json.loads(r_skills.body)
    assert skills_doc.get("server") == "skills"
    skill_names = {s.get("name") for s in skills_doc.get("skills", [])}
    for expected in ("huji-slurm", "gemini-sound", "twitterapi", "mcpx-logs", "mcpx-rest"):
        assert expected in skill_names, f"Missing '{expected}' in GET /skills: {skill_names}"

    r_missing_srv = http_request(f"{base_url}/no-such-server", headers=auth_headers)
    assert r_missing_srv.status == 404, f"Expected 404 for GET /no-such-server, got {r_missing_srv.status}"

    r_probe = http_request(f"{base_url}/{probe_srv}", headers=auth_headers)
    assert r_probe.status == 200, f"GET /{probe_srv} failed: HTTP {r_probe.status} {r_probe.body}"
    probe_doc = json.loads(r_probe.body)
    assert probe_doc.get("healthy") is True and probe_doc.get("tools"), (
        f"Expected healthy tool list from GET /{probe_srv}, got {probe_doc}"
    )
    probe_tool = probe_doc["tools"][0]["name"]
    print(f"    PASS  REST discovery (GET /skills count={len(skill_names)}, GET /{probe_srv} tools={len(probe_doc['tools'])})")

    # 3. Tool & skill invocations over REST
    r_ls_skills = http_request(
        f"{base_url}/skills/list_skills",
        method="POST",
        headers=auth_headers,
        raw_body=b"",
    )
    assert r_ls_skills.status == 200, f"POST /skills/list_skills failed: HTTP {r_ls_skills.status} {r_ls_skills.body}"
    ls_skills_doc = json.loads(r_ls_skills.body)
    assert ls_skills_doc.get("ok") is True and len(ls_skills_doc["result"].get("skills", [])) >= 5

    r_get_skill = http_request(
        f"{base_url}/skills/get_skill",
        method="POST",
        headers=auth_headers,
        payload={"name": "mcpx-rest"},
    )
    assert r_get_skill.status == 200, f"POST /skills/get_skill failed: HTTP {r_get_skill.status} {r_get_skill.body}"
    get_skill_doc = json.loads(r_get_skill.body)
    assert get_skill_doc.get("ok") is True and get_skill_doc["result"].get("name") == "mcpx-rest"
    print(
        f"    PASS  POST /skills/* (list_skills={r_ls_skills.elapsed_ms:.1f}ms, "
        f"get_skill={r_get_skill.elapsed_ms:.1f}ms)"
    )

    if "uv-time" in active_servers:
        r_uv = http_request(
            f"{base_url}/uv-time/get_current_time",
            method="POST",
            headers=auth_headers,
            payload={"timezone": "UTC"},
        )
        assert r_uv.status == 200, f"POST /uv-time/get_current_time failed: HTTP {r_uv.status} {r_uv.body}"
        uv_doc = json.loads(r_uv.body)
        assert uv_doc.get("ok") is True and "UTC" in json.dumps(uv_doc.get("result")), (
            f"Unexpected REST uv-time payload: {uv_doc}"
        )
        print(f"    PASS  POST /uv-time/get_current_time -> HTTP 200 ({r_uv.elapsed_ms:.1f} ms)")

    if "mcpx-logs" in active_servers:
        r_logs = http_request(
            f"{base_url}/mcpx-logs/list_log_sources",
            method="POST",
            headers=auth_headers,
            raw_body=b"",
        )
        assert r_logs.status == 200, f"POST /mcpx-logs/list_log_sources failed: HTTP {r_logs.status} {r_logs.body}"
        logs_doc = json.loads(r_logs.body)
        assert logs_doc.get("ok") is True and "gateway" in logs_doc.get("result", {}), (
            f"Unexpected REST mcpx-logs payload: {logs_doc}"
        )
        print(f"    PASS  POST /mcpx-logs/list_log_sources (empty body) -> HTTP 200 ({r_logs.elapsed_ms:.1f} ms)")

    if "gemini-sound" in active_servers:
        r_voices = http_request(
            f"{base_url}/gemini-sound/gemini_sound_list_voices",
            method="POST",
            headers=auth_headers,
            payload={},
        )
        assert r_voices.status == 200, (
            f"POST /gemini-sound/gemini_sound_list_voices failed: HTTP {r_voices.status} {r_voices.body}"
        )
        voices_doc = json.loads(r_voices.body)
        assert voices_doc.get("ok") is True and "Kore" in voices_doc.get("result", []), (
            f"Unexpected REST gemini-sound voices: {voices_doc}"
        )
        print(f"    PASS  POST /gemini-sound/gemini_sound_list_voices -> HTTP 200 ({r_voices.elapsed_ms:.1f} ms)")

    if "twitterapi" in active_servers:
        r_tw = http_request(
            f"{base_url}/twitterapi/get_user",
            method="POST",
            headers=auth_headers,
            payload={"username": "OpenAI"},
        )
        assert r_tw.status == 200, f"POST /twitterapi/get_user failed: HTTP {r_tw.status} {r_tw.body}"
        tw_doc = json.loads(r_tw.body)
        assert tw_doc.get("ok") is True and str(tw_doc.get("result", {}).get("username", "")).lower() == "openai", (
            f"Unexpected REST twitterapi get_user payload: {tw_doc}"
        )
        print(f"    PASS  POST /twitterapi/get_user -> HTTP 200 ({r_tw.elapsed_ms:.1f} ms)")

    if "huji-slurm" in active_servers:
        r_hs_disc = http_request(f"{base_url}/huji-slurm", headers=auth_headers)
        assert r_hs_disc.status == 200, f"GET /huji-slurm failed: HTTP {r_hs_disc.status}"
        hs_tools = {t.get("name") for t in json.loads(r_hs_disc.body).get("tools", [])}
        assert {"connection_status", "get_skill"}.issubset(hs_tools), f"Missing huji-slurm REST tools: {hs_tools}"

        r_hs_st = http_request(
            f"{base_url}/huji-slurm/connection_status",
            method="POST",
            headers=auth_headers,
            payload={},
        )
        assert r_hs_st.status == 200, f"POST /huji-slurm/connection_status failed: HTTP {r_hs_st.status}"
        hs_st_doc = json.loads(r_hs_st.body)
        assert hs_st_doc.get("ok") is True and hs_st_doc.get("result", {}).get("status") == "down", (
            f"Unexpected REST huji-slurm connection_status: {hs_st_doc}"
        )

        r_hs_skill = http_request(
            f"{base_url}/huji-slurm/get_skill",
            method="POST",
            headers=auth_headers,
            raw_body=b"",
        )
        assert r_hs_skill.status == 200, f"POST /huji-slurm/get_skill failed: HTTP {r_hs_skill.status}"
        hs_skill_doc = json.loads(r_hs_skill.body)
        assert hs_skill_doc.get("ok") is True and hs_skill_doc.get("result", {}).get("name") == "huji-slurm"

        r_hs_err = http_request(
            f"{base_url}/huji-slurm/list_jobs",
            method="POST",
            headers=auth_headers,
            payload={},
        )
        assert r_hs_err.status == 400, f"Expected 400 for disconnected REST list_jobs, got {r_hs_err.status}"
        hs_err_doc = json.loads(r_hs_err.body)
        assert hs_err_doc.get("ok") is False and hs_err_doc.get("isError") is True
        assert "not connected" in hs_err_doc.get("error", ""), f"Unexpected error text: {hs_err_doc}"

        rest_canary = f"rest-canary-{secrets.token_hex(8)}"
        r_hs_canary = http_request(
            f"{base_url}/huji-slurm/set_job_env",
            method="POST",
            headers=auth_headers,
            payload={"env": {"REST_CANARY_KEY": rest_canary}},
        )
        assert r_hs_canary.status == 400, f"Expected 400 for disconnected REST set_job_env, got {r_hs_canary.status}"
        assert rest_canary not in r_hs_canary.body, "Canary secret leaked in REST error response!"
        if logs_client is not None:
            for log_source in ("huji-slurm", "mcpx-gateway"):
                log_res, _ = logs_client.call_tool("get_logs", {"source": log_source, "lines": 100})
                assert not log_res.get("isError"), f"get_logs({log_source}) failed: {log_res}"
                log_text = " ".join(str(c.get("text", "")) for c in log_res.get("content", []))
                assert rest_canary not in log_text, f"REST canary secret leaked in {log_source} logs!"
        print(
            f"    PASS  POST /huji-slurm/* (status={r_hs_st.elapsed_ms:.1f}ms, "
            f"get_skill={r_hs_skill.elapsed_ms:.1f}ms, disconnected 400 & secret hygiene OK)"
        )

    # 4. Negative routing, method, and JSON validation checks
    r_bad_tool = http_request(
        f"{base_url}/{probe_srv}/no_such_tool",
        method="POST",
        headers=auth_headers,
        payload={},
    )
    assert r_bad_tool.status == 404, f"Expected 404 for unknown REST tool, got {r_bad_tool.status}"
    assert json.loads(r_bad_tool.body).get("error") == "tool_not_found"

    r_bad_srv = http_request(
        f"{base_url}/no-such-server/foo",
        method="POST",
        headers=auth_headers,
        payload={},
    )
    assert r_bad_srv.status == 404, f"Expected 404 for unknown REST server, got {r_bad_srv.status}"

    r_get_tool = http_request(f"{base_url}/{probe_srv}/{probe_tool}", headers=auth_headers)
    assert r_get_tool.status == 405 and r_get_tool.headers.get("allow") == "POST", (
        f"Expected 405 Allow: POST on GET /{probe_srv}/{probe_tool}, got {r_get_tool.status}"
    )

    r_post_srv = http_request(
        f"{base_url}/{probe_srv}",
        method="POST",
        headers=auth_headers,
        payload={},
    )
    assert r_post_srv.status == 405 and r_post_srv.headers.get("allow") == "GET", (
        f"Expected 405 Allow: GET on POST /{probe_srv}, got {r_post_srv.status}"
    )

    r_bad_json = http_request(
        f"{base_url}/{probe_srv}/{probe_tool}",
        method="POST",
        headers={**auth_headers, "Content-Type": "application/json"},
        raw_body=b"{bad",
    )
    assert r_bad_json.status == 400 and json.loads(r_bad_json.body).get("error") == "invalid_json", (
        f"Expected 400 invalid_json, got {r_bad_json.status} {r_bad_json.body}"
    )

    r_non_obj = http_request(
        f"{base_url}/{probe_srv}/{probe_tool}",
        method="POST",
        headers={**auth_headers, "Content-Type": "application/json"},
        raw_body=b"[1,2]",
    )
    assert r_non_obj.status == 400 and json.loads(r_non_obj.body).get("error") == "invalid_arguments", (
        f"Expected 400 invalid_arguments, got {r_non_obj.status} {r_non_obj.body}"
    )
    print("    PASS  REST error contracts (404 unknown server/tool, 405 Allow, 400 JSON checks)")


def run_profiling(
    base_url: str,
    token: str,
    unified_client: Optional[McpStreamableClient],
    unified_has_uv_time: bool,
    uv_client: Optional[McpStreamableClient],
    ops_client: Optional[McpStreamableClient],
    c7_client: Optional[McpStreamableClient],
    logs_client: Optional[McpStreamableClient],
    iterations: int,
    max_p95_health_ms: float,
    max_p95_uv_ms: float,
) -> list[ProfileSummary]:
    print(f"\n==> Latency profiling ({iterations} warm iterations each)")
    auth_headers = {"Authorization": f"Bearer {token}"}

    health_prof = ProfileSummary("GET /_healthz (auth)")
    summaries: list[ProfileSummary] = [health_prof]

    unified_prof = (
        ProfileSummary("POST /mcp tools/call (unified)" if unified_has_uv_time else "POST /mcp tools/list (unified)")
        if unified_client
        else None
    )
    uv_prof = ProfileSummary("POST /uv-time/mcp tools/call (uvx stdio)") if uv_client else None
    rest_uv_prof = ProfileSummary("POST /uv-time/get_current_time (REST)") if uv_client else None
    ops_prof = ProfileSummary("POST /groups/ops/mcp tools/call (group)") if ops_client else None
    c7_prof = ProfileSummary("POST /context7/mcp tools/list (remote proxy)") if c7_client else None
    logs_prof = ProfileSummary("POST /mcpx-logs/mcp tools/call (list_log_sources)") if logs_client else None
    for prof in (unified_prof, uv_prof, rest_uv_prof, ops_prof, c7_prof, logs_prof):
        if prof is not None:
            summaries.append(prof)

    for _ in range(iterations):
        r = http_request(f"{base_url}/_healthz", headers=auth_headers)
        assert r.status == 200
        health_prof.samples_ms.append(r.elapsed_ms)

        if unified_client and unified_prof:
            if unified_has_uv_time:
                _, uni_ms = unified_client.call_tool("uv-time__get_current_time", {"timezone": "UTC"})
            else:
                _, uni_ms = unified_client.list_tools()
            unified_prof.samples_ms.append(uni_ms)

        if uv_client and uv_prof:
            _, uv_ms = uv_client.call_tool("get_current_time", {"timezone": "UTC"})
            uv_prof.samples_ms.append(uv_ms)

        if uv_client and rest_uv_prof:
            r_rest = http_request(
                f"{base_url}/uv-time/get_current_time",
                method="POST",
                headers=auth_headers,
                payload={"timezone": "UTC"},
            )
            assert r_rest.status == 200
            rest_uv_prof.samples_ms.append(r_rest.elapsed_ms)

        if ops_client and ops_prof:
            _, ops_ms = ops_client.call_tool("uv-time__get_current_time", {"timezone": "UTC"})
            ops_prof.samples_ms.append(ops_ms)

        if c7_client and c7_prof:
            _, c7_ms = c7_client.list_tools()
            c7_prof.samples_ms.append(c7_ms)

        if logs_client and logs_prof:
            _, logs_ms = logs_client.call_tool("list_log_sources", {})
            logs_prof.samples_ms.append(logs_ms)

    print(f"\n{'Operation':<52} {'Min':>8} {'p50':>8} {'Avg':>8} {'p95':>8} {'Max':>8}")
    print("-" * 96)
    for s in summaries:
        print(
            f"{s.name:<52} {s.min_ms:>7.1f}ms {s.p50_ms:>7.1f}ms "
            f"{s.avg_ms:>7.1f}ms {s.p95_ms:>7.1f}ms {s.max_ms:>7.1f}ms"
        )

    assert health_prof.p95_ms <= max_p95_health_ms, (
        f"Healthcheck p95 latency {health_prof.p95_ms:.1f}ms exceeded budget {max_p95_health_ms:.1f}ms"
    )
    budget_parts = [f"health p95 {health_prof.p95_ms:.1f}ms <= {max_p95_health_ms:.0f}ms"]

    for label, prof in (
        ("unified", unified_prof),
        ("uv-time", uv_prof),
        ("rest-uv-time", rest_uv_prof),
        ("ops-group", ops_prof),
    ):
        if prof is not None:
            assert prof.p95_ms <= max_p95_uv_ms, (
                f"{label} p95 latency {prof.p95_ms:.1f}ms exceeded budget {max_p95_uv_ms:.1f}ms"
            )
            budget_parts.append(f"{label} p95 {prof.p95_ms:.1f}ms <= {max_p95_uv_ms:.0f}ms")

    print(f"\n    PASS  Latency budgets satisfied ({', '.join(budget_parts)})")
    return summaries


def _parse_csv(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


def main() -> int:
    parser = argparse.ArgumentParser(description="E2E & profiling suite for live mcpx-gateway")
    default_host = (os.environ.get("MCP_SUBDOMAIN") or "").strip() or (os.environ.get("DOMAIN") or "").strip()
    if default_host and not default_host.lower().startswith(("http://", "https://")):
        default_base_url = f"https://{default_host}"
    else:
        default_base_url = default_host
    parser.add_argument(
        "--base-url",
        default=default_base_url,
        help="Gateway base URL (default: https://$MCP_SUBDOMAIN or https://$DOMAIN)",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("MCP_BEARER_TOKEN", ""),
        help="Static Gateway Bearer token (default: $MCP_BEARER_TOKEN)",
    )
    parser.add_argument(
        "--oauth-password",
        default=os.environ.get("MCP_OAUTH_PASSWORD", ""),
        help="OAuth 2.1 consent password, distinct from --token (default: $MCP_OAUTH_PASSWORD)",
    )
    parser.add_argument(
        "--oauth-client-id",
        default=os.environ.get("MCP_OAUTH_CLIENT_ID", ""),
        help="Optional pre-registered OAuth client_id (default: $MCP_OAUTH_CLIENT_ID)",
    )
    parser.add_argument(
        "--oauth-client-secret",
        default=os.environ.get("MCP_OAUTH_CLIENT_SECRET", ""),
        help="Optional pre-registered OAuth client_secret (default: $MCP_OAUTH_CLIENT_SECRET)",
    )
    parser.add_argument(
        "--servers",
        default="",
        help="Comma-separated servers to test (default: auto-detected via scripts/mcp-servers.sh list)",
    )
    parser.add_argument(
        "--skip-servers",
        default="",
        help="Comma-separated servers to skip (e.g. gemini-sound,context7)",
    )
    parser.add_argument(
        "--groups",
        default="",
        help="Comma-separated groups to test (default: auto-detected via scripts/mcp-servers.sh list-groups; 'none' to disable)",
    )
    parser.add_argument(
        "--skip-groups",
        default="",
        help="Comma-separated groups to skip (e.g. ops)",
    )
    parser.add_argument(
        "--skip-oauth",
        action="store_true",
        help="Skip OAuth 2.1 checks and /_healthz 401 check (for direct testing against local http://127.0.0.1:9000)",
    )
    parser.add_argument(
        "--call-gemini-sound",
        action="store_true",
        help="Invoke gemini_generate_sound and verify valid MP3 AudioContent (uses Gemini API)",
    )
    parser.add_argument("--iterations", type=int, default=5, help="Warm profiling iterations per operation")
    parser.add_argument("--max-p95-health-ms", type=float, default=1500.0, help="p95 budget for /_healthz (ms)")
    parser.add_argument("--max-p95-uv-ms", type=float, default=2000.0, help="p95 budget for MCP tool calls (ms)")
    parser.add_argument("--json-out", default="", help="Optional path to write JSON profiling report")
    args = parser.parse_args()

    if args.iterations < 1:
        parser.error("--iterations must be >= 1")

    base_url = args.base_url.strip().rstrip("/")
    if not base_url or not args.token:
        parser.error("Provide --base-url (or MCP_SUBDOMAIN / DOMAIN) and --token (or MCP_BEARER_TOKEN).")

    if not args.skip_oauth:
        if not args.oauth_password:
            parser.error("Provide --oauth-password (or $MCP_OAUTH_PASSWORD) when OAuth checks are enabled.")
        if args.oauth_password == args.token:
            parser.error("--oauth-password ($MCP_OAUTH_PASSWORD) must differ from --token ($MCP_BEARER_TOKEN).")

    servers = _parse_csv(args.servers) if args.servers else discover_enabled_servers()
    skip_servers = set(_parse_csv(args.skip_servers))
    active_servers = [s for s in servers if s not in skip_servers]
    if not active_servers:
        parser.error("No servers selected to test after applying --skip-servers.")

    if args.groups.strip().lower() == "none":
        groups: list[str] = []
    elif args.groups:
        groups = _parse_csv(args.groups)
    else:
        groups = discover_enabled_groups()
    skip_groups = set(_parse_csv(args.skip_groups))
    active_groups = [g for g in groups if g not in skip_groups]

    probe_server = "uv-time" if "uv-time" in active_servers else active_servers[0]
    probe_group = "ops" if "ops" in active_groups else (active_groups[0] if active_groups else None)
    probe_rest_path = "/uv-time/get_current_time" if "uv-time" in active_servers else "/skills/list_skills"

    run_security_and_health_checks(
        base_url,
        args.token,
        oauth_password=args.oauth_password,
        probe_server=probe_server,
        probe_group=probe_group,
        probe_rest_path=probe_rest_path,
        skip_oauth=args.skip_oauth,
    )
    if not args.skip_oauth:
        run_oauth_e2e(
            base_url,
            bearer_token=args.token,
            consent_password=args.oauth_password,
            probe_server=probe_server,
            probe_group=probe_group,
            active_servers=active_servers,
            oauth_client_id=args.oauth_client_id.strip(),
            oauth_client_secret=args.oauth_client_secret.strip(),
        )

    uv_client: Optional[McpStreamableClient] = None
    c7_client: Optional[McpStreamableClient] = None
    logs_client: Optional[McpStreamableClient] = None

    for server in active_servers:
        if server == "uv-time":
            uv_client = run_uv_time_e2e(base_url, args.token)
        elif server == "context7":
            c7_client = run_context7_e2e(base_url, args.token)
        elif server == "mcpx-logs":
            logs_client = run_mcpx_logs_e2e(base_url, args.token)
        elif server == "gemini-sound":
            run_gemini_sound_e2e(base_url, args.token, call_generate=args.call_gemini_sound)
        elif server == "twitterapi":
            run_twitterapi_e2e(base_url, args.token)
        elif server == "huji-slurm":
            run_huji_slurm_e2e(base_url, args.token, logs_client=logs_client)
        else:
            run_generic_server_e2e(base_url, args.token, server)

    unified_client = run_unified_e2e(base_url, args.token, active_servers=active_servers)

    ops_client: Optional[McpStreamableClient] = None
    for group in active_groups:
        if group == "ops":
            ops_client = run_ops_group_e2e(base_url, args.token)
        else:
            run_generic_group_e2e(base_url, args.token, group)

    run_skills_e2e(
        base_url,
        args.token,
        active_servers=active_servers,
        active_groups=active_groups,
    )
    run_rest_e2e(
        base_url,
        args.token,
        oauth_password=args.oauth_password,
        active_servers=active_servers,
        logs_client=logs_client,
        skip_oauth=args.skip_oauth,
    )

    summaries = run_profiling(
        base_url,
        args.token,
        unified_client=unified_client,
        unified_has_uv_time=("uv-time" in active_servers),
        uv_client=uv_client,
        ops_client=ops_client,
        c7_client=c7_client,
        logs_client=logs_client,
        iterations=args.iterations,
        max_p95_health_ms=args.max_p95_health_ms,
        max_p95_uv_ms=args.max_p95_uv_ms,
    )

    if args.json_out:
        report = {
            "baseUrl": base_url,
            "servers": active_servers,
            "groups": active_groups,
            "iterations": args.iterations,
            "profiles": [
                {
                    "name": s.name,
                    "minMs": round(s.min_ms, 2),
                    "p50Ms": round(s.p50_ms, 2),
                    "avgMs": round(s.avg_ms, 2),
                    "p95Ms": round(s.p95_ms, 2),
                    "maxMs": round(s.max_ms, 2),
                    "samplesMs": [round(x, 2) for x in s.samples_ms],
                }
                for s in summaries
            ],
        }
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2)
        print(f"    Wrote JSON profile report to {args.json_out}")

    print("\nALL E2E & PROFILING CHECKS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
