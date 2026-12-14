"""Skill 基类：统一契约、校验、容错与可观测性。"""
from __future__ import annotations

import time
import traceback
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional

from ..models import ToolResult


class SkillContext:
    """工具之间共享的运行上下文（事实库、风险库、配置等）。"""

    def __init__(self):
        self.facts: List[Any] = []
        self.risks: List[Any] = []
        self.findings: List[Any] = []
        self.todos: List[Any] = []
        self.artifacts: Dict[str, Any] = {}
        self.config: Dict[str, Any] = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self.artifacts.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.artifacts[key] = value


class Skill(ABC):
    """所有业务 Skill 的抽象基类。

    子类只需实现 ``_execute``；基类负责：
    1. 必填参数校验
    2. 失败重试（默认 2 次，线性退避）
    3. 异常捕获并转为 ToolResult（不抛到 Agent 主循环）
    4. 耗时统计
    """

    name: str = "base_skill"
    description: str = ""
    required_params: List[str] = []
    max_retries: int = 2

    def run(self, context: SkillContext, **params: Any) -> ToolResult:
        started = time.time()
        missing = [p for p in self.required_params if params.get(p) is None]
        if missing:
            return ToolResult(
                skill=self.name,
                ok=False,
                error=f"缺少必填参数: {', '.join(missing)}",
                elapsed_ms=(time.time() - started) * 1000,
            )

        last_error = ""
        for attempt in range(1, self.max_retries + 1):
            try:
                data = self._execute(context, **params) or {}
                return ToolResult(
                    skill=self.name,
                    ok=True,
                    data=data,
                    elapsed_ms=(time.time() - started) * 1000,
                    attempts=attempt,
                )
            except Exception as exc:  # noqa: BLE001 - 工具层必须吞掉异常
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt < self.max_retries:
                    time.sleep(0.05 * attempt)
                    continue
                return ToolResult(
                    skill=self.name,
                    ok=False,
                    error=f"{last_error} | {traceback.format_exc(limit=2)}",
                    elapsed_ms=(time.time() - started) * 1000,
                    attempts=attempt,
                )
        return ToolResult(skill=self.name, ok=False, error=last_error)

    @abstractmethod
    def _execute(self, context: SkillContext, **params: Any) -> Dict[str, Any]:
        raise NotImplementedError

    def schema(self) -> Dict[str, Any]:
        """供 Planner 使用的工具描述（类 Function Calling 的 schema）。"""
        return {
            "name": self.name,
            "description": self.description,
            "required_params": self.required_params,
        }
