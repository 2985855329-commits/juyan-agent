"""风险识别 Skill：规则引擎为主，LLM 仅做补充判断。

所有风险必须携带 evidence_ids，指向事实库中的原始事实；
无法定位到事实的"风险"一律丢弃，从源头抑制幻觉。
"""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from typing import Any, Dict, List

from ..llm import BaseLLM, parse_json_loose
from ..models import Fact, Risk
from .base import Skill, SkillContext

ESCALATION_WORDS = ["投诉", "曝光", "12315", "律师", "消协", "差评", "媒体"]
NEGATIVE_WORDS = ["生气", "失望", "太差", "愤怒", "无语", "受不了", "几次了"]
NO_REPLY_WORDS = ["没人回", "没人理", "一直等", "没有回复", "不回复", "等多久", "超时"]
REFUND_PROMISE_WORDS = ["给你退款", "为您退款", "安排退款", "会退款", "退款申请", "已提交退款"]


def _parse_dt(value: str):
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d", "%Y/%m/%d %H:%M"):
        try:
            return datetime.strptime(value.strip(), fmt)
        except (ValueError, TypeError):
            continue
    return None


class RiskDetectionSkill(Skill):
    name = "risk_detection"
    description = "基于事实库识别客诉升级、响应超时、重复反馈、高额订单、退款承诺等风险"
    required_params = []
    max_retries = 2

    def __init__(self, llm: BaseLLM | None = None):
        self.llm = llm

    def _execute(self, context: SkillContext, **params: Any) -> Dict[str, Any]:
        facts: List[Fact] = context.facts
        if not facts:
            raise RuntimeError("事实库为空，请先调用 document_ingest")

        rules = context.config.get("risk_rules", {}) or {}
        escalation_words = rules.get("escalation_words", ESCALATION_WORDS)
        noreply_words = rules.get("no_reply_words", NO_REPLY_WORDS)
        negative_words = rules.get("negative_words", NEGATIVE_WORDS)
        promise_words = rules.get("refund_promise_words", REFUND_PROMISE_WORDS)
        gap_hours = float(rules.get("session_gap_hours", 12))
        repeat_threshold = int(rules.get("repeat_threshold", 2))
        high_amount = float(rules.get("high_amount_threshold", 1000))

        risks: List[Risk] = []
        seq = 0

        def add(level, rtype, desc, evidence, suggestion, confidence=1.0):
            nonlocal seq
            seq += 1
            risks.append(Risk(
                id=f"risk_{seq:03d}",
                level=level,
                type=rtype,
                description=desc,
                evidence_ids=[e for e in evidence if any(f.id == e for f in facts)],
                suggestion=suggestion,
                confidence=confidence,
            ))

        id_by_fact = {f.id: f for f in facts}

        # 规则 1：客诉升级信号
        escalation_hits = [f for f in facts if any(w in f.content for w in escalation_words)]
        if escalation_hits:
            add("高", "客诉升级", f"检测到 {len(escalation_hits)} 条含升级/投诉信号的表述，存在外部投诉或舆情扩散风险",
                [f.id for f in escalation_hits[:6]], "建议由客服主管在 2 小时内主动联系客户并给出书面处理方案")

        # 规则 2：响应超时 / 无人回复
        noreply_hits = [f for f in facts if any(w in f.content for w in noreply_words)]
        if noreply_hits:
            add("高", "响应超时", f"检测到 {len(noreply_hits)} 条客户反馈长时间未获响应",
                [f.id for f in noreply_hits[:6]], "核查会话排队与工单分配，补充高峰期值班人力")

        # 时间维度：chat 事实中相邻客服/客户消息间隔 > 阈值
        chat_facts = sorted(
            [f for f in facts if f.source_type == "chat" and f.timestamp],
            key=lambda f: f.timestamp or "",
        )
        for prev, cur in zip(chat_facts, chat_facts[1:]):
            t1, t2 = _parse_dt(prev.timestamp or ""), _parse_dt(cur.timestamp or "")
            if t1 and t2 and (t2 - t1).total_seconds() > gap_hours * 3600:
                add("中", "会话断档", f"会话在 {prev.timestamp} 至 {cur.timestamp} 之间超过 {gap_hours:g} 小时无跟进",
                    [prev.id, cur.id], "设置超时自动提醒，避免会话静默")

        # 规则 3：同一问题重复反馈
        cat_counter = Counter()
        cat_examples: Dict[str, List[str]] = {}
        for f in facts:
            if f.source_type != "chat" or "[客户]" not in f.content:
                continue
            for cat in f.entities.get("categories", []):
                cat_counter[cat] += 1
                cat_examples.setdefault(cat, []).append(f.id)
        for cat, count in cat_counter.items():
            if count >= repeat_threshold:
                add("中", f"重复反馈-{cat}", f"同一类问题（{cat}）被客户反馈 {count} 次，可能为系统性流程问题",
                    cat_examples[cat][:6], "归类复盘根因，推动产品/物流侧整改")

        # 规则 4：高额订单
        high_orders = [f for f in facts if f.entities.get("amount", 0) >= high_amount]
        if high_orders:
            add("中", "高额订单", f"检测到 {len(high_orders)} 条金额 ≥ {high_amount:g} 元的订单相关记录，需优先保障处理质量",
                [f.id for f in high_orders[:6]], "高额订单走专属通道并二次确认处理结论")

        # 规则 5：退款承诺（需与退款记录交叉核验）
        promises = [f for f in facts if any(w in f.content for w in promise_words)]
        if promises:
            add("中", "退款承诺待核验", f"客服作出 {len(promises)} 次退款承诺，需核对退款系统是否实际执行",
                [f.id for f in promises[:6]], "逐单核对退款流水，未执行的立即补办并回访")

        # 规则 6：负面情绪
        neg_hits = [f for f in facts if any(w in f.content for w in negative_words)]
        if neg_hits:
            add("低", "客户情绪负面", f"检测到 {len(neg_hits)} 条明显负面情绪表达，存在满意度下降风险",
                [f.id for f in neg_hits[:6]], "回复时先共情再给方案，避免模板化话术")

        # LLM 补充判断：仅接受带合法 evidence_ids 的输出
        if self.llm is not None and facts:
            try:
                sample = "\n".join(f"{f.id}: {f.content[:160]}" for f in facts[:30])
                prompt = (
                    "[TASK=RISK]\n以下是从客服资料中抽取的事实，每条都有 ID。\n"
                    f"{sample}\n\n"
                    "请只基于上述事实补充可能被规则遗漏的风险。严格返回 JSON："
                    '{"extra_risks":[{"level":"高|中|低","type":"...","description":"...",'
                    '"evidence_ids":["事实ID"],"suggestion":"..."}]}。'
                    "若没有补充，返回 {\"extra_risks\": []}。禁止引用不存在的事实 ID。"
                )
                parsed = parse_json_loose(self.llm.generate(
                    system="你是客服风险分析助手。只能引用给定事实 ID，不得编造。",
                    prompt=prompt,
                    json_mode=True,
                ))
                for item in parsed.get("extra_risks", [])[:5]:
                    if not isinstance(item, dict):
                        continue
                    ev = [e for e in item.get("evidence_ids", []) if e in id_by_fact]
                    if not ev:  # 无有效证据 → 丢弃
                        continue
                    add(item.get("level", "低"), item.get("type", "LLM补充风险"),
                        item.get("description", ""), ev, item.get("suggestion", ""), confidence=0.7)
            except Exception as exc:  # noqa: BLE001 - LLM 失败不影响规则结果
                context.set("risk_llm_error", str(exc))

        # 去重并按等级排序
        seen = set()
        deduped = []
        for r in risks:
            key = (r.type, tuple(r.evidence_ids))
            if key in seen:
                continue
            seen.add(key)
            deduped.append(r)
        order = {"高": 0, "中": 1, "低": 2}
        deduped.sort(key=lambda r: order.get(r.level, 9))

        context.risks = deduped
        return {
            "risks": deduped,
            "risk_count": len(deduped),
            "high_count": sum(1 for r in deduped if r.level == "高"),
            "llm_error": context.get("risk_llm_error", ""),
        }
