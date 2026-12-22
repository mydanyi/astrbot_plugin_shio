"""Expose selected local Skill instructions without adding a filesystem tool."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from astrbot.core.agent.tool import FunctionTool
from astrbot.core.skills.skill_manager import SkillManager


_MAX_SKILL_BYTES = 32 * 1024
_UNAVAILABLE = "本轮没有取得该技能的资料。"


class PublicSkillReader(FunctionTool):
    def __init__(self, names: tuple[str, ...]) -> None:
        super().__init__(
            name="shio_read_public_skill",
            description="读取已对普通群友开放的本地技能资料。只有确需其中的内容时才读取；按对话自然回答。",
            parameters={
                "type": "object",
                "properties": {
                    "skill_name": {"type": "string", "enum": list(names)},
                },
                "required": ["skill_name"],
                "additionalProperties": False,
            },
        )
        self.allowed_names = names

    async def call(self, context, skill_name: str):
        if skill_name not in self.allowed_names:
            return _UNAVAILABLE
        return await asyncio.to_thread(self._read, skill_name)

    def _read(self, skill_name: str) -> str:
        try:
            manager = SkillManager()
            root = Path(manager.skills_root).resolve(strict=True)
            source = root / skill_name / "SKILL.md"
            if source.resolve(strict=True) != source or not source.is_file():
                return _UNAVAILABLE
            allowed = any(
                skill.name == skill_name
                and skill.source_type == "local_only"
                and Path(skill.path).resolve(strict=True) == source
                for skill in manager.list_skills(active_only=True, runtime="local")
            )
            if not allowed:
                return _UNAVAILABLE
            with source.open("rb") as handle:
                content = handle.read(_MAX_SKILL_BYTES + 1)
            if not content or len(content) > _MAX_SKILL_BYTES:
                return _UNAVAILABLE
            return content.decode("utf-8-sig")
        except (OSError, RuntimeError, UnicodeError, ValueError):
            return _UNAVAILABLE


def public_skill_tool(configured_names) -> PublicSkillReader | None:
    if not isinstance(configured_names, list):
        return None
    names = tuple(dict.fromkeys(
        name for name in configured_names
        if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", name)
    ))
    return PublicSkillReader(names) if names else None
