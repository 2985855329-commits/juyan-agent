"""事实校验器（Grounding Validator）：幻觉抑制的工程实现。

设计动机：只靠 prompt 说"不要编造"是不可靠的。本模块在代码层强制：
1. 结论必须引用存在的事实 ID —— 引用不存在 → 整条丢弃；
2. 结论中的数字/百分比/金额/订单号必须能在被引用的证据原文中找到 —— 找不到 → 打【待核实】标记；
3. 所有拦截动作写入 validation_issues，可在报告中审计。

这是"LLM 负责生成、代码负责约束"的典型落地模式。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from .models import Fact, ValidationIssue

NUMERIC_TOKEN_RE = re.compile(
    r"(?:\d+(?:\.\d+)?\s*%)|(?:[¥￥]\s*\d+(?:\.\d+)?)|(?:\b\d{6,}\b)|(?:\d+(?:\.\d+)?\s*(?:元|块))"
)


def _normalize(text: str) -> str:
    return re.sub(r"[\s,，¥￥元块%]", "", text)


def _digits(token: str) -> str:
    return re.sub(r"[^\d.]", "", token)


class GroundingValidator:
    """对单条结论做证据校验。"""

    def validate(self, text: str, evidence_ids: List[str], facts: List[Fact],
                 claim_id: str = "claim", skip_numeric_check: bool = False) -> Tuple[Optional[str], Optional[ValidationIssue], float]:
        """返回 (清洗后文本, 问题记录或None, 置信度)。文本为 None 表示整条拒绝。

        skip_numeric_check：由代码统计生成的描述（数字可信）跳过数值核对；
        仅对 LLM 生成的文本强制核对数值。
        """
        fact_map = {f.id: f for f in facts}
        invalid = [e for e in (evidence_ids or []) if e not in fact_map]
        if invalid:
            issue = ValidationIssue(
                claim_id=claim_id,
                issue="引用了不存在的事实 ID",
                detail=f"无效引用: {', '.join(invalid[:5])}",
                action="drop_claim",
            )
            return None, issue, 0.0

        valid_facts = [fact_map[e] for e in (evidence_ids or []) if e in fact_map]
        if not valid_facts:
            issue = ValidationIssue(
                claim_id=claim_id,
                issue="结论无任何事实来源",
                detail="evidence_ids 为空，按幻觉处理",
                action="drop_claim",
            )
            return None, issue, 0.0

        corpus = _normalize(" ".join(f.content for f in valid_facts))
        tokens = NUMERIC_TOKEN_RE.findall(text or "") if not skip_numeric_check else []
        unverifiable: List[str] = []
        for token in tokens:
            d = _digits(token)
            if not d:
                continue
            if d not in corpus and _normalize(token) not in corpus:
                unverifiable.append(token.strip())

        if unverifiable:
            cleaned = text
            for token in unverifiable:
                cleaned = cleaned.replace(token, f"【待核实:{token.strip()}】")
            issue = ValidationIssue(
                claim_id=claim_id,
                issue="结论含证据中不存在的数据",
                detail=f"无法核实的数据: {', '.join(unverifiable[:5])}",
                action="mark_unverified",
            )
            return cleaned, issue, 0.5

        return text, None, 1.0

    def validate_many(self, claims: List[Dict[str, Any]], facts: List[Fact]) -> Tuple[List[Dict[str, Any]], List[ValidationIssue]]:
        """批量校验。claims 元素需含 text / evidence_ids / id(可选)。"""
        cleaned_claims: List[Dict[str, Any]] = []
        issues: List[ValidationIssue] = []
        for idx, claim in enumerate(claims):
            cid = claim.get("id", f"claim_{idx + 1}")
            text = claim.get("text", "")
            evidence = claim.get("evidence_ids", [])
            result, issue, conf = self.validate(
                text, evidence, facts, cid,
                skip_numeric_check=bool(claim.get("skip_numeric_check", False)),
            )
            if issue:
                issues.append(issue)
            if result is None:
                continue
            item = dict(claim)
            item["text"] = result
            item["confidence"] = conf
            cleaned_claims.append(item)
        return cleaned_issues_safe(cleaned=cleaned_claims), issues


def cleaned_issues_safe(cleaned: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """占位以保持 API 稳定（当前无需额外处理）。"""
    return cleaned
