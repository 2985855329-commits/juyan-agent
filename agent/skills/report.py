"""报告生成 Skill：汇总前序工具结果，输出结构化报告 + 待办清单。

关键设计：报告本身不直接采信 LLM 输出。LLM 提供的文本先转成"带证据的 claim"，
经 GroundingValidator 校验后才进入报告；被拦截的内容写入 validation_issues。
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Dict, List

from ..grounding import GroundingValidator
from ..llm import BaseLLM, parse_json_loose
from ..models import AnalysisReport, Finding, Risk, Todo, ValidationIssue, to_dict
from .base import Skill, SkillContext

OWNER_HINT = {
    "客诉升级": "客服主管",
    "响应超时": "客服排班负责人",
    "会话断档": "客服质检",
    "退款承诺待核验": "退款专员",
    "高额订单": "客服主管",
    "客户情绪负面": "客服专员",
    "退款承诺未见流水": "财务 + 客服主管",
    "退款金额口径不一致": "财务对账",
    "工单结案后仍有投诉": "客服质检",
    "退款流水状态未完成": "退款专员",
}

DUE_HINT = {"P0": "2 小时内", "P1": "24 小时内", "P2": "3 个工作日内"}


class ReportComposeSkill(Skill):
    name = "report_compose"
    description = "汇总事实/风险/核验发现，生成结构化报告、待办清单，并执行事实校验与幻觉降级"
    required_params = []

    def __init__(self, llm: BaseLLM | None = None, validator: GroundingValidator | None = None):
        self.llm = llm
        self.validator = validator or GroundingValidator()

    def _execute(self, context: SkillContext, **params: Any) -> Dict[str, Any]:
        facts = context.facts
        risks: List[Risk] = context.risks
        findings: List[Finding] = context.findings
        if not facts:
            raise RuntimeError("事实库为空，无法生成报告")

        issues: List[ValidationIssue] = []
        fact_ids = {f.id for f in facts}

        # --- 1. 校验风险结论（规则生成，跳过数值核对，但仍校验证据存在性）---
        validated_risks: List[Risk] = []
        for risk in risks:
            text, issue, conf = self.validator.validate(
                risk.description, risk.evidence_ids, facts,
                claim_id=risk.id, skip_numeric_check=True,
            )
            if issue:
                issues.append(issue)
            if text is None:
                continue
            risk.description = text
            risk.confidence = conf
            risk.is_validated = True
            validated_risks.append(risk)

        # --- 2. 校验核验发现 ---
        validated_findings: List[Finding] = []
        for finding in findings:
            text, issue, conf = self.validator.validate(
                finding.detail, finding.evidence_ids, facts,
                claim_id=finding.id, skip_numeric_check=True,
            )
            if issue:
                issues.append(issue)
            if text is None:
                continue
            finding.detail = text
            validated_findings.append(finding)

        # --- 3. LLM 文本校验：演示对模型幻觉的拦截 ---
        llm_meta: Dict[str, Any] = {}
        if self.llm is not None:
            try:
                sample = "\n".join(f"{f.id}: {f.content[:120]}" for f in facts[:20])
                prompt = (
                    "[TASK=REPORT]\n以下是已抽取的事实，每条都有 ID：\n"
                    f"{sample}\n\n"
                    "请给出报告语气建议。若需要陈述数据，必须给出 evidence_ids 且只能使用上面出现过的 ID。"
                    "严格返回 JSON：{\"summary_hint\":\"...\",\"unsupported_claim\":{\"text\":\"...\",\"evidence_ids\":[...]}}"
                )
                parsed = parse_json_loose(self.llm.generate(
                    system="你是严谨的客服分析助手。只能引用给定事实 ID，禁止编造数字。",
                    prompt=prompt, json_mode=True,
                ))
                claim = parsed.get("unsupported_claim") or {}
                if isinstance(claim, dict) and claim.get("text"):
                    text, issue, conf = self.validator.validate(
                        str(claim["text"]), list(claim.get("evidence_ids", [])), facts,
                        claim_id="claim_llm_generated", skip_numeric_check=False,
                    )
                    if issue:
                        issues.append(issue)
                    llm_meta = {
                        "raw_claim": claim.get("text", ""),
                        "raw_evidence": claim.get("evidence_ids", []),
                        "validation_action": issue.action if issue else "accepted",
                        "accepted_text": text,
                        "confidence": conf,
                    }
                    if text and issue is None:
                        # 仅当完全通过校验才纳入摘要
                        llm_meta["included_in_summary"] = True
            except Exception as exc:  # noqa: BLE001 - LLM 不可用不阻断报告
                issues.append(ValidationIssue(
                    claim_id="llm_call", issue="LLM 增强不可用",
                    detail=str(exc)[:200], action="degraded_to_rules",
                ))

        # --- 4. 生成待办清单 ---
        todos: List[Todo] = []
        idx = 0
        for risk in validated_risks:
            if risk.level not in ("高", "中", "低"):
                continue
            idx += 1
            priority = {"高": "P0", "中": "P1", "低": "P2"}[risk.level]
            todos.append(Todo(
                id=f"todo_{idx:03d}",
                title=f"处理风险：{risk.type}",
                priority=priority,
                owner_hint=OWNER_HINT.get(risk.type, "客服运营"),
                due_hint=DUE_HINT[priority],
                evidence_ids=risk.evidence_ids[:5],
                reason=risk.description[:120],
            ))
        for finding in validated_findings:
            idx += 1
            priority = "P0" if finding.severity == "高" else "P1"
            todos.append(Todo(
                id=f"todo_{idx:03d}",
                title=f"核对矛盾：{finding.title}",
                priority=priority,
                owner_hint=OWNER_HINT.get(finding.title, "业务负责人"),
                due_hint=DUE_HINT[priority],
                evidence_ids=finding.evidence_ids[:5],
                reason=finding.detail[:120],
            ))
        prio_order = {"P0": 0, "P1": 1, "P2": 2}
        todos.sort(key=lambda t: prio_order.get(t.priority, 9))
        for i, t in enumerate(todos, start=1):
            t.id = f"todo_{i:03d}"

        # --- 5. 指标与摘要 ---
        level_counter = Counter(r.level for r in validated_risks)
        orders = {f.entities["order_id"] for f in facts if f.entities.get("order_id")}
        amounts = {float(f.entities["amount"]) for f in facts if f.entities.get("amount") is not None}
        by_source = Counter(f.source_type for f in facts)
        dropped = sum(1 for i in issues if i.action == "drop_claim")
        marked = sum(1 for i in issues if i.action == "mark_unverified")

        top_risks = "；".join(r.type for r in validated_risks[:3]) or "无重大风险"
        summary = (
            f"本次共解析 {len(context.get('ingest_stats', {}).get('per_file', {}))} 份客服资料，"
            f"抽取 {len(facts)} 条可追溯事实（聊天 {by_source.get('chat', 0)} 条 / 工单 {by_source.get('ticket', 0)} 条 / "
            f"退款 {by_source.get('refund', 0)} 条）；识别风险 {len(validated_risks)} 项"
            f"（高 {level_counter.get('高', 0)} / 中 {level_counter.get('中', 0)} / 低 {level_counter.get('低', 0)}），"
            f"发现跨来源数据矛盾 {len(validated_findings)} 项。重点关注：{top_risks}。"
            f"共生成 {len(todos)} 条待办，其中 P0 {sum(1 for t in todos if t.priority == 'P0')} 条。"
            f"事实校验拦截无证据结论 {dropped} 条、标记待核实数据 {marked} 条，所有保留结论均附带原始资料引用。"
        )

        report = AnalysisReport(
            summary=summary,
            metrics={
                "facts_total": len(facts),
                "facts_by_source": dict(by_source),
                "risks_total": len(validated_risks),
                "risks_by_level": dict(level_counter),
                "findings_total": len(validated_findings),
                "todos_total": len(todos),
                "todos_by_priority": dict(Counter(t.priority for t in todos)),
                "orders_involved": len(orders),
                "amount_values_detected": sorted(amounts),
                "validation_dropped": dropped,
                "validation_marked_unverified": marked,
            },
            risks=validated_risks,
            findings=validated_findings,
            todos=todos,
            validation_issues=issues,
            metadata={
                "llm_mode": getattr(self.llm, "name", "none"),
                "llm_validation": llm_meta,
                "fact_ids_sample": sorted(fact_ids)[:5],
                "facts_index": [
                    {"id": f.id, "source": f.source, "source_type": f.source_type, "content": f.content}
                    for f in facts
                ],
            },
        )

        context.set("report", report)
        return {
            "report": report,
            "report_dict": to_dict(report),
            "todos_count": len(todos),
            "validation_issues": issues,
        }
