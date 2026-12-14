"""Agent 核心：Plan-and-Execute + 动态重规划。

流程：
  1. Plan    —— 调用 LLM 生成执行计划（仅允许使用注册过的工具）
  2. Execute —— 依次调用工具，共享 SkillContext，记录完整轨迹
  3. Replan  —— 根据中间观察动态调整：发现高危风险 → 插入 cross_check
  4. Deliver —— 输出结构化报告；任何环节失败都有降级路径

设计取舍：不让 LLM 直接调用工具函数（不可控），而是 LLM 输出"意图计划"，
由代码侧注册表做白名单校验和参数注入，兼顾自主性与工程可控性。
"""
from __future__ import annotations

import copy
import json
import time
from typing import Any, Dict, List, Optional, Tuple

from .grounding import GroundingValidator
from .llm import BaseLLM, build_llm, parse_json_loose
from .models import AgentTrace, AnalysisReport, PlanStep
from .skills.base import SkillContext
from .skills.crosscheck import CrossCheckSkill
from .skills.ingest import DocumentIngestSkill
from .skills.registry import SkillRegistry
from .skills.report import ReportComposeSkill
from .skills.risk import RiskDetectionSkill

SYSTEM_PLAN = (
    "你是客服业务分析 Agent 的规划器。只能从给定工具列表中选择，禁止发明工具。\n"
    "输出 JSON：{\"steps\":[{\"skill\":\"工具名\",\"purpose\":\"目的\"}],\"rationale\":\"理由\"}。"
)

FALLBACK_PLAN = [
    {"skill": "document_ingest", "purpose": "兜底计划：解析资料"},
    {"skill": "risk_detection", "purpose": "兜底计划：识别风险"},
    {"skill": "report_compose", "purpose": "兜底计划：生成报告"},
]


class Agent:
    """客服业务分析智能体。"""

    def __init__(self, llm_mode: Optional[str] = None, max_steps: int = 12,
                 config: Optional[Dict[str, Any]] = None):
        self.llm: BaseLLM = build_llm(llm_mode)
        self.config: Dict[str, Any] = config or {}
        self.registry = SkillRegistry()
        self.registry.register(DocumentIngestSkill())
        self.registry.register(RiskDetectionSkill(self.llm))
        self.registry.register(CrossCheckSkill())
        self.registry.register(ReportComposeSkill(self.llm, GroundingValidator()))
        self.max_steps = max_steps
        self._step_seq = 0

    def _next_id(self) -> int:
        self._step_seq += 1
        return self._step_seq

    def run(self, paths: List[str]) -> Tuple[AnalysisReport, AgentTrace]:
        started = time.time()
        trace = AgentTrace(mode=self.llm.name)
        context = SkillContext()
        context.config.update(self.config)
        context.config["paths"] = paths

        plan = self._plan(paths, trace)
        trace.plan = copy.deepcopy(plan)  # 深拷贝快照，避免重规划改写依赖展示

        executed: set = set()
        cursor = 0
        while cursor < len(plan) and len(trace.steps) < self.max_steps:
            step = plan[cursor]
            if step.step_id in executed:
                cursor += 1
                continue

            unmet = [d for d in step.depends_on if d not in executed]
            record: Dict[str, Any] = {
                "type": "execute",
                "step_id": step.step_id,
                "skill": step.skill,
                "purpose": step.purpose,
                "depends_on": step.depends_on,
            }
            if unmet:
                record["ok"] = False
                record["error"] = f"前置步骤未完成: {unmet}，跳过"
                trace.steps.append(record)
                trace.errors.append(f"step {step.step_id}: {record['error']}")
                executed.add(step.step_id)
                cursor += 1
                continue

            params: Dict[str, Any] = {}
            if step.skill == "document_ingest":
                params["paths"] = paths

            result = self.registry.invoke(step.skill, context, **params)
            record.update({
                "ok": result.ok,
                "attempts": result.attempts,
                "elapsed_ms": round(result.elapsed_ms, 2),
                "error": result.error[:300] if result.error else "",
                "observation": self._summarize(step.skill, result),
            })
            trace.steps.append(record)
            executed.add(step.step_id)

            if not result.ok:
                trace.errors.append(f"step {step.step_id} [{step.skill}]: {result.error[:200]}")
                # 关键工具失败 → 无事实基础，直接终止并降级
                if step.skill == "document_ingest":
                    break

            self._replan(plan, cursor, executed, context, trace)
            cursor += 1

        report = context.get("report")
        if report is None:
            report = AnalysisReport(
                summary="Agent 未能生成完整报告：关键工具执行失败，已输出降级结果。请检查输入资料与执行轨迹。",
                metadata={"degraded": True},
            )
            trace.final_status = "degraded"
        else:
            trace.final_status = "success_with_warnings" if trace.errors else "success"
        trace.metadata = {
            "total_elapsed_ms": round((time.time() - started) * 1000, 2),
            "tools_available": self.registry.names(),
        }
        return report, trace

    def _plan(self, paths: List[str], trace: AgentTrace) -> List[PlanStep]:
        """生成计划，并做白名单校验与关键步骤补全。"""
        tools = json.dumps(self.registry.list_schemas(), ensure_ascii=False)
        prompt = (
            f"{SYSTEM_PLAN}\n\n[TASK=PLAN]\n可用工具：{tools}\n"
            f"输入资料：{json.dumps([p.split('/')[-1] for p in paths], ensure_ascii=False)}\n"
            "请规划本次分析的执行步骤，只输出 JSON。"
        )
        raw_steps: List[Dict[str, Any]] = []
        try:
            parsed = parse_json_loose(self.llm.generate(system=SYSTEM_PLAN, prompt=prompt, json_mode=True))
            raw_steps = parsed.get("steps", []) if isinstance(parsed, dict) else []
        except Exception as exc:  # noqa: BLE001
            trace.errors.append(f"规划器调用失败，使用兜底计划: {exc}")
        if not isinstance(raw_steps, list) or not raw_steps:
            raw_steps = FALLBACK_PLAN

        plan: List[PlanStep] = []
        for raw in raw_steps:
            if not isinstance(raw, dict):
                continue
            skill = str(raw.get("skill", "")).strip()
            if not self.registry.has(skill):
                trace.errors.append(f"规划器输出未注册工具「{skill}」，已剔除")
                continue
            plan.append(PlanStep(
                step_id=self._next_id(),
                skill=skill,
                purpose=str(raw.get("purpose", ""))[:200],
            ))

        # 关键步骤补全：即使规划器漏掉，也必须保证链路完整
        if not any(s.skill == "document_ingest" for s in plan):
            plan.insert(0, PlanStep(step_id=self._next_id(), skill="document_ingest", purpose="补全：解析资料"))
        if not any(s.skill == "risk_detection" for s in plan):
            plan.append(PlanStep(step_id=self._next_id(), skill="risk_detection", purpose="补全：识别风险"))
        if not any(s.skill == "report_compose" for s in plan):
            plan.append(PlanStep(step_id=self._next_id(), skill="report_compose", purpose="补全：生成报告"))

        # 建立依赖：风险依赖解析，报告依赖风险
        ingest_id = next(s.step_id for s in plan if s.skill == "document_ingest")
        risk_id = next(s.step_id for s in plan if s.skill == "risk_detection")
        report_step = next(s for s in plan if s.skill == "report_compose")
        for step in plan:
            if step.skill == "risk_detection":
                step.depends_on = [ingest_id]
            elif step.skill == "cross_check":
                step.depends_on = [ingest_id]
            elif step.skill == "report_compose":
                step.depends_on = [risk_id]
        # 报告必须排在最后，否则重排
        plan.remove(report_step)
        plan.append(report_step)
        return plan

    def _replan(self, plan: List[PlanStep], cursor: int, executed: set,
                context: SkillContext, trace: AgentTrace) -> bool:
        """根据中间观察动态插入工具：发现高危风险时补充交叉核验。"""
        if not context.risks:
            return False
        high = [r for r in context.risks if r.level == "高"]
        if not high:
            return False
        if any(s.skill == "cross_check" for s in plan):
            return False
        if not self.registry.has("cross_check"):
            return False

        risk_id = next((s.step_id for s in plan if s.skill == "risk_detection"), 0)
        new_step = PlanStep(
            step_id=self._next_id(),
            skill="cross_check",
            purpose=f"运行时重规划：检测到 {len(high)} 项高危风险，插入跨来源一致性核验",
            depends_on=[risk_id],
        )
        insert_at = min(cursor + 1, len(plan))
        plan.insert(insert_at, new_step)
        report_step = next((s for s in plan if s.skill == "report_compose"), None)
        if report_step is not None and new_step.step_id not in report_step.depends_on:
            report_step.depends_on.append(new_step.step_id)

        trace.steps.append({
            "type": "replan",
            "reason": f"发现 {len(high)} 项高危风险，规则触发动态重规划",
            "inserted_skill": new_step.skill,
            "inserted_step_id": new_step.step_id,
            "trigger_risks": [r.type for r in high[:3]],
        })
        return True

    @staticmethod
    def _summarize(skill: str, result: Any) -> str:
        """为轨迹生成简短观察，避免把大对象写进日志。"""
        if not result.ok:
            return ""
        data = result.data
        if skill == "document_ingest":
            return f"抽取 {data.get('fact_count', 0)} 条事实"
        if skill == "risk_detection":
            return f"识别 {data.get('risk_count', 0)} 项风险（高 {data.get('high_count', 0)}）"
        if skill == "cross_check":
            return f"发现 {data.get('finding_count', 0)} 项跨来源矛盾"
        if skill == "report_compose":
            return f"生成报告，含 {data.get('todos_count', 0)} 条待办"
        return ""
