"""告警推送：企业微信 / 飞书 Webhook。

设计原则：通知失败绝不阻断分析主流程，只记录结果。
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Dict, List

PAYLOADS = {
    "wecom": lambda text: {"msgtype": "text", "text": {"content": text}},
    "feishu": lambda text: {"msg_type": "text", "content": {"text": text}},
}


class Notifier:
    def __init__(self, config: Dict[str, Any]):
        self.cfg = config.get("notifier", {}) or {}

    def send(self, text: str) -> Dict[str, Any]:
        if not self.cfg.get("enabled"):
            return {"sent": 0, "skipped": True, "results": []}

        results: List[Dict[str, Any]] = []
        for channel in ("wecom", "feishu"):
            webhook = self.cfg.get(f"{channel}_webhook", "")
            if not webhook:
                continue
            payload = PAYLOADS[channel](text)
            req = urllib.request.Request(
                webhook,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=8) as resp:
                    body = resp.read().decode("utf-8", errors="ignore")[:200]
                results.append({"channel": channel, "ok": True, "response": body})
            except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError) as exc:
                results.append({"channel": channel, "ok": False, "error": str(exc)[:200]})
            except Exception as exc:  # noqa: BLE001
                results.append({"channel": channel, "ok": False, "error": str(exc)[:200]})
        return {"sent": sum(1 for r in results if r["ok"]), "skipped": False, "results": results}

    def notify_report(self, run_id: str, report: Any) -> Dict[str, Any]:
        levels = self.cfg.get("notify_levels", ["高"]) or ["高"]
        high_risks = [r for r in report.risks if r.level in levels]
        p0_todos = [t for t in report.todos if t.priority == "P0"]
        if not high_risks and not p0_todos:
            return {"sent": 0, "skipped": True, "reason": "无高等级风险"}

        lines = [f"【聚阳客服风险告警】任务 {run_id}",
                 f"高危风险 {len(high_risks)} 项，P0 待办 {len(p0_todos)} 条"]
        for risk in high_risks[:5]:
            lines.append(f"- [{risk.level}] {risk.type}: {risk.description[:80]}")
        for todo in p0_todos[:5]:
            lines.append(f"- {todo.priority} {todo.title}（{todo.owner_hint}，{todo.due_hint}）")
        return self.send("\n".join(lines))
