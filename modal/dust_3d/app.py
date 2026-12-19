"""Modal cloud app for Sandflow Dust 3D generation and sandboxed Sand3D execution.

Fits into MCPX as a standalone serverless Modal deployment (`app = "dust-3d"`) with:
- `sync_weights`: CPU-only Hugging Face weight loader (`HF_TOKEN` attached ONLY here)
- `DustModel`: scale-to-zero vLLM GPU inference (`L40S` default, offline, zero secrets)
- `mcp_endpoint`: CPU-only stateless Streamable HTTP MCP server (Modal Proxy Auth)
- `files_endpoint`: CPU-only HMAC-signed expiring artifact download server
- `cleanup_outputs`: daily scheduled retention cleaner for `dust-3d-outputs`
"""

from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import re
import sys
import time
import uuid
from typing import Any

# Allow local `modal deploy modal/dust_3d/app.py` to import sibling `dust_3d` modules.
_MODAL_ROOT = str(Path(__file__).resolve().parent.parent)
if _MODAL_ROOT not in sys.path:
    sys.path.insert(0, _MODAL_ROOT)

import modal

APP_NAME = os.environ.get("DUST_APP_NAME", "dust-3d").strip() or "dust-3d"
DEFAULT_MODEL_ID = os.environ.get("DUST_MODEL_ID", "Sandflow/dust-research-v1-9b").strip()
DEFAULT_GPU = os.environ.get("DUST_GPU", "L40S").strip()
DEFAULT_RETENTION_DAYS = int(os.environ.get("OUTPUT_RETENTION_DAYS", "3"))
DEFAULT_DOWNLOAD_TTL_S = int(os.environ.get("DOWNLOAD_URL_TTL_S", "86400"))

WEIGHTS_MOUNT = Path("/weights")
OUTPUTS_MOUNT = Path("/outputs")
SENTINEL_NAME = ".download_complete.json"
MAX_MODEL_LEN = 16384
MAX_OUTPUT_TOKENS = 15000
MAX_ARTIFACT_BYTES = 100 * 1024 * 1024  # 100 MiB safety cap reading sandbox output
RETRY_SCHEDULE: tuple[tuple[float, int], ...] = ((0.0, 42), (0.3, 137), (0.5, 997))
VALID_EXPORT_FORMATS: tuple[str, ...] = ("glb", "obj", "stl", "usda")
VALID_RUN_FORMS: tuple[str, ...] = ("auto", "parts", "flat")
VALID_GEN_FORMS: tuple[str, ...] = ("parts", "flat")

_EXECUTE_DIR = Path(__file__).resolve().parent / "execute"
SANDBOX_IMAGE_NAME = os.environ.get("DUST_SANDBOX_IMAGE_NAME", f"{APP_NAME}-sandbox").strip() or f"{APP_NAME}-sandbox"

app = modal.App(APP_NAME)

weights_vol = modal.Volume.from_name("dust-3d-weights", create_if_missing=True, version=2)
outputs_vol = modal.Volume.from_name("dust-3d-outputs", create_if_missing=True, version=2)

# Least-privilege secret scoping:
# - hf-token is attached ONLY to `sync_weights`.
# - dust-3d-signing is attached ONLY to `mcp_endpoint` and `files_endpoint`.
# - DustModel and ephemeral Sand3D sandboxes receive NO secrets.
hf_secret = modal.Secret.from_name("hf-token")
signing_secret = modal.Secret.from_name("dust-3d-signing")

sync_image = (
    modal.Image.debian_slim(python_version="3.12")
    .uv_pip_install("huggingface-hub[hf_transfer]>=0.30.0")
    .env({"HF_HUB_ENABLE_HF_TRANSFER": "1"})
)

vllm_image = (
    modal.Image.from_registry("nvidia/cuda:12.8.1-devel-ubuntu22.04", add_python="3.12")
    .uv_pip_install(
        "vllm==0.35.0",
        "pillow>=11.0.0",
        "huggingface-hub>=0.30.0",
        "transformers>=4.51.0",
        "qwen-vl-utils>=0.0.10",
    )
    .run_commands(
        'python -c "'
        "from vllm.model_executor.models.registry import ModelRegistry; "
        "archs = ModelRegistry.get_supported_archs(); "
        "assert 'Qwen3_5ForConditionalGeneration' in archs, "
        "f'Missing Qwen3_5ForConditionalGeneration in {len(archs)} vLLM archs'; "
        "print('Verified Qwen3_5ForConditionalGeneration in vLLM')"
        '"'
    )
    .add_local_python_source("dust_3d")
)

def build_sandbox_image() -> modal.Image:
    """Build the CPU-only Python 3.13 Sand3D executor image (published at deploy time)."""
    return (
        modal.Image.debian_slim(python_version="3.13")
        .apt_install(
            "libgl1",
            "libxi6",
            "libxrender1",
            "libx11-6",
            "libxfixes3",
            "libxcursor1",
            "libxft2",
            "libxinerama1",
            "libxrandr2",
            "libxtst6",
            "libsm6",
            "libice6",
            "libfontconfig1",
            "libasound2",
            "libxkbcommon0",
            "libgomp1",
            "libglib2.0-0",
        )
        .uv_pip_install(
            "bpy==5.2.5",
            "sand3d==1.7.0",
            "trimesh==5.2.2",
        )
        .add_local_dir(str(_EXECUTE_DIR), "/opt/dust_execute", copy=True)
        .run_commands(
            'python -c "import bpy, sand3d, trimesh; '
            "print('bpy', bpy.app.version_string, 'sand3d', getattr(sand3d, '__version__', '?'), 'trimesh', trimesh.__version__)\""
        )
    )


sandbox_image = modal.Image.from_name(SANDBOX_IMAGE_NAME)

web_image = (
    modal.Image.debian_slim(python_version="3.12")
    .uv_pip_install(
        "mcp>=2.0.0",
        "starlette>=0.46.0",
        "httpx>=0.28.0",
        "pillow>=11.0.0",
    )
    .add_local_python_source("dust_3d")
)


def _model_subdir(model_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "--", model_id.strip())


def _extract_python_program(raw_text: str) -> str:
    """Strip any stray markdown code fences if a model sample wraps its output."""
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].lstrip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    return cleaned


@app.function(
    image=sync_image,
    cpu=2.0,
    memory=4096,
    timeout=1800,
    volumes={str(WEIGHTS_MOUNT): weights_vol},
    secrets=[hf_secret],
)
def sync_weights(model_id: str | None = None, force: bool = False) -> dict[str, Any]:
    """Download Dust weights into `dust-3d-weights` once; skip on sentinel cache hit."""
    from huggingface_hub import snapshot_download

    target_model = (model_id or DEFAULT_MODEL_ID).strip()
    if not target_model:
        raise ValueError("model_id must be non-empty")

    weights_vol.reload()
    model_dir = WEIGHTS_MOUNT / _model_subdir(target_model)
    sentinel_path = model_dir / SENTINEL_NAME

    if not force and sentinel_path.is_file():
        meta = json.loads(sentinel_path.read_text(encoding="utf-8"))
        if meta.get("model_id") == target_model and (model_dir / "config.json").is_file():
            return {
                "status": "cached",
                "downloaded": False,
                "model_id": target_model,
                "path": str(model_dir),
                "bytes": meta.get("bytes"),
                "synced_at": meta.get("synced_at"),
            }

    model_dir.mkdir(parents=True, exist_ok=True)
    token = (os.environ.get("HF_TOKEN") or "").strip() or None
    t0 = time.monotonic()
    snapshot_download(
        repo_id=target_model,
        local_dir=str(model_dir),
        token=token,
        ignore_patterns=["assets/*", "*.png", "*.webp", "*.jpg", "*.jpeg"],
    )
    elapsed_s = round(time.monotonic() - t0, 2)
    total_bytes = sum(p.stat().st_size for p in model_dir.rglob("*") if p.is_file())
    meta = {
        "model_id": target_model,
        "bytes": total_bytes,
        "synced_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "download_s": elapsed_s,
    }
    sentinel_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    weights_vol.commit()
    return {
        "status": "downloaded",
        "downloaded": True,
        "model_id": target_model,
        "path": str(model_dir),
        "bytes": total_bytes,
        "download_s": elapsed_s,
    }


@app.cls(
    image=vllm_image,
    gpu=DEFAULT_GPU,
    min_containers=0,
    max_containers=1,
    scaledown_window=60,
    timeout=600,
    startup_timeout=600,
    volumes={str(WEIGHTS_MOUNT): weights_vol.read_only()},
    secrets=[],
    env={
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "VLLM_NO_USAGE_STATS": "1",
        "DUST_MODEL_ID": DEFAULT_MODEL_ID,
    },
)
class DustModel:
    """Scale-to-zero offline vLLM inference server for Sandflow Dust models."""

    @modal.enter()
    def load_model(self) -> None:
        from vllm import LLM

        self.model_id = (os.environ.get("DUST_MODEL_ID") or DEFAULT_MODEL_ID).strip()
        model_dir = WEIGHTS_MOUNT / _model_subdir(self.model_id)
        sentinel_path = model_dir / SENTINEL_NAME
        if not sentinel_path.is_file() or not (model_dir / "config.json").is_file():
            raise RuntimeError(
                f"Model weights for '{self.model_id}' are not cached in dust-3d-weights at {model_dir}. "
                "Run `sync_weights` first."
            )

        t0 = time.monotonic()
        self.llm = LLM(
            model=str(model_dir),
            dtype="bfloat16",
            max_model_len=MAX_MODEL_LEN,
            limit_mm_per_prompt={"image": 4},
            enforce_eager=True,
            trust_remote_code=False,
        )
        self.load_s = round(time.monotonic() - t0, 2)
        print(f"[DustModel] Loaded {self.model_id} in {self.load_s}s (offline, bfloat16, eager)")

    @modal.method()
    def generate(
        self,
        prompt_text: str,
        image_pngs: list[bytes] | None = None,
        temperature: float = 0.0,
        max_tokens: int = MAX_OUTPUT_TOKENS,
        seed: int | None = None,
    ) -> dict[str, Any]:
        from PIL import Image
        from vllm import SamplingParams

        clamped_tokens = max(1, min(int(max_tokens), MAX_OUTPUT_TOKENS))
        sampling = SamplingParams(
            temperature=float(temperature),
            max_tokens=clamped_tokens,
            seed=seed,
        )

        request: dict[str, Any] = {"prompt": prompt_text}
        if image_pngs:
            pil_images = []
            for raw in image_pngs:
                with Image.open(io.BytesIO(raw)) as img:
                    pil_images.append(img.convert("RGB"))
            request["multi_modal_data"] = {"image": pil_images}

        t0 = time.monotonic()
        outputs = self.llm.generate(request, sampling)
        latency_s = round(time.monotonic() - t0, 2)
        first = outputs[0]
        choice = first.outputs[0]
        prompt_tokens = len(first.prompt_token_ids or ())
        completion_tokens = len(choice.token_ids or ())
        return {
            "program": choice.text,
            "finish_reason": choice.finish_reason,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "latency_s": latency_s,
            "model_load_s": self.load_s,
        }


def _execute_sand3d_sync(
    program: str,
    *,
    form: str = "auto",
    export_format: str = "glb",
    strict_booleans: bool = True,
    timeout_s: int = 120,
    memory_mb: int = 6144,
) -> dict[str, Any]:
    """Run an untrusted Sand3D program in an ephemeral networkless, secretless Modal Sandbox."""
    clamped_timeout = max(5, min(int(timeout_s), 300))
    clamped_memory = max(1024, min(int(memory_mb), 16384))
    fmt = (export_format or "glb").strip().lower()
    if fmt not in VALID_EXPORT_FORMATS:
        raise ValueError(f"export_format must be one of {VALID_EXPORT_FORMATS}, got {export_format!r}")
    if form not in VALID_RUN_FORMS:
        raise ValueError(f"form must be one of {VALID_RUN_FORMS}, got {form!r}")

    output_name = f"mesh.{fmt}"
    request_payload = {
        "form": form,
        "export": "materials",
        "export_format": fmt,
        "output": output_name,
        "soft": not bool(strict_booleans),
        "policy": True,
        "audit": True,
        "wait_stdin": False,
        "limits": {
            "cpu_s": clamped_timeout * 4 + 10,
            "memory_mb": clamped_memory,
            "file_mb": 256,
        },
    }

    sb = None
    t0 = time.monotonic()
    try:
        sb_app = modal.App.lookup(APP_NAME)
        sb = modal.Sandbox.create(
            "sleep",
            "infinity",
            app=sb_app,
            image=sandbox_image,
            block_network=True,
            secrets=[],
            cpu=4.0,
            memory=clamped_memory,
            timeout=clamped_timeout + 45,
        )
        sb.filesystem.make_directory("/tmp/work", create_parents=True)
        sb.filesystem.write_text(program, "/tmp/work/program.py")
        sb.filesystem.write_text(json.dumps(request_payload), "/tmp/work/request.json")

        proc = sb.exec(
            "python",
            "-I",
            "-B",
            "/opt/dust_execute/worker.py",
            "/tmp/work",
            timeout=clamped_timeout,
        )
        exit_code = proc.wait()
        stderr_tail = (proc.stderr.read() or "")[-2000:]
        stdout_tail = (proc.stdout.read() or "")[-2000:]

        try:
            raw_result = sb.filesystem.read_text("/tmp/work/result.json")
            row = json.loads(raw_result)
        except Exception:
            elapsed = round(time.monotonic() - t0, 2)
            return {
                "status": "error",
                "artifact_bytes": None,
                "export_format": fmt,
                "details": {
                    "exit_code": exit_code,
                    "sandbox_wall_s": elapsed,
                    "stdout_tail": stdout_tail,
                    "stderr_tail": stderr_tail,
                },
                "error": (
                    f"Sandbox worker terminated without result (exit_code={exit_code}, "
                    f"timeout_s={clamped_timeout}): {(stderr_tail or stdout_tail or 'no output').strip()[:500]}"
                ),
            }

        row["sandbox_wall_s"] = round(time.monotonic() - t0, 2)
        row["exit_code"] = exit_code

        if row.get("status") != "OK":
            return {
                "status": "error",
                "artifact_bytes": None,
                "export_format": fmt,
                "details": row,
                "error": row.get("error") or f"Execution failed with status={row.get('status')}",
            }

        artifact_path = f"/tmp/work/{output_name}"
        stat_info = sb.filesystem.stat(artifact_path)
        size = getattr(stat_info, "size", None)
        if size is not None and size > MAX_ARTIFACT_BYTES:
            return {
                "status": "error",
                "artifact_bytes": None,
                "export_format": fmt,
                "details": row,
                "error": f"Generated {fmt} artifact ({size} bytes) exceeds {MAX_ARTIFACT_BYTES} byte limit.",
            }
        artifact_bytes = sb.filesystem.read_bytes(artifact_path)
        if not artifact_bytes:
            return {
                "status": "error",
                "artifact_bytes": None,
                "export_format": fmt,
                "details": row,
                "error": f"Generated {fmt} artifact is empty.",
            }
        return {
            "status": "ok",
            "artifact_bytes": artifact_bytes,
            "export_format": fmt,
            "details": row,
            "error": None,
        }
    except Exception as exc:
        elapsed = round(time.monotonic() - t0, 2)
        return {
            "status": "error",
            "artifact_bytes": None,
            "export_format": fmt,
            "details": {"sandbox_wall_s": elapsed},
            "error": f"Sandbox execution failed ({type(exc).__name__}): {str(exc)[:500]}",
        }
    finally:
        if sb is not None:
            try:
                sb.terminate()
            except Exception:
                pass


def _store_and_sign_artifact(artifact_bytes: bytes, export_format: str) -> tuple[str, str]:
    from dust_3d.signing import sign_download_url

    filename = f"{uuid.uuid4().hex}.{export_format}"
    OUTPUTS_MOUNT.mkdir(parents=True, exist_ok=True)
    target = OUTPUTS_MOUNT / filename
    target.write_bytes(artifact_bytes)
    outputs_vol.commit()

    signing_key = (os.environ.get("DUST_SIGNING_SECRET") or "").strip()
    if not signing_key:
        raise RuntimeError("DUST_SIGNING_SECRET is missing from the dust-3d-signing Modal Secret.")
    base_url = files_endpoint.get_web_url()
    if not base_url:
        raise RuntimeError("Could not resolve public URL for files_endpoint.")
    ttl_s = int(os.environ.get("DOWNLOAD_URL_TTL_S") or DEFAULT_DOWNLOAD_TTL_S)
    url = sign_download_url(base_url, filename, signing_key, ttl_s=ttl_s)
    return filename, url


@app.function(
    image=web_image,
    cpu=0.5,
    memory=512,
    scaledown_window=60,
    volumes={str(OUTPUTS_MOUNT): outputs_vol.read_only()},
    secrets=[signing_secret],
)
@modal.asgi_app(label=f"{APP_NAME}-files", requires_proxy_auth=False)
def files_endpoint():
    """Serve HMAC-signed expiring artifact downloads directly to browsers and 3D viewers."""
    from dust_3d.signing import ARTIFACT_NAME_RE, CONTENT_TYPES, verify_download_request
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import FileResponse, JSONResponse
    from starlette.routing import Route

    async def healthz(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "service": f"{APP_NAME}-files"})

    async def download_file(request: Request):
        filename = request.path_params.get("filename", "")
        exp = request.query_params.get("exp")
        sig = request.query_params.get("sig")
        secret = (os.environ.get("DUST_SIGNING_SECRET") or "").strip()

        if not ARTIFACT_NAME_RE.fullmatch(filename):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if not verify_download_request(filename, exp, sig, secret):
            return JSONResponse({"error": "invalid_or_expired_signature"}, status_code=403)

        await outputs_vol.reload.aio()
        path = OUTPUTS_MOUNT / filename
        if not path.is_file():
            return JSONResponse({"error": "not_found"}, status_code=404)

        ext = filename.rsplit(".", 1)[-1].lower()
        return FileResponse(
            path,
            media_type=CONTENT_TYPES.get(ext, "application/octet-stream"),
            filename=filename,
            headers={"Cache-Control": "private, max-age=3600"},
        )

    return Starlette(
        routes=[
            Route("/healthz", healthz, methods=["GET"]),
            Route("/files/{filename}", download_file, methods=["GET"]),
        ]
    )


@app.function(
    image=web_image,
    cpu=0.5,
    memory=512,
    timeout=300,
    schedule=modal.Period(days=1),
    volumes={str(OUTPUTS_MOUNT): outputs_vol},
)
def cleanup_outputs(retention_days: int | None = None) -> dict[str, Any]:
    """Delete exported artifact files older than OUTPUT_RETENTION_DAYS (default 3 days)."""
    days = DEFAULT_RETENTION_DAYS if retention_days is None else int(retention_days)
    if days < 0:
        raise ValueError(f"retention_days must be >= 0, got {days}")
    cutoff = time.time() - (days * 86400)

    outputs_vol.reload()
    deleted: list[str] = []
    kept: list[str] = []
    if OUTPUTS_MOUNT.is_dir():
        for entry in sorted(OUTPUTS_MOUNT.iterdir()):
            if not entry.is_file():
                continue
            if entry.stat().st_mtime < cutoff:
                entry.unlink()
                deleted.append(entry.name)
            else:
                kept.append(entry.name)
    if deleted:
        outputs_vol.commit()
    return {
        "status": "ok",
        "retention_days": days,
        "deleted": deleted,
        "kept": kept,
    }


@app.function(
    image=web_image,
    cpu=1.0,
    memory=1024,
    scaledown_window=60,
    timeout=900,
    volumes={str(OUTPUTS_MOUNT): outputs_vol},
    secrets=[signing_secret],
    env={
        "DUST_MODEL_ID": DEFAULT_MODEL_ID,
        "DOWNLOAD_URL_TTL_S": str(DEFAULT_DOWNLOAD_TTL_S),
    },
)
@modal.asgi_app(label=f"{APP_NAME}-mcp", requires_proxy_auth=True)
def mcp_endpoint():
    """CPU-only stateless Streamable HTTP MCP server protected by Modal Proxy Auth."""
    from dust_3d.prompt import build_prompt, fetch_and_decode_image, preprocess_image
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    mcp = MCPServer(
        APP_NAME,
        instructions=(
            "Generate editable Sand3D Python programs and downloadable 3D models (GLB/OBJ/STL/USDA) "
            "from 1-4 images or a text description using Sandflow Dust (`generate_3d`), or execute "
            "and export edited Sand3D programs on CPU (`run_sand3d`)."
        ),
    )

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "service": f"{APP_NAME}-mcp", "model_id": DEFAULT_MODEL_ID})

    @mcp.tool()
    async def run_sand3d(
        program: str,
        form: str = "auto",
        joints: bool = False,
        export_format: str = "glb",
        strict_booleans: bool = True,
        timeout_s: int = 120,
        memory_mb: int = 6144,
    ) -> dict[str, Any]:
        """Execute an edited Sand3D Python program in an isolated CPU sandbox (never wakes GPU).

        Args:
            program: Sand3D Python source code to execute.
            form: 'auto' (default), 'parts', or 'flat'.
            joints: Whether the program declares kinematic joints (informational metadata).
            export_format: Output format: 'glb' (default), 'obj', 'stl', or 'usda'.
            strict_booleans: Use strict Sand3D boolean checks (default True).
            timeout_s: Execution timeout in seconds (clamped to 5..300).
            memory_mb: Sandbox memory cap in MiB (clamped to 1024..16384).
        """
        if not isinstance(program, str) or not program.strip():
            raise ToolError("program must be a non-empty Sand3D Python string.")
        fmt = (export_format or "glb").strip().lower()
        if fmt not in VALID_EXPORT_FORMATS:
            raise ToolError(f"export_format must be one of {VALID_EXPORT_FORMATS}, got {export_format!r}.")
        if form not in VALID_RUN_FORMS:
            raise ToolError(f"form must be one of {VALID_RUN_FORMS}, got {form!r}.")

        exec_result = await asyncio.to_thread(
            _execute_sand3d_sync,
            program,
            form=form,
            export_format=fmt,
            strict_booleans=strict_booleans,
            timeout_s=timeout_s,
            memory_mb=memory_mb,
        )
        details = dict(exec_result["details"] or {})
        details["joints"] = bool(joints)

        if exec_result["status"] != "ok":
            return {
                "status": "error",
                "glb_url": None,
                "export_format": fmt,
                "bytes": 0,
                "details": details,
                "error": exec_result["error"],
            }

        artifact_bytes = exec_result["artifact_bytes"]
        try:
            filename, signed_url = await asyncio.to_thread(
                _store_and_sign_artifact, artifact_bytes, fmt
            )
        except Exception as exc:
            raise ToolError(f"Failed to store or sign {fmt} artifact: {exc}") from exc

        details["filename"] = filename
        return {
            "status": "ok",
            "glb_url": signed_url,
            "export_format": fmt,
            "bytes": len(artifact_bytes),
            "details": details,
            "error": None,
        }

    @mcp.tool()
    async def generate_3d(
        images: list[str] | None = None,
        text: str | None = None,
        form: str = "parts",
        joints: bool = False,
        largest_dimension: int | None = None,
        bbox: dict[str, list[int]] | None = None,
        export_format: str = "glb",
        strict_booleans: bool = True,
        timeout_s: int = 120,
        memory_mb: int = 6144,
    ) -> dict[str, Any]:
        """Generate an editable Sand3D program and downloadable 3D model from 1-4 images or text.

        Retries generation at temperature 0.0 -> 0.3 -> 0.5 on Sand3D execution failure.

        Args:
            images: Optional list of 1-4 image URLs, data URIs, or base64 strings (cannot mix with text).
            text: Optional object description (cannot mix with images).
            form: 'parts' (default, one function per part) or 'flat' (single CAD feature tree).
            joints: Declare kinematic joints (hinges/sliders).
            largest_dimension: Optional integer longest side in mm (mutually exclusive with bbox).
            bbox: Optional target bounding box {'min':[x,y,z],'max':[x,y,z]} in integer mm.
            export_format: Output format: 'glb' (default), 'obj', 'stl', or 'usda'.
            strict_booleans: Use strict Sand3D boolean checks (default True).
            timeout_s: Sandbox execution timeout per attempt in seconds (5..300).
            memory_mb: Sandbox memory cap per attempt in MiB (1024..16384).
        """
        fmt = (export_format or "glb").strip().lower()
        if fmt not in VALID_EXPORT_FORMATS:
            raise ToolError(f"export_format must be one of {VALID_EXPORT_FORMATS}, got {export_format!r}.")
        if form not in VALID_GEN_FORMS:
            raise ToolError(f"form must be one of {VALID_GEN_FORMS}, got {form!r}.")

        img_list = list(images) if images else []
        cleaned_text = (text or "").strip() or None
        if img_list and cleaned_text:
            raise ToolError("Provide either 1-4 images OR a text description, never both.")
        if not img_list and not cleaned_text:
            raise ToolError("Provide either 1-4 images or a non-empty text description.")

        try:
            prompt_text = build_prompt(
                num_images=len(img_list),
                text=cleaned_text,
                form=form,
                joints=joints,
                bbox=bbox,
                largest_dimension=largest_dimension,
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

        image_pngs: list[bytes] | None = None
        if img_list:
            processed: list[bytes] = []
            for idx, item in enumerate(img_list, start=1):
                try:
                    raw = await fetch_and_decode_image(item)
                    png = await asyncio.to_thread(preprocess_image, raw)
                    processed.append(png)
                except Exception as exc:
                    raise ToolError(f"Failed to load/preprocess image #{idx}: {exc}") from exc
            image_pngs = processed

        model = DustModel()
        attempts: list[dict[str, Any]] = []
        last_program = ""
        last_error: str | None = None
        last_details: dict[str, Any] = {}

        for attempt_idx, (temp, seed) in enumerate(RETRY_SCHEDULE, start=1):
            try:
                gen = await model.generate.remote.aio(
                    prompt_text=prompt_text,
                    image_pngs=image_pngs,
                    temperature=temp,
                    max_tokens=MAX_OUTPUT_TOKENS,
                    seed=seed,
                )
            except Exception as exc:
                raise ToolError(f"Dust model inference failed on attempt {attempt_idx}: {exc}") from exc

            program = _extract_python_program(gen.get("program", ""))
            last_program = program
            exec_result = await asyncio.to_thread(
                _execute_sand3d_sync,
                program,
                form=form,
                export_format=fmt,
                strict_booleans=strict_booleans,
                timeout_s=timeout_s,
                memory_mb=memory_mb,
            )
            details = dict(exec_result["details"] or {})
            details["prompt_tokens"] = gen.get("prompt_tokens")
            details["completion_tokens"] = gen.get("completion_tokens")
            details["gen_latency_s"] = gen.get("latency_s")
            details["model_load_s"] = gen.get("model_load_s")
            details["finish_reason"] = gen.get("finish_reason")
            last_details = details

            attempts.append(
                {
                    "attempt": attempt_idx,
                    "temperature": temp,
                    "seed": seed,
                    "gen_latency_s": gen.get("latency_s"),
                    "sandbox_wall_s": details.get("sandbox_wall_s"),
                    "status": exec_result["status"],
                    "error": exec_result["error"],
                }
            )

            if exec_result["status"] == "ok":
                artifact_bytes = exec_result["artifact_bytes"]
                try:
                    filename, signed_url = await asyncio.to_thread(
                        _store_and_sign_artifact, artifact_bytes, fmt
                    )
                except Exception as exc:
                    raise ToolError(f"Failed to store or sign {fmt} artifact: {exc}") from exc
                details["filename"] = filename
                return {
                    "status": "ok",
                    "program": program,
                    "glb_url": signed_url,
                    "export_format": fmt,
                    "bytes": len(artifact_bytes),
                    "attempts": attempts,
                    "temperature_used": temp,
                    "details": details,
                    "error": None,
                }

            last_error = exec_result["error"]

        return {
            "status": "error",
            "program": last_program,
            "glb_url": None,
            "export_format": fmt,
            "bytes": 0,
            "attempts": attempts,
            "temperature_used": RETRY_SCHEDULE[-1][0],
            "details": last_details,
            "error": last_error or "All generation/execution attempts failed.",
        }

    return mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        max_request_body_size=64 * 1024 * 1024,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
