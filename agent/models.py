"""核心数据模型。

所有模型都是轻量 dataclass，不依赖第三方库，便于序列化与审计。
设计原则：任何"结论"都必须携带 evidence_ids，指向事实库中的原始事实，
这是后续幻觉校验与人工复核的基础。
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional


def to_dict(obj: Any) -> Any:
    """递归序列化 dataclass / list / dict。"""
    if hasattr(obj, "__dataclass_fields__"):
        return {k: to_dict(v) for k, v in asdict(obj).items()}
    if isinstance(obj, dict):
        return {k: to_dict(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_dict(v) for v in obj]
    return obj


@dataclass
class Fact:
    """从原始资料中抽取的一条原子事实。"""

    id: str
    source: str                 # 来源文件名
    source_type: str            # chat | ticket | refund | note
    content: str                # 归一化后的原文片段
    category: str = "general"   # complaint | refund | delivery | product | service ...
    entities: Dict[str, Any] = field(default_factory=dict)
    timestamp: Optional[str] = None
    confidence: float = 1.0


@dataclass
class Risk:
    """识别出的业务风险。"""

    id: str
    level: str                  # 高 | 中 | 低
    type: str
    description: str
    evidence_ids: List[str] = field(default_factory=list)
    suggestion: str = ""
    confidence: float = 1.0
    is_validated: bool = False  # 是否通过事实校验


@dataclass
class Finding:
    """跨资料交叉核验的发现（数据矛盾、口径不一致等）。"""

    id: str
    title: str
    detail: str
    severity: str               # 高 | 中 | 低
    evidence_ids: List[str] = field(default_factory=list)


@dataclass
class Todo:
    """待办事项。"""

    id: str
    title: str
    priority: str               # P0 | P1 | P2
    owner_hint: str = ""
    due_hint: str = ""
    evidence_ids: List[str] = field(default_factory=list)
    reason: str = ""


@dataclass
class ToolResult:
    """工具调用的统一返回结构。"""

    skill: str
    ok: bool
    data: Dict[str, Any] = field(default_factory=dict)
    error: str = ""
    elapsed_ms: float = 0.0
    attempts: int = 1


@dataclass
class PlanStep:
    """规划器输出的一个执行步骤。"""

    step_id: int
    skill: str
    purpose: str
    depends_on: List[int] = field(default_factory=list)
    optional: bool = False
    condition: str = ""         # 条件表达式描述，例如 "risks.high > 0"


@dataclass
class ValidationIssue:
    """事实校验发现的问题。"""

    claim_id: str
    issue: str
    detail: str
    action: str                 # 采取的降级动作


@dataclass
class AnalysisReport:
    """最终交付的结构化报告。"""

    summary: str
    metrics: Dict[str, Any] = field(default_factory=dict)
    risks: List[Risk] = field(default_factory=list)
    findings: List[Finding] = field(default_factory=list)
    todos: List[Todo] = field(default_factory=list)
    validation_issues: List[ValidationIssue] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class AgentTrace:
    """执行轨迹，用于可观测性与答辩追问。"""

    mode: str = "mock"
    plan: List[PlanStep] = field(default_factory=list)
    steps: List[Dict[str, Any]] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    final_status: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
