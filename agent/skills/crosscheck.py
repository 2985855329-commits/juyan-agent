"""交叉核验 Skill：对比聊天记录、工单表、退款流水之间的一致性。

业务价值：客服场景中最常见的风险不是"单点信息错误"，而是"不同系统口径不一致"，
例如客服口头承诺退款但退款系统无流水。这类矛盾单看一份资料无法发现。

工程要点：矛盾结论必须同时引用两侧事实 ID，便于人工一键回溯。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from ..models import Fact, Finding
from .base import Skill, SkillContext

REFUND_PROMISE = ["退款", "退钱", "返还", "退单"]
RESOLVED_WORDS = ["已解决", "已完成", "closed", "resolved", "已关闭"]
NEGATIVE_HINT = ["投诉", "差评", "没收到", "还没", "生气", "曝光", "12315"]
STATUS_RE = re.compile(r"status[=:：]\s*([^，,;；\s]+)", re.IGNORECASE)


def _status_of(fact: Fact) -> str:
    m = STATUS_RE.search(fact.content)
    return m.group(1) if m else ""


class CrossCheckSkill(Skill):
    name = "cross_check"
    description = "跨聊天/工单/退款资料核验一致性，发现承诺未兑现、金额不符、状态矛盾"
    required_params = []
    max_retries = 2

    def _execute(self, context: SkillContext, **params: Any) -> Dict[str, Any]:
        facts: List[Fact] = context.facts
        if not facts:
            raise RuntimeError("事实库为空，无法进行交叉核验")

        findings: List[Finding] = []
        seq = 0

        def add(title, detail, severity, evidence):
            nonlocal seq
            seq += 1
            valid = [e for e in evidence if any(f.id == e for f in facts)]
            if len(set(valid)) < 2:
                return  # 跨来源核验至少需要两条证据
            findings.append(Finding(
                id=f"finding_{seq:03d}",
                title=title,
                detail=detail,
                severity=severity,
                evidence_ids=list(dict.fromkeys(valid)),
            ))

        chat = [f for f in facts if f.source_type == "chat"]
        tickets = [f for f in facts if f.source_type == "ticket"]
        refunds = [f for f in facts if f.source_type == "refund"]

        refund_by_order: Dict[str, List[Fact]] = {}
        for r in refunds:
            oid = r.entities.get("order_id")
            if oid:
                refund_by_order.setdefault(str(oid), []).append(r)

        # 检查 1：聊天中承诺退款，但退款流水无对应订单
        for f in chat:
            oid = f.entities.get("order_id")
            if not oid or not any(w in f.content for w in REFUND_PROMISE):
                continue
            records = refund_by_order.get(str(oid), [])
            if not records:
                add("退款承诺未见流水", f"会话中承诺为订单 {oid} 退款，但退款流水中未找到对应记录，存在承诺未兑现风险",
                    "高", [f.id] + [r.id for r in refunds[:3]])
            else:
                statuses = [_status_of(r) for r in records]
                if not any(any(w in s for w in ("成功", "完成", "已退", "success", "done")) for s in statuses):
                    add("退款流水状态未完成", f"订单 {oid} 的退款记录状态为 {statuses}，尚未确认完成",
                        "中", [f.id] + [r.id for r in records[:2]])

        # 检查 2：同一订单聊天金额与退款流水金额不一致
        for f in chat:
            oid = f.entities.get("order_id")
            amt = f.entities.get("amount")
            if not oid or amt is None:
                continue
            for r in refund_by_order.get(str(oid), []):
                refund_amt = r.entities.get("amount")
                if refund_amt is not None and abs(float(refund_amt) - float(amt)) > 0.01:
                    add("退款金额口径不一致", f"订单 {oid} 会话中提及金额 {amt} 元，退款流水为 {refund_amt} 元，需核对差异原因",
                        "中", [f.id, r.id])

        # 检查 3：工单标记已解决，但同订单后续仍有负面会话
        for t in tickets:
            oid = t.entities.get("order_id")
            if not oid or not any(w in t.content.lower() for w in RESOLVED_WORDS):
                continue
            t_time = _parse_time(t.timestamp)
            later_neg = [
                c for c in chat
                if c.entities.get("order_id") == str(oid)
                and any(w in c.content for w in NEGATIVE_HINT)
                and (_parse_time(c.timestamp) is None or t_time is None
                     or (_parse_time(c.timestamp) or "") >= t_time)
            ]
            if later_neg:
                add("工单结案后仍有投诉", f"订单 {oid} 的工单已标记解决，但之后仍有 {len(later_neg)} 条负面会话，结案质量存疑",
                    "高", [t.id] + [c.id for c in later_neg[:3]])

        context.findings = findings
        return {
            "findings": findings,
            "finding_count": len(findings),
            "sources_checked": {
                "chat": len(chat), "ticket": len(tickets), "refund": len(refunds),
            },
        }


def _parse_time(value: Optional[str]) -> str:
    """归一化为可比较字符串；缺失时返回空串（视为未知，不做时间过滤）。"""
    if not value:
        return ""
    return value.strip().replace("T", " ")
