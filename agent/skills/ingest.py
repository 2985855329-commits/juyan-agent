"""资料解析 Skill：把零散业务资料归一化为带来源引用的原子事实。

支持格式：
- .txt / .md ：客服聊天记录（[时间] 角色: 内容）或自由文本笔记
- .csv      ：工单表
- .json     ：退款/订单等结构化记录（数组或对象）

工程要点：
- 每条 Fact 都带 source + 行号/记录号，可回溯到原文
- 实体抽取用规则实现，不依赖 LLM，因此不会"抽取幻觉"
- 手机号等敏感信息做脱敏
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
from typing import Any, Dict, List, Tuple

from ..models import Fact
from .base import Skill, SkillContext

CHAT_RE = re.compile(r"^\[?(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2})\]?\s*(客户|客服|坐席|用户)[:：]\s*(.+)$")
ORDER_RE = re.compile(r"\b(?:OD|SO|订单号?|order_id)[:=\s]*(\d{6,})\b", re.IGNORECASE)
MONEY_FIELD_RE = re.compile(r"(?:amount|金额|退款金额|price)[=:：]?\s*(?:¥|￥)?\s*(\d+(?:\.\d{1,2})?)", re.IGNORECASE)
MONEY_SYMBOL_RE = re.compile(r"(?:¥|￥)\s*(\d+(?:\.\d{1,2})?)")
MONEY_UNIT_RE = re.compile(r"(\d+(?:\.\d{1,2})?)\s*(?:元|块)")
PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")

CATEGORY_KEYWORDS = {
    "refund": ["退款", "退货", "退钱", "返还", "退单"],
    "delivery": ["物流", "快递", "发货", "未收到", "签收", "延迟", "催单"],
    "quality": ["质量", "坏了", "破损", "故障", "不能用", "瑕疵"],
    "complaint": ["投诉", "差评", "曝光", "12315", "律师", "消协", "生气", "失望"],
    "service": ["客服", "态度", "没人回", "转接", "等待", "响应"],
}


def _mask(text: str) -> str:
    return PHONE_RE.sub(lambda m: m.group(1)[:3] + "****" + m.group(1)[-4:], text)


def _extract_entities(text: str) -> Dict[str, Any]:
    entities: Dict[str, Any] = {}
    order = ORDER_RE.search(text)
    if order:
        entities["order_id"] = order.group(1)
    money = (MONEY_FIELD_RE.search(text) or MONEY_SYMBOL_RE.search(text)
             or MONEY_UNIT_RE.search(text))
    if money:
        entities["amount"] = float(money.group(1))
    phone = PHONE_RE.search(text)
    if phone:
        entities["phone_masked"] = phone.group(1)[:3] + "****" + phone.group(1)[-4:]
    cats = [cat for cat, kws in CATEGORY_KEYWORDS.items() if any(k in text for k in kws)]
    if cats:
        entities["categories"] = cats
    return entities


def _primary_category(text: str, hint: str = "") -> str:
    cats = [cat for cat, kws in CATEGORY_KEYWORDS.items() if any(k in text for k in kws)]
    if cats:
        return cats[0]
    return hint or "general"


class DocumentIngestSkill(Skill):
    name = "document_ingest"
    description = "解析 txt/md/csv/json 零散资料，抽取带来源引用的事实，并脱敏敏感信息"
    required_params = ["paths"]
    max_retries = 2

    def _execute(self, context: SkillContext, **params: Any) -> Dict[str, Any]:
        paths: List[str] = params["paths"]
        if not isinstance(paths, list) or not paths:
            raise ValueError("paths 必须是非空列表")

        facts: List[Fact] = []
        per_file: Dict[str, int] = {}
        warnings: List[str] = []

        for path in paths:
            if not os.path.isfile(path):
                warnings.append(f"文件不存在，已跳过: {path}")
                continue
            ext = os.path.splitext(path)[1].lower()
            try:
                with open(path, "r", encoding="utf-8-sig") as fh:
                    raw = fh.read()
            except UnicodeDecodeError:
                with open(path, "r", encoding="gbk", errors="replace") as fh:
                    raw = fh.read()

            if ext in (".txt", ".md"):
                new_facts = self._parse_text(raw, path)
            elif ext == ".csv":
                new_facts = self._parse_csv(raw, path)
            elif ext == ".json":
                new_facts = self._parse_json(raw, path)
            else:
                warnings.append(f"不支持的格式 {ext}，已跳过: {path}")
                continue

            facts.extend(new_facts)
            per_file[os.path.basename(path)] = len(new_facts)

        if not facts:
            raise RuntimeError("所有资料均未抽出有效事实，请检查输入文件")

        # 去重：相同来源+相同内容只保留一条
        seen = set()
        unique: List[Fact] = []
        for f in facts:
            key = (f.source, f.content)
            if key in seen:
                continue
            seen.add(key)
            unique.append(f)

        context.facts = unique
        context.set("ingest_stats", {"per_file": per_file, "warnings": warnings})
        return {
            "facts": unique,
            "fact_count": len(unique),
            "per_file": per_file,
            "warnings": warnings,
        }

    def _parse_text(self, raw: str, path: str) -> List[Fact]:
        facts: List[Fact] = []
        name = os.path.basename(path)
        for idx, line in enumerate(raw.splitlines(), start=1):
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("//"):
                continue
            m = CHAT_RE.match(line)
            if m:
                ts, role, content = m.groups()
                clean = _mask(content.strip())
                facts.append(Fact(
                    id=f"fact_{name}_{idx:04d}",
                    source=name,
                    source_type="chat",
                    content=f"[{role}] {clean}",
                    category=_primary_category(clean),
                    entities=_extract_entities(clean),
                    timestamp=ts.replace("T", " "),
                ))
            else:
                clean = _mask(line)
                facts.append(Fact(
                    id=f"fact_{name}_{idx:04d}",
                    source=name,
                    source_type="note",
                    content=clean,
                    category=_primary_category(clean),
                    entities=_extract_entities(clean),
                ))
        return facts

    def _parse_csv(self, raw: str, path: str) -> List[Fact]:
        facts: List[Fact] = []
        name = os.path.basename(path)
        reader = csv.DictReader(io.StringIO(raw))
        for idx, row in enumerate(reader, start=2):
            parts = [f"{k}={_mask(str(v))}" for k, v in row.items() if v not in (None, "")]
            content = "工单记录 " + "，".join(parts)
            joined = content
            facts.append(Fact(
                id=f"fact_{name}_{idx:04d}",
                source=name,
                source_type="ticket",
                content=content,
                category=_primary_category(joined, hint="service"),
                entities=_extract_entities(joined),
                timestamp=row.get("created_at") or row.get("created") or None,
            ))
        return facts

    def _parse_json(self, raw: str, path: str) -> List[Fact]:
        facts: List[Fact] = []
        name = os.path.basename(path)
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{name} 不是合法 JSON: {exc}") from exc
        records = payload if isinstance(payload, list) else [payload]
        for idx, rec in enumerate(records, start=1):
            if not isinstance(rec, dict):
                rec = {"value": rec}
            parts = [f"{k}={_mask(str(v))}" for k, v in rec.items()]
            content = "结构化记录 " + "，".join(parts)
            facts.append(Fact(
                id=f"fact_{name}_{idx:04d}",
                source=name,
                source_type="refund" if "refund" in name.lower() else "record",
                content=content,
                category=_primary_category(content, hint="refund"),
                entities=_extract_entities(content),
                timestamp=rec.get("date") or rec.get("created_at") or None,
            ))
        return facts
