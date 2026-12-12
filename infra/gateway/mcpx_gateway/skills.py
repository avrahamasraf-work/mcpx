"""Skill catalog loading and MCP tool/resource helpers for mcpx-gateway.

Fits into MCPX by loading `<skills_dir>/<name>/SKILL.md` definitions at gateway
startup and exposing them natively across `/mcp`, `/<server>/mcp`, `/groups/<group>/mcp`,
and the `/skills` REST endpoints with strict path-containment checks.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import mimetypes
from pathlib import Path
import re
from typing import Any
import urllib.parse

from mcp import types
from mcp.shared.exceptions import McpError
from pydantic import AnyUrl

from mcpx_gateway.config import ConfigError, GroupConfig

logger = logging.getLogger("mcpx-gateway.skills")

_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_MAX_RESOURCE_FILE_BYTES = 512 * 1024


@dataclass(frozen=True)
class Skill:
    """One validated `<skills_dir>/<name>/SKILL.md` entry and its bundled files."""

    name: str
    description: str
    server: str | None
    body: str
    files: tuple[str, ...]
    root_dir: Path


def _strip_quotes(raw: str) -> str:
    cleaned = raw.strip()
    if len(cleaned) >= 2 and (
        (cleaned[0] == cleaned[-1] == '"') or (cleaned[0] == cleaned[-1] == "'")
    ):
        return cleaned[1:-1]
    return cleaned


def _parse_frontmatter(text: str, skill_md: Path) -> dict[str, str]:
    normalized = text.replace("\r\n", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0].strip() != "---":
        raise ConfigError(f"Skill '{skill_md}' must start with YAML frontmatter ('---')")

    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise ConfigError(f"Skill '{skill_md}' is missing closing YAML frontmatter ('---')")

    meta: dict[str, str] = {}
    for line in lines[1:end_idx]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        clean_key = key.strip()
        if clean_key in ("name", "description", "server"):
            meta[clean_key] = _strip_quotes(val)
    return meta


def _collect_bundled_files(skill_dir: Path) -> tuple[str, ...]:
    files: list[str] = []
    root_resolved = skill_dir.resolve()
    for path in sorted(skill_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.resolve().relative_to(root_resolved)
        if any(part.startswith(".") for part in rel.parts):
            continue
        posix_rel = rel.as_posix()
        if posix_rel == "SKILL.md":
            continue
        files.append(posix_rel)
    return tuple(files)


class SkillRegistry:
    """Loads repo-managed SKILL.md directories and builds scoped MCP tools/resources."""

    def __init__(self, skills_dir: Path) -> None:
        self._skills_dir = skills_dir
        self._skills: dict[str, Skill] = {}
        self._load()

    def _load(self) -> None:
        if not self._skills_dir.is_dir():
            logger.warning("Skills directory does not exist (%s); serving empty skill catalog", self._skills_dir)
            return

        loaded: dict[str, Skill] = {}
        for entry in sorted(self._skills_dir.iterdir(), key=lambda p: p.name):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            skill_md = entry / "SKILL.md"
            if not skill_md.is_file():
                logger.warning("Ignoring skill directory without SKILL.md: %s", entry)
                continue

            try:
                body = skill_md.read_text(encoding="utf-8")
            except OSError as exc:
                raise ConfigError(f"Unable to read skill file '{skill_md}': {exc}") from exc

            meta = _parse_frontmatter(body, skill_md)
            name = (meta.get("name") or "").strip()
            description = (meta.get("description") or "").strip()
            raw_server = (meta.get("server") or "").strip()
            server = raw_server or None

            if not name or not _SKILL_NAME_RE.fullmatch(name):
                raise ConfigError(
                    f"Skill '{skill_md}' has invalid 'name' {name!r}; must match {_SKILL_NAME_RE.pattern}"
                )
            if name != entry.name:
                raise ConfigError(
                    f"Skill '{skill_md}' frontmatter name '{name}' must match directory '{entry.name}'"
                )
            if not description:
                raise ConfigError(f"Skill '{skill_md}' must define a non-empty 'description'")
            if server is not None and not _SKILL_NAME_RE.fullmatch(server):
                raise ConfigError(
                    f"Skill '{skill_md}' has invalid 'server' {server!r}; must match {_SKILL_NAME_RE.pattern}"
                )

            loaded[name] = Skill(
                name=name,
                description=description,
                server=server,
                body=body,
                files=_collect_bundled_files(entry),
                root_dir=entry.resolve(),
            )

        self._skills = loaded
        logger.info("Loaded %d skills from %s: %s", len(loaded), self._skills_dir, ", ".join(loaded) or "(none)")

    def all_skills(self) -> list[Skill]:
        return list(self._skills.values())

    def get(self, name: str) -> Skill | None:
        return self._skills.get(name)

    def skills_for_server(self, server_name: str) -> list[Skill]:
        return [
            skill
            for skill in self._skills.values()
            if skill.server == server_name or (skill.server is None and skill.name == server_name)
        ]

    def skills_for_group(self, group: GroupConfig) -> list[Skill]:
        matched: dict[str, Skill] = {}
        for server_name in group.servers:
            for skill in self.skills_for_server(server_name):
                matched[skill.name] = skill
        return [matched[name] for name in sorted(matched)]

    def read_file(self, skill: Skill, rel_path: str) -> str:
        cleaned = rel_path.strip()
        if not cleaned or "\x00" in cleaned:
            raise McpError(
                types.ErrorData(code=types.INVALID_PARAMS, message="Skill file path must be non-empty")
            )
        rel = Path(cleaned)
        if rel.is_absolute() or ".." in rel.parts or any(part.startswith(".") for part in rel.parts):
            raise McpError(
                types.ErrorData(code=types.INVALID_PARAMS, message=f"Invalid skill file path: {rel_path!r}")
            )
        candidate = (skill.root_dir / rel).resolve()
        if not candidate.is_relative_to(skill.root_dir) or candidate == skill.root_dir:
            raise McpError(
                types.ErrorData(code=types.INVALID_PARAMS, message=f"Skill file path escapes root: {rel_path!r}")
            )
        if not candidate.is_file():
            raise McpError(
                types.ErrorData(
                    code=types.INVALID_PARAMS,
                    message=f"File '{cleaned}' not found in skill '{skill.name}'",
                )
            )
        size = candidate.stat().st_size
        if size > _MAX_RESOURCE_FILE_BYTES:
            raise McpError(
                types.ErrorData(
                    code=types.INVALID_PARAMS,
                    message=f"Skill file '{cleaned}' exceeds {_MAX_RESOURCE_FILE_BYTES} bytes",
                )
            )
        return candidate.read_text(encoding="utf-8", errors="replace")

    def build_list_skills_tool(self, tool_name: str, skills: list[Skill]) -> types.Tool:
        names = ", ".join(s.name for s in skills) if skills else "none"
        return types.Tool(
            name=tool_name,
            description=f"List available MCPX usage skills ({len(skills)}: {names}).",
            inputSchema={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        )

    def build_get_skill_tool(
        self,
        tool_name: str,
        skills: list[Skill],
        *,
        default_skill: Skill | None = None,
    ) -> types.Tool:
        summary = "; ".join(f"{s.name}: {s.description}" for s in skills)
        desc = f"Read full SKILL.md usage instructions (or a bundled file) for an MCPX skill. Available: {summary}"
        if default_skill is not None:
            desc = f"{desc} Defaults to '{default_skill.name}' when 'name' is omitted."

        name_schema: dict[str, Any] = {
            "type": "string",
            "description": "Skill name to fetch.",
        }
        if skills:
            name_schema["enum"] = [s.name for s in skills]
        if default_skill is not None:
            name_schema["default"] = default_skill.name

        schema: dict[str, Any] = {
            "type": "object",
            "properties": {
                "name": name_schema,
                "file": {
                    "type": "string",
                    "description": "Optional relative path to a bundled file inside the skill directory.",
                },
            },
            "additionalProperties": False,
        }
        if default_skill is None:
            schema["required"] = ["name"]

        return types.Tool(
            name=tool_name,
            description=desc,
            inputSchema=schema,
        )

    def call_list_skills(self, skills: list[Skill]) -> types.CallToolResult:
        payload = {
            "skills": [
                {
                    "name": s.name,
                    "description": s.description,
                    "server": s.server,
                    "files": list(s.files),
                    "uri": f"skill://{s.name}/SKILL.md",
                }
                for s in skills
            ]
        }
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(payload, indent=2))],
            structuredContent=payload,
        )

    def call_get_skill(
        self,
        arguments: dict[str, Any] | None,
        allowed: list[Skill],
        *,
        default_skill: Skill | None = None,
    ) -> types.CallToolResult:
        if arguments is None:
            args: dict[str, Any] = {}
        elif isinstance(arguments, dict):
            args = arguments
        else:
            raise McpError(
                types.ErrorData(code=types.INVALID_PARAMS, message="Skill tool arguments must be a JSON object")
            )

        raw_name = args.get("name")
        if raw_name is None or (isinstance(raw_name, str) and not raw_name.strip()):
            if default_skill is None:
                raise McpError(
                    types.ErrorData(code=types.INVALID_PARAMS, message="Missing required parameter 'name'")
                )
            skill_name = default_skill.name
        elif isinstance(raw_name, str):
            skill_name = raw_name.strip()
        else:
            raise McpError(
                types.ErrorData(code=types.INVALID_PARAMS, message="Parameter 'name' must be a string")
            )

        allowed_by_name = {s.name: s for s in allowed}
        skill = allowed_by_name.get(skill_name)
        if skill is None:
            available = ", ".join(sorted(allowed_by_name)) or "none"
            raise McpError(
                types.ErrorData(
                    code=types.INVALID_PARAMS,
                    message=f"Unknown or inaccessible skill '{skill_name}'. Available: {available}",
                )
            )

        raw_file = args.get("file")
        if raw_file is not None:
            if not isinstance(raw_file, str):
                raise McpError(
                    types.ErrorData(code=types.INVALID_PARAMS, message="Parameter 'file' must be a string")
                )
            rel_file = raw_file.strip()
            if rel_file and rel_file != "SKILL.md":
                content = self.read_file(skill, rel_file)
                structured = {"name": skill.name, "file": rel_file, "content": content}
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=content)],
                    structuredContent=structured,
                )

        structured = {
            "name": skill.name,
            "description": skill.description,
            "server": skill.server,
            "files": list(skill.files),
            "content": skill.body,
        }
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=skill.body)],
            structuredContent=structured,
        )

    def list_resources(self, skills: list[Skill]) -> list[types.Resource]:
        resources: list[types.Resource] = []
        for s in skills:
            resources.append(
                types.Resource(
                    uri=AnyUrl(f"skill://{s.name}/SKILL.md"),
                    name=f"{s.name}/SKILL.md",
                    description=s.description,
                    mimeType="text/markdown",
                )
            )
            for rel in s.files:
                mime = mimetypes.guess_type(rel)[0] or "text/plain"
                resources.append(
                    types.Resource(
                        uri=AnyUrl(f"skill://{s.name}/{rel}"),
                        name=f"{s.name}/{rel}",
                        description=f"Bundled file '{rel}' for skill '{s.name}'",
                        mimeType=mime,
                    )
                )
        return resources

    def read_resource(self, uri: str, allowed: list[Skill]) -> types.ReadResourceResult:
        parsed = urllib.parse.urlsplit(uri)
        if parsed.scheme != "skill" or not parsed.netloc:
            raise McpError(
                types.ErrorData(code=types.INVALID_PARAMS, message=f"Invalid skill URI: {uri!r}")
            )
        skill_name = parsed.netloc
        allowed_by_name = {s.name: s for s in allowed}
        skill = allowed_by_name.get(skill_name)
        if skill is None:
            raise McpError(
                types.ErrorData(
                    code=types.INVALID_PARAMS,
                    message=f"Skill resource '{uri}' is not accessible on this endpoint",
                )
            )

        rel_path = parsed.path.lstrip("/")
        if rel_path in ("", "SKILL.md"):
            return types.ReadResourceResult(
                contents=[
                    types.TextResourceContents(
                        uri=AnyUrl(uri),
                        mimeType="text/markdown",
                        text=skill.body,
                    )
                ]
            )

        text = self.read_file(skill, rel_path)
        mime = mimetypes.guess_type(rel_path)[0] or "text/plain"
        return types.ReadResourceResult(
            contents=[
                types.TextResourceContents(
                    uri=AnyUrl(uri),
                    mimeType=mime,
                    text=text,
                )
            ]
        )
