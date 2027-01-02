# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "mcp>=2.0.0",
#   "asyncssh>=2.17.0",
# ]
# ///
"""MCPX stdio MCP server for submitting and monitoring Slurm jobs on HUJI phoenix.

Fits into MCPX as a long-lived stdio server launched by mcpx-gateway via
`uv run --script /servers/huji-slurm/server.py`. Maintains a two-hop asyncssh
connection (`bava.cs.huji.ac.il` OTP -> `phoenix-gw.cs.huji.ac.il` password),
pins host keys under `/var/lib/mcpx-ssh/known_hosts`, and logs to
`<MCPX_LOG_DIR>/servers/huji-slurm.log` plus stderr.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import secrets
import shlex
import sys
import time
from typing import Any
import warnings

warnings.filterwarnings("ignore", message=".*DSA is deprecated.*")

import asyncssh
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

SERVER_NAME = "huji-slurm"
DEFAULT_JUMP_HOST = "bava.cs.huji.ac.il"
DEFAULT_TARGET_HOST = "phoenix-gw.cs.huji.ac.il"
SSH_PORT = 22
DEFAULT_KNOWN_HOSTS_PATH = "/var/lib/mcpx-ssh/known_hosts"
JOB_ENV_REL_DIR = ".config/huji-slurm"
JOB_ENV_REL_PATH = f"{JOB_ENV_REL_DIR}/job.env"

CONNECT_TIMEOUT_SECONDS = 25.0
COMMAND_TIMEOUT_SECONDS = 60.0
KEEPALIVE_INTERVAL_SECONDS = 30
KEEPALIVE_COUNT_MAX = 3
MAX_READ_BYTES = 1024 * 1024
MAX_SCRIPT_BYTES = 256 * 1024
# ponytail: cap job.env at 64 KiB to protect the small $HOME quota; raise if larger env sets are needed.
MAX_JOB_ENV_BYTES = 64 * 1024
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3

NOT_CONNECTED_MESSAGE = "not connected: ask the user for a new OTP and call connect"

JOB_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
JOB_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SACCT_JOB_ID_RE = re.compile(r"^[0-9]+(?:_[0-9]+)?(?:\.[A-Za-z0-9_+]+)?$")
SCANCEL_JOB_ID_RE = re.compile(r"^[0-9]+(?:_[0-9]+)?$")
POSIX_SHELL_NAMES = frozenset({"sh", "bash", "dash", "zsh", "ksh", "ash"})

# Non-login `bash -s` skips tcsh login scripts on phoenix-gw; expose the phoenix Slurm tools directly.
REMOTE_ENV_BOOTSTRAP = (
    'export PATH="/vol/slurm/phoenix/bindir/bin:/usr/local/bin:$PATH"\n'
    'export SLURM_CONF="${SLURM_CONF:-/vol/slurm/phoenix/slurm.conf}"'
)

JOB_ENV_LOADER_SNIPPET = (
    "# mcpx: load job env if present\n"
    f'if [ -n "${{HOME:-}}" ] && [ -r "${{HOME}}/{JOB_ENV_REL_PATH}" ]; then\n'
    '  case "$-" in *x*) _mcpx_restore_x=1; { set +x; } 2>/dev/null ;; *) _mcpx_restore_x=0 ;; esac\n'
    '  case "$-" in *v*) _mcpx_restore_v=1; set +v ;; *) _mcpx_restore_v=0 ;; esac\n'
    f'  . "${{HOME}}/{JOB_ENV_REL_PATH}"\n'
    '  if [ "$_mcpx_restore_v" = 1 ]; then set -v; fi\n'
    '  if [ "$_mcpx_restore_x" = 1 ]; then set -x; fi\n'
    "  unset _mcpx_restore_x _mcpx_restore_v\n"
    "fi\n"
)

# Static single-quoted command safe under tcsh and bash; secret payload travels only via SSH stdin.
_WRITE_JOB_ENV_CMD = (
    "bash -c '"
    'umask 077 && '
    '[ -n "${HOME:-}" ] && '
    f'd="$HOME/{JOB_ENV_REL_DIR}" && '
    'mkdir -p -- "$d" && '
    'chmod 700 -- "$d" && '
    't="$(mktemp "$d/.job-env.XXXXXX")" && '
    f'if cat > "$t" && chmod 600 -- "$t" && mv -f -- "$t" "$HOME/{JOB_ENV_REL_PATH}"; then '
    ':; '
    'else '
    'rc=$?; rm -f -- "$t"; exit "$rc"; '
    'fi'
    "'"
)

_PROBE_JOB_ENV_SCRIPT = f"""
set -euo pipefail
ENV_FILE="$HOME/{JOB_ENV_REL_PATH}"
if [ -f "$ENV_FILE" ]; then
  printf 'PRESENT\\n'
  META="$(awk 'NR<=5 && sub(/^# set_at=/, "") {{ print; exit }}' < "$ENV_FILE" 2>/dev/null || true)"
  if [ -n "$META" ]; then
    printf 'SET_AT:%s\\n' "$META"
  else
    MTIME="$(stat -c '%Y' -- "$ENV_FILE" 2>/dev/null || true)"
    printf 'MTIME:%s\\n' "$MTIME"
  fi
  sed -n 's/^export \\([A-Za-z_][A-Za-z0-9_]*\\)=.*/\\1/p' < "$ENV_FILE" | LC_ALL=C sort -u
else
  printf 'ABSENT\\n'
fi
"""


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

    # Keep asyncssh quiet so SSH internals/auth traces cannot leak into logs.
    logging.getLogger("asyncssh").setLevel(logging.WARNING)
    return logger


logger = _configure_logging()
mcp = MCPServer(SERVER_NAME)


def _jump_host() -> str:
    return (os.environ.get("HUJI_JUMP_HOST") or "").strip() or DEFAULT_JUMP_HOST


def _target_host() -> str:
    return (os.environ.get("HUJI_TARGET_HOST") or "").strip() or DEFAULT_TARGET_HOST


def _parse_port_env(env_name: str, default: int) -> int:
    raw = (os.environ.get(env_name) or "").strip()
    if not raw:
        return default
    try:
        port = int(raw)
    except ValueError as exc:
        raise ToolError(f"{env_name} must be an integer port.") from exc
    if port < 1 or port > 65535:
        raise ToolError(f"{env_name} must be between 1 and 65535.")
    return port


def _jump_port() -> int:
    return _parse_port_env("HUJI_JUMP_PORT", SSH_PORT)


def _target_port() -> int:
    return _parse_port_env("HUJI_TARGET_PORT", SSH_PORT)


def _get_login() -> str:
    return (os.environ.get("HUJI_LOGIN") or "").strip()


def _get_password() -> str:
    return os.environ.get("HUJI_PASSWORD") or ""


def _get_work_dir() -> str:
    return (os.environ.get("HUJI_WORK_DIR") or "").strip().rstrip("/")


def _require_work_dir() -> str:
    work_dir = _get_work_dir()
    if not work_dir or not work_dir.startswith("/") or "\x00" in work_dir:
        raise ToolError(
            "HUJI_WORK_DIR is not configured as an absolute path. "
            "Set HUJI_WORK_DIR=/cs/labs/<supervisor>/<login> in the deploy environment and redeploy."
        )
    return work_dir


def _known_hosts_path() -> Path:
    raw = (os.environ.get("HUJI_KNOWN_HOSTS_PATH") or "").strip()
    return Path(raw or DEFAULT_KNOWN_HOSTS_PATH)


def _posix_single_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def _is_posix_shell_shebang(first_line: str) -> bool:
    stripped = first_line.strip()
    if not stripped.startswith("#!"):
        return False
    rest = stripped[2:].strip()
    if not rest:
        return False
    try:
        tokens = shlex.split(rest)
    except ValueError:
        tokens = rest.split()
    if not tokens:
        return False
    prog = Path(tokens[0]).name
    if prog == "env":
        idx = 1
        while idx < len(tokens):
            tok = tokens[idx]
            if tok in ("-S", "--split-string"):
                idx += 1
                continue
            if tok.startswith("-") or ("=" in tok and not tok.startswith("/")):
                idx += 1
                continue
            prog = Path(tok).name
            break
        else:
            return False
    return prog in POSIX_SHELL_NAMES


def _inject_job_env_loader(script: str, *, has_job_env: bool) -> str:
    lines = script.splitlines(keepends=True)
    if not lines:
        return script

    first_line = lines[0]
    if not _is_posix_shell_shebang(first_line):
        if first_line.lstrip().startswith("#!") and has_job_env:
            raise ToolError(
                "Job environment variables are set, but script uses a non-POSIX-shell shebang; "
                "use #!/bin/bash or #!/bin/sh."
            )
        return script

    insert_idx = 1
    while insert_idx < len(lines):
        stripped = lines[insert_idx].strip()
        if not stripped or stripped.startswith("#"):
            insert_idx += 1
            continue
        break

    prefix = "".join(lines[:insert_idx])
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    suffix = "".join(lines[insert_idx:])
    return f"{prefix}{JOB_ENV_LOADER_SNIPPET}{suffix}"


def _scrub_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    cleaned = text
    candidates: list[str] = []
    password = _get_password()
    if password:
        candidates.append(password)
        if password.strip():
            candidates.append(password.strip())
    for item in extra_secrets:
        if item:
            candidates.append(item)
            if item.strip():
                candidates.append(item.strip())

    for secret in sorted(set(candidates), key=len, reverse=True):
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def _load_known_hosts(path: Path, host: str, port: int) -> tuple[asyncssh.SSHKnownHosts, bool]:
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    kh = asyncssh.import_known_hosts(text)
    has_pinned = bool(kh.match(host, "", port)[0])
    return kh, has_pinned


def _pin_host_key(path: Path, host: str, port: int, key: asyncssh.SSHKey) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass

    host_token = host if port == 22 else f"[{host}]:{port}"
    pub = key.export_public_key("openssh").decode("ascii").strip()
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    prefix = "\n" if existing and not existing.endswith("\n") else ""
    with path.open("a", encoding="utf-8") as fh:
        fh.write(f"{prefix}{host_token} {pub}\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return key.get_fingerprint("sha256")


def _list_pinned_hosts(path: Path) -> list[str]:
    if not path.is_file():
        return []
    hosts: set[str] = set()
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        host_field = line.split(None, 1)[0]
        for token in host_field.split(","):
            cleaned = token.strip()
            if cleaned:
                hosts.add(cleaned)
    return sorted(hosts)


class _SingleAttemptSSHClient(asyncssh.SSHClient):
    """SSHClient that never sends more than one auth secret and supports TOFU pinning."""

    def __init__(
        self,
        *,
        stage: str,
        secret: str,
        known_hosts: asyncssh.SSHKnownHosts,
        known_hosts_path: Path,
        has_pinned_key: bool,
        on_lost: Callable[[str, Exception | None], None],
    ) -> None:
        self.stage = stage
        self._secret = secret
        self._known_hosts = known_hosts
        self._known_hosts_path = known_hosts_path
        self._has_pinned_key = has_pinned_key
        self._on_lost = on_lost
        self._secret_sent = False

        self.auth_banners: list[str] = []
        self.auth_methods_attempted: list[str] = []
        self.kbdint_challenges: list[dict[str, Any]] = []
        self.host_key_fingerprint: str | None = None
        self.host_key_pinned_now: bool = False
        self.host_key_error: str | None = None
        self.unexpected_prompt_count: int | None = None

    def auth_banner_received(self, msg: str, lang: str) -> None:
        cleaned = _scrub_secrets(msg.strip(), [self._secret])
        if cleaned:
            self.auth_banners.append(cleaned[:500])

    def validate_host_public_key(
        self,
        host: str,
        addr: str,
        port: int,
        key: asyncssh.SSHKey,
    ) -> bool:
        fp = key.get_fingerprint("sha256")
        already_pinned = self._has_pinned_key or bool(self._known_hosts.match(host, addr, port)[0])
        if already_pinned:
            self.host_key_error = f"Host key mismatch for {host}:{port} (presented {fp}); refusing connection"
            logger.error("%s", self.host_key_error)
            return False

        self.host_key_fingerprint = _pin_host_key(self._known_hosts_path, host, port, key)
        self.host_key_pinned_now = True
        logger.info("Pinned SSH host key for %s:%d (%s)", host, port, self.host_key_fingerprint)
        return True

    def kbdint_auth_requested(self) -> str | None:
        if self._secret_sent:
            return None
        if "keyboard-interactive" not in self.auth_methods_attempted:
            self.auth_methods_attempted.append("keyboard-interactive")
        return ""

    def kbdint_challenge_received(
        self,
        name: str,
        instructions: str,
        lang: str,
        prompts: Sequence[tuple[str, bool]],
    ) -> Sequence[str] | None:
        self.kbdint_challenges.append(
            {
                "name": name,
                "instructions": instructions,
                "prompts": [{"prompt": p, "echo": bool(echo)} for p, echo in prompts],
            }
        )
        if not prompts:
            # RFC 4256 allows empty informational challenges; keep secret unspent.
            return []
        if self._secret_sent:
            return None
        if len(prompts) != 1:
            self.unexpected_prompt_count = len(prompts)
            return None
        self._secret_sent = True
        return [self._secret]

    def password_auth_requested(self) -> str | None:
        if self._secret_sent:
            return None
        if "password" not in self.auth_methods_attempted:
            self.auth_methods_attempted.append("password")
        self._secret_sent = True
        return self._secret

    def password_change_requested(self, prompt: str, lang: str) -> Any:
        return NotImplemented

    def connection_lost(self, exc: Exception | None) -> None:
        self._on_lost(self.stage, exc)

    def summary(self) -> dict[str, Any]:
        return {
            "auth_methods_attempted": list(self.auth_methods_attempted),
            "kbdint_challenges": list(self.kbdint_challenges),
            "auth_banners": list(self.auth_banners),
            "host_key_fingerprint": self.host_key_fingerprint,
            "host_key_pinned_now": self.host_key_pinned_now,
            "unexpected_prompt_count": self.unexpected_prompt_count,
        }


class HujiClusterSession:
    """Manages the persistent two-hop SSH connection to phoenix-gw."""

    def __init__(self) -> None:
        self._bava_conn: asyncssh.SSHClientConnection | None = None
        self._phoenix_conn: asyncssh.SSHClientConnection | None = None
        self._connected_since: datetime | None = None
        self._last_disconnected_at: datetime | None = None
        self._last_error: str | None = None
        self._last_auth_details: dict[str, Any] | None = None
        self._last_command: dict[str, Any] | None = None
        self._generation: int = 0
        self._connecting: bool = False
        # Metadata only — values are never retained in memory after writing to the cluster.
        self._job_env_names: list[str] = []
        self._job_env_set_at: str | None = None
        self._job_env_set_generation: int | None = None

    @property
    def is_connected(self) -> bool:
        return (
            self._bava_conn is not None
            and self._phoenix_conn is not None
            and not self._bava_conn.is_closed()
            and not self._phoenix_conn.is_closed()
        )

    @property
    def job_env_names(self) -> list[str]:
        return list(self._job_env_names)

    def job_env_status(self) -> dict[str, Any]:
        return {
            "names": list(self._job_env_names),
            "count": len(self._job_env_names),
            "set_at": self._job_env_set_at,
            "set_in_current_connection": bool(
                self.is_connected
                and self._job_env_set_generation is not None
                and self._job_env_set_generation == self._generation
            ),
        }

    def record_job_env(self, names: Sequence[str], set_at_iso: str) -> None:
        self._job_env_names = list(names)
        self._job_env_set_at = set_at_iso
        self._job_env_set_generation = self._generation

    def _on_connection_lost(self, gen: int, stage: str, exc: Exception | None) -> None:
        if gen != self._generation or self._connected_since is None:
            return

        detail = _scrub_secrets(str(exc)) if exc else "connection closed"
        self._last_disconnected_at = datetime.now(timezone.utc)
        self._last_error = f"SSH connection lost at {stage}: {detail}"
        self._connected_since = None

        phoenix = self._phoenix_conn
        bava = self._bava_conn
        self._phoenix_conn = None
        self._bava_conn = None

        for conn in (phoenix, bava):
            if conn is not None and not conn.is_closed():
                conn.close()

        logger.warning("HUJI SSH disconnected (%s): %s", stage, detail)

    @staticmethod
    async def _close_conn(conn: asyncssh.SSHClientConnection | None) -> None:
        if conn is None:
            return
        if not conn.is_closed():
            conn.close()
        try:
            await asyncio.wait_for(conn.wait_closed(), timeout=5.0)
        except (asyncio.TimeoutError, OSError, asyncssh.Error):
            pass

    @staticmethod
    def _classify_failure(
        default_stage: str,
        client: _SingleAttemptSSHClient,
        exc: Exception,
    ) -> str:
        if client.host_key_error is not None or isinstance(exc, asyncssh.HostKeyNotVerifiable):
            return "host_key"
        if isinstance(exc, asyncssh.PermissionDenied) or client._secret_sent or client.auth_methods_attempted:
            return default_stage
        return "tcp"

    async def _probe_job_env(self) -> None:
        try:
            proc = await self.run_bash(
                _PROBE_JOB_ENV_SCRIPT,
                label="probe_job_env",
                timeout=COMMAND_TIMEOUT_SECONDS,
                record_last_command=False,
            )
        except Exception as exc:
            logger.warning("Failed probing remote job env on connect: %s", _scrub_secrets(str(exc)))
            return

        if proc.returncode != 0:
            logger.warning("Remote job env probe returned exit_code=%s", proc.returncode)
            return

        lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
        if not lines or lines[0] == "ABSENT":
            self._job_env_names = []
            self._job_env_set_at = None
            self._job_env_set_generation = None
            return
        if lines[0] != "PRESENT":
            logger.warning("Unexpected job env probe output header: %r", lines[0])
            return

        set_at: str | None = None
        names: list[str] = []
        for line in lines[1:]:
            if line.startswith("SET_AT:"):
                raw_ts = line[len("SET_AT:") :].strip()
                if raw_ts:
                    set_at = raw_ts
            elif line.startswith("MTIME:"):
                raw_epoch = line[len("MTIME:") :].strip()
                if raw_epoch.isdigit():
                    set_at = datetime.fromtimestamp(int(raw_epoch), tz=timezone.utc).isoformat()
            elif "\n" not in line and "\r" not in line and JOB_ENV_NAME_RE.fullmatch(line):
                names.append(line)

        self._job_env_names = names
        self._job_env_set_at = set_at
        self._job_env_set_generation = None

    async def connect(self, otp: str) -> dict[str, Any]:
        if self.is_connected:
            return {
                "connected": True,
                "status": "already_connected",
                "connected_since": self._connected_since.isoformat() if self._connected_since else None,
                "error": "Already connected to phoenix-gw; call disconnect first before reconnecting.",
            }
        if self._connecting:
            return {
                "connected": False,
                "status": "connecting",
                "error": "A connection attempt is already in progress.",
            }

        clean_otp = otp.strip()
        if not clean_otp:
            return {
                "connected": False,
                "status": "failed",
                "stage": "otp",
                "error": "OTP must be a non-empty code.",
            }

        login = _get_login()
        password = _get_password()
        if not login or not password:
            return {
                "connected": False,
                "status": "failed",
                "stage": "config",
                "error": "HUJI_LOGIN and HUJI_PASSWORD must be set in the deploy environment before calling connect.",
            }

        jump_host = _jump_host()
        jump_port = _jump_port()
        target_host = _target_host()
        target_port = _target_port()
        kh_path = _known_hosts_path()

        self._connecting = True
        self._generation += 1
        gen = self._generation

        bava_conn: asyncssh.SSHClientConnection | None = None
        phoenix_conn: asyncssh.SSHClientConnection | None = None

        try:
            bava_kh, bava_pinned = _load_known_hosts(kh_path, jump_host, jump_port)
            bava_client = _SingleAttemptSSHClient(
                stage="otp",
                secret=clean_otp,
                known_hosts=bava_kh,
                known_hosts_path=kh_path,
                has_pinned_key=bava_pinned,
                on_lost=lambda st, exc: self._on_connection_lost(gen, st, exc),
            )

            try:
                bava_conn = await asyncssh.connect(
                    jump_host,
                    port=jump_port,
                    username=login,
                    password=None,
                    client_keys=[],
                    agent_path=None,
                    gss_auth=False,
                    gss_kex=False,
                    preferred_auth=["keyboard-interactive", "password"],
                    known_hosts=bava_kh,
                    config=None,
                    connect_timeout=CONNECT_TIMEOUT_SECONDS,
                    login_timeout=CONNECT_TIMEOUT_SECONDS,
                    keepalive_interval=KEEPALIVE_INTERVAL_SECONDS,
                    keepalive_count_max=KEEPALIVE_COUNT_MAX,
                    client_factory=lambda: bava_client,
                )
            except Exception as exc:
                stage = self._classify_failure("otp", bava_client, exc)
                err_msg = bava_client.host_key_error or _scrub_secrets(
                    str(exc) or exc.__class__.__name__,
                    [clean_otp],
                )
                bava_summary = bava_client.summary()
                self._last_error = f"{stage}: {err_msg}"
                self._last_disconnected_at = datetime.now(timezone.utc)
                self._last_auth_details = {"stage": stage, "bava": bava_summary}
                logger.warning(
                    "HUJI connect failed at %s stage (%s): %s | auth=%s",
                    stage,
                    jump_host,
                    err_msg,
                    json.dumps(bava_summary, ensure_ascii=True),
                )
                return {
                    "connected": False,
                    "status": "failed",
                    "stage": stage,
                    "error": err_msg,
                    "auth_details": {"bava": bava_summary},
                }

            bava_key = bava_conn.get_server_host_key()
            if bava_key is not None and bava_client.host_key_fingerprint is None:
                bava_client.host_key_fingerprint = bava_key.get_fingerprint("sha256")
            bava_summary = bava_client.summary()

            phoenix_kh, phoenix_pinned = _load_known_hosts(kh_path, target_host, target_port)
            phoenix_client = _SingleAttemptSSHClient(
                stage="password",
                secret=password,
                known_hosts=phoenix_kh,
                known_hosts_path=kh_path,
                has_pinned_key=phoenix_pinned,
                on_lost=lambda st, exc: self._on_connection_lost(gen, st, exc),
            )

            try:
                phoenix_conn = await asyncssh.connect(
                    target_host,
                    port=target_port,
                    tunnel=bava_conn,
                    username=login,
                    password=None,
                    client_keys=[],
                    agent_path=None,
                    gss_auth=False,
                    gss_kex=False,
                    preferred_auth=["keyboard-interactive", "password"],
                    known_hosts=phoenix_kh,
                    config=None,
                    connect_timeout=CONNECT_TIMEOUT_SECONDS,
                    login_timeout=CONNECT_TIMEOUT_SECONDS,
                    keepalive_interval=KEEPALIVE_INTERVAL_SECONDS,
                    keepalive_count_max=KEEPALIVE_COUNT_MAX,
                    client_factory=lambda: phoenix_client,
                )
            except Exception as exc:
                await self._close_conn(bava_conn)
                stage = self._classify_failure("password", phoenix_client, exc)
                err_msg = phoenix_client.host_key_error or _scrub_secrets(
                    str(exc) or exc.__class__.__name__,
                    [clean_otp],
                )
                phoenix_summary = phoenix_client.summary()
                self._last_error = f"{stage}: {err_msg}"
                self._last_disconnected_at = datetime.now(timezone.utc)
                self._last_auth_details = {
                    "stage": stage,
                    "bava": bava_summary,
                    "phoenix_gw": phoenix_summary,
                }
                logger.warning(
                    "HUJI connect failed at %s stage (%s): %s | auth=%s",
                    stage,
                    target_host,
                    err_msg,
                    json.dumps(phoenix_summary, ensure_ascii=True),
                )
                return {
                    "connected": False,
                    "status": "failed",
                    "stage": stage,
                    "error": err_msg,
                    "auth_details": {
                        "bava": bava_summary,
                        "phoenix_gw": phoenix_summary,
                    },
                }

            phoenix_key = phoenix_conn.get_server_host_key()
            if phoenix_key is not None and phoenix_client.host_key_fingerprint is None:
                phoenix_client.host_key_fingerprint = phoenix_key.get_fingerprint("sha256")
            phoenix_summary = phoenix_client.summary()

            self._bava_conn = bava_conn
            self._phoenix_conn = phoenix_conn
            self._connected_since = datetime.now(timezone.utc)
            self._last_error = None
            self._last_auth_details = {
                "stage": "connected",
                "bava": bava_summary,
                "phoenix_gw": phoenix_summary,
            }
            await self._probe_job_env()

            logger.info(
                "Connected to %s via %s as %s (bava=%s, phoenix=%s)",
                target_host,
                jump_host,
                login,
                json.dumps(bava_summary, ensure_ascii=True),
                json.dumps(phoenix_summary, ensure_ascii=True),
            )
            return {
                "connected": True,
                "status": "connected",
                "connected_since": self._connected_since.isoformat(),
                "jump_host": jump_host,
                "target_host": target_host,
                "login": login,
                "work_dir_configured": bool(_get_work_dir()),
                "auth_details": {
                    "bava": bava_summary,
                    "phoenix_gw": phoenix_summary,
                },
            }
        finally:
            self._connecting = False

    async def disconnect(self) -> dict[str, Any]:
        was_connected = self.is_connected
        self._generation += 1
        phoenix = self._phoenix_conn
        bava = self._bava_conn
        self._phoenix_conn = None
        self._bava_conn = None
        if self._connected_since is not None:
            self._last_disconnected_at = datetime.now(timezone.utc)
        self._connected_since = None
        self._last_error = None

        await self._close_conn(phoenix)
        await self._close_conn(bava)

        if was_connected:
            logger.info("Disconnected HUJI SSH session cleanly")

        return {
            "status": "down",
            "connected": False,
            "was_connected": was_connected,
            "message": "Disconnected from phoenix-gw." if was_connected else "Already disconnected.",
        }

    def status(self) -> dict[str, Any]:
        up = self.is_connected
        uptime: float | None = None
        if up and self._connected_since is not None:
            uptime = round((datetime.now(timezone.utc) - self._connected_since).total_seconds(), 1)
        kh_path = _known_hosts_path()
        return {
            "status": "up" if up else "down",
            "connected": up,
            "connected_since": self._connected_since.isoformat() if up and self._connected_since else None,
            "uptime_seconds": uptime,
            "last_disconnected_at": (
                self._last_disconnected_at.isoformat() if self._last_disconnected_at else None
            ),
            "last_error": self._last_error,
            "jump_host": _jump_host(),
            "target_host": _target_host(),
            "login_configured": bool(_get_login()),
            "password_configured": bool(_get_password()),
            "work_dir": _get_work_dir() or None,
            "known_hosts_path": str(kh_path),
            "pinned_hosts": _list_pinned_hosts(kh_path),
            "last_auth_details": self._last_auth_details,
            "last_command": self._last_command,
            "job_env": self.job_env_status(),
        }

    async def _run_remote(
        self,
        command: str,
        stdin_data: str | bytes,
        *,
        label: str = "command",
        timeout: float = COMMAND_TIMEOUT_SECONDS,
        binary: bool = False,
        extra_secrets: Iterable[str] = (),
        record_last_command: bool = True,
    ) -> asyncssh.SSHCompletedProcess[Any]:
        if not self.is_connected or self._phoenix_conn is None:
            raise ToolError(NOT_CONNECTED_MESSAGE)

        started = time.perf_counter()

        def _record_failure() -> float:
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)
            if record_last_command:
                self._last_command = {
                    "label": label,
                    "exit_code": None,
                    "elapsed_ms": elapsed_ms,
                    "at": datetime.now(timezone.utc).isoformat(),
                }
            return elapsed_ms

        try:
            proc = await self._phoenix_conn.run(
                command,
                input=stdin_data,
                check=False,
                timeout=timeout,
                encoding=None if binary else "utf-8",
                errors=None if binary else "replace",
            )
        except (asyncssh.ConnectionLost, asyncssh.DisconnectError, asyncssh.ChannelOpenError) as exc:
            _record_failure()
            self._on_connection_lost(self._generation, "command", exc)
            raise ToolError(NOT_CONNECTED_MESSAGE) from None
        except (asyncio.TimeoutError, asyncssh.TimeoutError):
            _record_failure()
            logger.warning("Remote %s timed out after %.0fs", label, timeout)
            raise ToolError(f"Remote command timed out after {timeout:.0f}s.") from None
        except asyncssh.Error as exc:
            _record_failure()
            err_text = _scrub_secrets(str(exc), extra_secrets)
            logger.warning("Remote %s SSH error: %s", label, err_text)
            raise ToolError(f"SSH error: {err_text}") from None

        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)
        if record_last_command:
            self._last_command = {
                "label": label,
                "exit_code": proc.returncode,
                "elapsed_ms": elapsed_ms,
                "at": datetime.now(timezone.utc).isoformat(),
            }
        if proc.returncode == 0:
            logger.info("Remote %s exit_code=%s elapsed_ms=%.1f", label, proc.returncode, elapsed_ms)
        else:
            raw_err = proc.stderr or (b"" if binary else "")
            err_str = raw_err.decode("utf-8", errors="replace") if isinstance(raw_err, bytes) else raw_err
            snippet = _scrub_secrets(" ".join(err_str.split()), extra_secrets)[:200]
            logger.warning(
                "Remote %s exit_code=%s elapsed_ms=%.1f stderr=%s",
                label,
                proc.returncode,
                elapsed_ms,
                snippet or "<empty>",
            )
        return proc

    async def run_bash(
        self,
        script: str,
        *,
        label: str = "command",
        timeout: float = COMMAND_TIMEOUT_SECONDS,
        binary: bool = False,
        record_last_command: bool = True,
    ) -> asyncssh.SSHCompletedProcess[Any]:
        payload = REMOTE_ENV_BOOTSTRAP + "\n" + script
        stdin_data: str | bytes = payload.encode("utf-8") if binary else payload
        return await self._run_remote(
            "bash -s",
            stdin_data,
            label=label,
            timeout=timeout,
            binary=binary,
            record_last_command=record_last_command,
        )

    async def run_command_with_stdin(
        self,
        command: str,
        stdin_data: str,
        *,
        label: str = "command",
        timeout: float = COMMAND_TIMEOUT_SECONDS,
        extra_secrets: Iterable[str] = (),
    ) -> asyncssh.SSHCompletedProcess[str]:
        return await self._run_remote(
            command,
            stdin_data,
            label=label,
            timeout=timeout,
            binary=False,
            extra_secrets=extra_secrets,
            record_last_command=True,
        )


_session = HujiClusterSession()


def _parse_job_ids(job_ids: list[str] | str) -> list[str]:
    if isinstance(job_ids, str):
        raw_items = re.split(r"[\s,]+", job_ids.strip())
    elif isinstance(job_ids, list):
        raw_items = [str(item).strip() for item in job_ids]
    else:
        raise ToolError("job_ids must be a list of strings or a comma-separated string.")

    cleaned = [item for item in raw_items if item]
    if not cleaned:
        raise ToolError("Provide at least one Slurm job ID.")
    for item in cleaned:
        if not SACCT_JOB_ID_RE.fullmatch(item):
            raise ToolError(f"Invalid Slurm job ID {item!r}.")
    return cleaned


def _parse_sacct_output(stdout: str) -> list[dict[str, str]]:
    lines = [line.rstrip("\r\n") for line in stdout.splitlines() if line.strip()]
    if not lines:
        return []

    expected_keys = ["job_id", "job_name", "state", "elapsed", "exit_code", "reason"]
    header_parts = [part.strip().lower() for part in lines[0].split("|")]
    data_lines = lines
    header_map = {
        "jobid": "job_id",
        "jobname": "job_name",
        "state": "state",
        "elapsed": "elapsed",
        "exitcode": "exit_code",
        "reason": "reason",
    }
    if header_parts and header_parts[0] == "jobid":
        mapped = [header_map.get(col, col) for col in header_parts if col]
        if mapped:
            expected_keys = mapped
        data_lines = lines[1:]

    rows: list[dict[str, str]] = []
    for line in data_lines:
        raw_line = line[:-1] if line.endswith("|") and line.count("|") >= len(expected_keys) else line
        parts = raw_line.split("|", len(expected_keys) - 1)
        while len(parts) < len(expected_keys):
            parts.append("")
        rows.append({key: parts[idx].strip() for idx, key in enumerate(expected_keys)})
    return rows


def _parse_squeue_output(stdout: str) -> list[dict[str, str]]:
    lines = [line.rstrip("\r\n") for line in stdout.splitlines() if line.strip()]
    if not lines:
        return []

    keys = [
        "job_id",
        "partition",
        "job_name",
        "state",
        "elapsed",
        "time_limit",
        "nodes",
        "nodelist_or_reason",
    ]
    start_idx = 1 if lines[0].upper().startswith("JOBID|") else 0
    rows: list[dict[str, str]] = []
    for line in lines[start_idx:]:
        parts = line.split("|", len(keys) - 1)
        while len(parts) < len(keys):
            parts.append("")
        rows.append({key: parts[idx].strip() for idx, key in enumerate(keys)})
    return rows


def _parse_sectioned_output(stdout: str, delim: str, expected_labels: Sequence[str]) -> dict[str, dict[str, Any]]:
    sections: dict[str, dict[str, Any]] = {
        label: {"exit_code": -1, "output": ""} for label in expected_labels
    }
    marker_prefix = f"{delim}:"
    current_label: str | None = None
    current_rc = 0
    buf: list[str] = []

    def _flush() -> None:
        if current_label is not None and current_label in sections:
            sections[current_label] = {
                "exit_code": current_rc,
                "output": "\n".join(buf).strip(),
            }

    for line in stdout.splitlines():
        if line.startswith(marker_prefix):
            _flush()
            rest = line[len(marker_prefix) :]
            parts = rest.split(":", 1)
            current_label = parts[0]
            try:
                current_rc = int(parts[1]) if len(parts) > 1 else 0
            except ValueError:
                current_rc = -1
            buf = []
        elif current_label is not None:
            buf.append(line)

    _flush()
    return sections


@mcp.tool()
async def connect(otp: str) -> dict[str, Any]:
    """Open a single two-hop SSH session to HUJI phoenix-gw using a fresh 6-digit OTP.

    Never retries on failure. Refuses if a connection is already open.

    Args:
        otp: One-time password code for bava.cs.huji.ac.il.
    """
    return await _session.connect(otp)


@mcp.tool()
async def connection_status() -> dict[str, Any]:
    """Check whether the HUJI Slurm SSH connection is up or down, since when, last error, and job_env metadata.

    Never returns job environment variable values.
    """
    return _session.status()


@mcp.tool()
async def disconnect() -> dict[str, Any]:
    """Close the active HUJI Slurm SSH connection."""
    return await _session.disconnect()


@mcp.tool()
async def set_job_env(env: dict[str, str]) -> dict[str, Any]:
    """Replace the cluster-side environment variables loaded by submitted Slurm jobs.

    Requires an open SSH connection. Atomically replaces the entire variable set in
    `$HOME/.config/huji-slurm/job.env` (dir mode `0700`, file mode `0600`) via SSH stdin
    so values never appear on command lines, in `$HUJI_WORK_DIR`, or in MCPX logs.
    Pass an empty dict (`{}`) to clear all variables. Variables remain on the cluster
    after `disconnect`.

    Args:
        env: Mapping of shell variable names (`^[A-Za-z_][A-Za-z0-9_]*$`) to single-line
            values without newlines or NUL bytes.

    Returns:
        Metadata only: `names` (sorted list), `count`, `set_at` (UTC ISO-8601), and
        `set_in_current_connection`. Never returns values.
    """
    if not _session.is_connected:
        raise ToolError(NOT_CONNECTED_MESSAGE)

    if not isinstance(env, dict):
        raise ToolError("env must be a dictionary of {name: value} strings.")

    secret_values = [val for val in env.values() if isinstance(val, str) and val]
    try:
        for name, value in env.items():
            if (
                not isinstance(name, str)
                or "\n" in name
                or "\r" in name
                or "\x00" in name
                or not JOB_ENV_NAME_RE.fullmatch(name)
            ):
                logger.warning("Rejected invalid job env variable name: %r", name)
                raise ToolError(
                    f"Invalid job environment variable name {name!r}: must match ^[A-Za-z_][A-Za-z0-9_]*$."
                )
            if not isinstance(value, str):
                logger.warning("Rejected non-string job env value for variable %s", name)
                raise ToolError(f"Invalid value for job environment variable {name!r}: expected string.")
            if "\n" in value or "\r" in value or "\x00" in value:
                logger.warning("Rejected invalid characters in job env variable %s", name)
                raise ToolError(
                    f"Invalid value for job environment variable {name!r}: "
                    "newlines and NUL bytes are not allowed."
                )

        names = sorted(env.keys())
        set_at_iso = datetime.now(timezone.utc).isoformat()
        lines = [
            "# Managed by mcpx huji-slurm set_job_env",
            f"# set_at={set_at_iso}",
        ]
        for name in names:
            lines.append(f"export {name}={_posix_single_quote(env[name])}")
        lines.append(":")
        file_content = "\n".join(lines) + "\n"

        encoded_bytes = file_content.encode("utf-8")
        if len(encoded_bytes) > MAX_JOB_ENV_BYTES:
            logger.warning(
                "Rejected job env update exceeding size limit (%d > %d bytes, count=%d)",
                len(encoded_bytes),
                MAX_JOB_ENV_BYTES,
                len(names),
            )
            raise ToolError(f"Job environment exceeds maximum size of {MAX_JOB_ENV_BYTES} bytes.")

        proc = await _session.run_command_with_stdin(
            _WRITE_JOB_ENV_CMD,
            file_content,
            label="set_job_env",
            timeout=COMMAND_TIMEOUT_SECONDS,
            extra_secrets=secret_values,
        )
        if proc.returncode != 0:
            stderr = _scrub_secrets((proc.stderr or "").strip(), secret_values)
            stdout = _scrub_secrets((proc.stdout or "").strip(), secret_values)
            detail = stderr or stdout or f"exit status {proc.returncode}"
            raise ToolError(f"Failed writing job environment: {detail}")
    except ToolError:
        raise
    except Exception as exc:
        err_text = _scrub_secrets(str(exc) or exc.__class__.__name__, secret_values)
        logger.warning("set_job_env failed: %s", err_text)
        raise ToolError(f"Failed writing job environment: {err_text}") from None

    _session.record_job_env(names, set_at_iso)
    masked = ", ".join(f"{name}=[REDACTED]" for name in names) if names else "(cleared)"
    logger.info("Tool set_job_env updated job env (count=%d): %s", len(names), masked)
    return _session.job_env_status()


@mcp.tool()
async def submit_job(script: str, name: str) -> dict[str, Any]:
    """Write an sbatch script under $HUJI_WORK_DIR/jobs/ and submit it with `sbatch --parsable`.

    For POSIX shell scripts (`#!/bin/bash`, `#!/bin/sh`, etc.), automatically inserts a
    guarded loader after leading `#SBATCH` directives and comments to source
    `$HOME/.config/huji-slurm/job.env` at job start without placing secret values into the
    script file. Includes `job_env` metadata in the returned payload.

    Args:
        script: Full sbatch bash script contents (starting with `#!/bin/bash`).
        name: Job filename prefix (`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`).
    """
    if not _session.is_connected:
        raise ToolError(NOT_CONNECTED_MESSAGE)

    clean_name = name.strip()
    if not JOB_NAME_RE.fullmatch(clean_name):
        raise ToolError(
            f"Invalid job name {name!r}. Must match {JOB_NAME_RE.pattern}."
        )

    if not script or not script.strip():
        raise ToolError("script must be a non-empty sbatch script.")

    work_dir = _require_work_dir()
    normalized = script.replace("\r\n", "\n")
    if not normalized.endswith("\n"):
        normalized += "\n"
    raw_bytes = normalized.encode("utf-8")
    if len(raw_bytes) > MAX_SCRIPT_BYTES:
        raise ToolError(f"script exceeds maximum size of {MAX_SCRIPT_BYTES} bytes.")

    effective_script = _inject_job_env_loader(
        normalized,
        has_job_env=bool(_session.job_env_names),
    )
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")[:-3]
    script_path = f"{work_dir}/jobs/{clean_name}-{stamp}.sbatch"
    b64_script = base64.b64encode(effective_script.encode("utf-8")).decode("ascii")

    remote_script = f"""
set -euo pipefail
WORK_DIR={shlex.quote(work_dir)}
SCRIPT_PATH={shlex.quote(script_path)}
mkdir -p -- "$WORK_DIR/jobs" "$WORK_DIR/logs"
printf '%s' {shlex.quote(b64_script)} | base64 -d > "$SCRIPT_PATH"
chmod 600 "$SCRIPT_PATH"
sbatch --parsable -- "$SCRIPT_PATH"
"""
    proc = await _session.run_bash(remote_script, label="submit_job", timeout=COMMAND_TIMEOUT_SECONDS)
    stdout = _scrub_secrets(proc.stdout or "").strip()
    stderr = _scrub_secrets(proc.stderr or "").strip()
    if proc.returncode != 0:
        detail = stderr or stdout or f"exit status {proc.returncode}"
        raise ToolError(f"sbatch failed: {detail}")

    last_line = next((ln.strip() for ln in reversed(stdout.splitlines()) if ln.strip()), "")
    if not last_line:
        raise ToolError(f"sbatch returned empty output (stderr: {stderr})")
    job_id, _, cluster = last_line.partition(";")
    job_id = job_id.strip()
    if not job_id:
        raise ToolError(f"Could not parse job id from sbatch output: {last_line!r}")

    logger.info("Submitted Slurm job id=%s name=%s script=%s", job_id, clean_name, script_path)
    result: dict[str, Any] = {
        "job_id": job_id,
        "name": clean_name,
        "script_path": script_path,
        "raw_output": stdout,
        "job_env": _session.job_env_status(),
    }
    if cluster.strip():
        result["cluster"] = cluster.strip()
    return result


@mcp.tool()
async def job_status(job_ids: list[str] | str) -> dict[str, Any]:
    """Query Slurm job accounting state via one `sacct -X -P` call.

    Args:
        job_ids: One or more Slurm job IDs (list of strings or comma/whitespace-separated string).
    """
    if not _session.is_connected:
        raise ToolError(NOT_CONNECTED_MESSAGE)

    ids = _parse_job_ids(job_ids)
    csv_ids = ",".join(ids)
    remote_script = f"""
set -euo pipefail
sacct -j {shlex.quote(csv_ids)} -X -P --format=JobID,JobName,State,Elapsed,ExitCode,Reason
"""
    proc = await _session.run_bash(remote_script, label="job_status", timeout=COMMAND_TIMEOUT_SECONDS)
    stdout = _scrub_secrets(proc.stdout or "")
    stderr = _scrub_secrets(proc.stderr or "").strip()
    if proc.returncode != 0:
        detail = stderr or stdout.strip() or f"exit status {proc.returncode}"
        raise ToolError(f"sacct failed: {detail}")

    rows = _parse_sacct_output(stdout)
    return {
        "job_ids": ids,
        "count": len(rows),
        "jobs": rows,
        "stderr": stderr,
    }


@mcp.tool()
async def list_jobs() -> dict[str, Any]:
    """List the current user's active/pending Slurm jobs via `squeue -u $USER`."""
    if not _session.is_connected:
        raise ToolError(NOT_CONNECTED_MESSAGE)

    remote_script = r"""
set -euo pipefail
squeue -u "$USER" -o '%i|%P|%j|%T|%M|%l|%D|%R'
"""
    proc = await _session.run_bash(remote_script, label="list_jobs", timeout=COMMAND_TIMEOUT_SECONDS)
    stdout = _scrub_secrets(proc.stdout or "")
    stderr = _scrub_secrets(proc.stderr or "").strip()
    if proc.returncode != 0:
        detail = stderr or stdout.strip() or f"exit status {proc.returncode}"
        raise ToolError(f"squeue failed: {detail}")

    rows = _parse_squeue_output(stdout)
    return {
        "count": len(rows),
        "jobs": rows,
        "raw": stdout.strip(),
        "stderr": stderr,
    }


@mcp.tool()
async def cancel_job(job_id: str) -> dict[str, Any]:
    """Cancel a Slurm job via `scancel`.

    Args:
        job_id: Numeric Slurm job ID (or array job ID such as `12345_0`).
    """
    if not _session.is_connected:
        raise ToolError(NOT_CONNECTED_MESSAGE)

    cleaned = job_id.strip()
    if not SCANCEL_JOB_ID_RE.fullmatch(cleaned):
        raise ToolError(f"Invalid Slurm job ID {job_id!r}.")

    remote_script = f"""
set -euo pipefail
scancel -- {shlex.quote(cleaned)}
"""
    proc = await _session.run_bash(remote_script, label="cancel_job", timeout=COMMAND_TIMEOUT_SECONDS)
    stdout = _scrub_secrets(proc.stdout or "").strip()
    stderr = _scrub_secrets(proc.stderr or "").strip()
    if proc.returncode != 0:
        detail = stderr or stdout or f"exit status {proc.returncode}"
        raise ToolError(f"scancel failed for job {cleaned}: {detail}")

    logger.info("Cancelled Slurm job id=%s", cleaned)
    return {
        "cancelled": True,
        "job_id": cleaned,
        "stdout": stdout,
        "stderr": stderr,
    }


@mcp.tool()
async def read_file(
    path: str,
    tail_lines: int | None = None,
    max_bytes: int = MAX_READ_BYTES,
) -> dict[str, Any]:
    """Read a log or result file strictly confined inside `$HUJI_WORK_DIR`.

    Args:
        path: Absolute path inside `$HUJI_WORK_DIR`, or path relative to `$HUJI_WORK_DIR`.
        tail_lines: Optional number of trailing lines to read (clamped by `max_bytes`).
        max_bytes: Maximum bytes to return (1..1048576, default 1048576).
    """
    if not _session.is_connected:
        raise ToolError(NOT_CONNECTED_MESSAGE)

    work_dir = _require_work_dir()
    cleaned_path = path.strip()
    if not cleaned_path or "\x00" in cleaned_path:
        raise ToolError("path must be a non-empty file path without NUL bytes.")
    if tail_lines is not None and tail_lines < 1:
        raise ToolError("tail_lines must be >= 1 when provided.")
    if max_bytes < 1 or max_bytes > MAX_READ_BYTES:
        raise ToolError(f"max_bytes must be between 1 and {MAX_READ_BYTES}.")

    candidate = cleaned_path if cleaned_path.startswith("/") else f"{work_dir}/{cleaned_path}"
    tail_arg = str(tail_lines) if tail_lines is not None else "0"

    remote_script = f"""
set -euo pipefail
WORK_DIR={shlex.quote(work_dir)}
CANDIDATE={shlex.quote(candidate)}
TAIL_LINES={shlex.quote(tail_arg)}
MAX_BYTES={max_bytes}

REAL_WORK="$(realpath -e -- "$WORK_DIR" 2>/dev/null)" || exit 41
if REAL_TARGET="$(realpath -e -- "$CANDIDATE" 2>/dev/null)"; then
  case "$REAL_TARGET" in
    "$REAL_WORK"/*) ;;
    "$REAL_WORK") exit 43 ;;
    *) exit 42 ;;
  esac
  [ -f "$REAL_TARGET" ] || exit 43
else
  MAYBE_TARGET="$(realpath -m -- "$CANDIDATE" 2>/dev/null || true)"
  if [ -n "$MAYBE_TARGET" ]; then
    case "$MAYBE_TARGET" in
      "$REAL_WORK"/*|"$REAL_WORK") exit 44 ;;
      *) exit 42 ;;
    esac
  fi
  exit 44
fi

SIZE="$(wc -c < "$REAL_TARGET" | tr -d '[:space:]')"
printf '%s\\n%s\\n' "$REAL_TARGET" "$SIZE"
if [ "$TAIL_LINES" -gt 0 ]; then
  tail -n "$TAIL_LINES" -- "$REAL_TARGET" | tail -c "$((MAX_BYTES + 1))"
else
  head -c "$((MAX_BYTES + 1))" -- "$REAL_TARGET"
fi
"""
    proc = await _session.run_bash(
        remote_script,
        label="read_file",
        timeout=COMMAND_TIMEOUT_SECONDS,
        binary=True,
    )
    if proc.returncode == 41:
        raise ToolError(f"Configured HUJI_WORK_DIR does not exist on cluster: {work_dir}")
    if proc.returncode == 42:
        raise ToolError(f"Path escapes HUJI_WORK_DIR ({work_dir}); access denied.")
    if proc.returncode == 43:
        raise ToolError(f"Target path is not a regular file: {cleaned_path}")
    if proc.returncode == 44:
        raise ToolError(f"File not found inside HUJI_WORK_DIR: {cleaned_path}")
    if proc.returncode != 0:
        err_text = _scrub_secrets((proc.stderr or b"").decode("utf-8", errors="replace")).strip()
        raise ToolError(f"Failed reading file {cleaned_path}: {err_text or f'exit status {proc.returncode}'}")

    raw_out: bytes = proc.stdout or b""
    first_nl = raw_out.find(b"\n")
    second_nl = raw_out.find(b"\n", first_nl + 1) if first_nl != -1 else -1
    if first_nl == -1 or second_nl == -1:
        raise ToolError("Unexpected response header while reading remote file.")

    resolved_path = raw_out[:first_nl].decode("utf-8", errors="replace")
    size_text = raw_out[first_nl + 1 : second_nl].decode("ascii", errors="replace").strip()
    total_size = int(size_text) if size_text.isdigit() else 0
    payload = raw_out[second_nl + 1 :]

    truncated = len(payload) > max_bytes
    if truncated:
        payload = payload[-max_bytes:] if tail_lines is not None else payload[:max_bytes]

    content = _scrub_secrets(payload.decode("utf-8", errors="replace"))
    return {
        "path": resolved_path,
        "size_bytes": total_size,
        "bytes_returned": len(payload),
        "truncated": truncated,
        "tail_lines": tail_lines,
        "content": content,
    }


@mcp.tool()
async def cluster_info() -> dict[str, Any]:
    """Run `slimits`, `nquota`, and `sinfo -o '%P %l %G'` on phoenix-gw."""
    if not _session.is_connected:
        raise ToolError(NOT_CONNECTED_MESSAGE)

    delim = f"__MCPX_INFO_{secrets.token_hex(12)}__"
    remote_script = f"""
set -euo pipefail
DELIM={shlex.quote(delim)}
run_section() {{
  local label="$1"
  shift
  local out=""
  local rc=0
  set +e
  out="$("$@" 2>&1)"
  rc=$?
  set -e
  printf '%s:%s:%d\\n%s\\n' "$DELIM" "$label" "$rc" "$out"
}}
run_section slimits slimits
run_section nquota nquota
run_section sinfo sinfo -o '%P %l %G'
"""
    proc = await _session.run_bash(remote_script, label="cluster_info", timeout=COMMAND_TIMEOUT_SECONDS)
    stdout = _scrub_secrets(proc.stdout or "")
    stderr = _scrub_secrets(proc.stderr or "").strip()
    if proc.returncode != 0 and delim not in stdout:
        detail = stderr or stdout.strip() or f"exit status {proc.returncode}"
        raise ToolError(f"cluster_info failed: {detail}")

    sections = _parse_sectioned_output(stdout, delim, ("slimits", "nquota", "sinfo"))
    return {
        "slimits": sections["slimits"],
        "nquota": sections["nquota"],
        "sinfo": sections["sinfo"],
    }


if __name__ == "__main__":
    logger.info(
        "Starting %s MCP server (jump=%s, target=%s)",
        SERVER_NAME,
        _jump_host(),
        _target_host(),
    )
    mcp.run(transport="stdio")
