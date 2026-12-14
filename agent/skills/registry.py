"""工具注册表：Agent 只能调用已注册的工具，避免越权与随意发挥。"""
from __future__ import annotations

from typing import Dict, List

from .base import Skill, ToolResult
from .base import SkillContext


class SkillRegistry:
    def __init__(self):
        self._skills: Dict[str, Skill] = {}

    def register(self, skill: Skill) -> None:
        if skill.name in self._skills:
            raise ValueError(f"工具重复注册: {skill.name}")
        self._skills[skill.name] = skill

    def get(self, name: str) -> Skill:
        if name not in self._skills:
            raise KeyError(f"未注册的工具: {name}")
        return self._skills[name]

    def has(self, name: str) -> bool:
        return name in self._skills

    def invoke(self, name: str, context: SkillContext, **params) -> ToolResult:
        return self.get(name).run(context, **params)

    def list_schemas(self) -> List[Dict]:
        return [s.schema() for s in self._skills.values()]

    def names(self) -> List[str]:
        return list(self._skills.keys())
