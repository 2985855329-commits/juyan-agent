"""LLM 抽象层。

- MockLLM：零依赖、离线确定性输出，用于演示与自动化测试。
  它会"故意"在报告阶段产生一条无证据的结论，用来演示幻觉校验器的拦截效果。
- OpenAICompatLLM：通过标准库 urllib 调用任意 OpenAI 兼容接口，无需安装 SDK。

切换方式：设置环境变量 AGENT_LLM=openai 并提供 OPENAI_API_KEY / OPENAI_BASE_URL / OPENAI_MODEL。
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from typing import Any, Dict, Optional


class BaseLLM(ABC):
    """统一生成接口。"""

    name = "base"

    @abstractmethod
    def generate(self, system: str, prompt: str, json_mode: bool = False) -> str:
        raise NotImplementedError


class MockLLM(BaseLLM):
    """离线确定性 LLM。

    通过识别 prompt 中的任务标记返回结构化 JSON：
    - [TASK=PLAN]   返回执行计划
    - [TASK=RISK]   返回补充风险判断
    - [TASK=REPORT] 返回报告草稿（含一条幻觉结论）
    """

    name = "mock"

    def generate(self, system: str, prompt: str, json_mode: bool = False) -> str:
        if "[TASK=PLAN]" in prompt:
            return json.dumps({
                "steps": [
                    {"skill": "document_ingest", "purpose": "解析全部零散资料并抽取带来源的事实"},
                    {"skill": "risk_detection", "purpose": "基于事实库识别客服风险"},
                    {"skill": "report_compose", "purpose": "汇总生成报告与待办并执行事实校验"},
                ],
                "rationale": "先抽取事实再分析，保证结论可回溯；报告最后执行。若风险识别发现高危项，Agent 将在运行时自主插入 cross_check 做交叉核验。",
            }, ensure_ascii=False)
        if "[TASK=RISK]" in prompt:
            return json.dumps({
                "extra_risks": [],
                "note": "规则引擎已覆盖主要风险，本次未发现需追加的风险。",
            }, ensure_ascii=False)
        if "[TASK=REPORT]" in prompt:
            # 故意编造一条没有证据支撑的结论：幻觉样本。
            # 期望被 grounding 校验器拦截并降级为"待核实"。
            return json.dumps({
                "summary_hint": "本期客服资料存在多起高优先级客诉，建议优先处理退款与超时问题。",
                "tone": "中性、可复核",
                "unsupported_claim": {
                    "text": "本周客服满意度已下降至 71%，主要受物流延迟影响。",
                    "evidence_ids": ["fact_NOT_EXIST_999"],
                    "reason": "演示用：模型编造的满意度数字与不存在的事实引用",
                },
            }, ensure_ascii=False)
        return json.dumps({"ok": True, "echo": prompt[:120]}, ensure_ascii=False)


class OpenAICompatLLM(BaseLLM):
    """使用标准库调用 OpenAI 兼容 Chat Completions API。"""

    name = "openai-compatible"

    def __init__(self, api_key: Optional[str] = None, base_url: Optional[str] = None,
                 model: Optional[str] = None, timeout: int = 60):
        self.api_key = api_key or os.getenv("OPENAI_API_KEY", "")
        self.base_url = (base_url or os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")).rstrip("/")
        self.model = model or os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        self.timeout = timeout
        if not self.api_key:
            raise ValueError("OPENAI_API_KEY 未设置，无法使用在线 LLM 模式")

    def generate(self, system: str, prompt: str, json_mode: bool = False) -> str:
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.1,          # 低温度抑制发散
            "max_tokens": 2000,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        req = urllib.request.Request(
            url=f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            return body["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="ignore")[:300]
            raise RuntimeError(f"LLM HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"LLM 网络错误: {exc.reason}") from exc


def build_llm(mode: Optional[str] = None) -> BaseLLM:
    """工厂方法：根据环境变量或显式参数选择 LLM。"""
    mode = (mode or os.getenv("AGENT_LLM", "mock")).lower()
    if mode in ("mock", "offline", "test"):
        return MockLLM()
    if mode in ("openai", "api", "online"):
        return OpenAICompatLLM()
    raise ValueError(f"未知 AGENT_LLM 模式: {mode}")


def parse_json_loose(text: str) -> Dict[str, Any]:
    """容错解析 LLM 输出：剥离 markdown 代码块、截取首个完整 JSON 对象。"""
    if not text:
        return {}
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.MULTILINE)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    start = cleaned.find("{")
    if start < 0:
        return {}
    depth = 0
    in_str = False
    escaped = False
    for i in range(start, len(cleaned)):
        ch = cleaned[i]
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(cleaned[start:i + 1])
                except json.JSONDecodeError:
                    return {}
    return {}
