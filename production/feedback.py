"""人工反馈闭环：把"误报"转化为可执行的规则优化建议。

流程：
  1. 用户对报告中的风险/待办标记「有效 / 误报」
  2. 统计各风险类型的误报次数与占比
  3. 误报率高的类型生成调参建议（提高阈值 / 收紧关键词）
  4. 人工确认后可一键写回 config.json，下次分析生效

不自动改规则，避免单次误判导致模型/规则漂移——这是生产系统的必要克制。
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Dict, List

from .config import save_config


class FeedbackLoop:
    def __init__(self, database: Any, config: Dict[str, Any], config_path: str | None = None):
        self.database = database
        self.config = config
        self.config_path = config_path

    def record(self, item_id: str, item_type: str,
               verdict: str, comment: str = "") -> Dict[str, Any]:
        if verdict not in ("valid", "false_positive"):
            raise ValueError("verdict 必须是 valid 或 false_positive")
        if item_type not in ("risk", "todo", "finding"):
            raise ValueError("item_type 必须是 risk / todo / finding")
        fid = self.database.add_feedback(item_id, item_type, verdict, comment)
        return {"feedback_id": fid, "item_id": item_id, "verdict": verdict}

    def suggest_rule_updates(self, min_false_positives: int = 2) -> List[Dict[str, Any]]:
        """基于误报统计生成规则调整建议。"""
        feedback = self.database.list_feedback(limit=500)
        fp_items = [f for f in feedback if f["verdict"] == "false_positive"]
        if not fp_items:
            return []

        # 关联风险类型：feedback.item_id 可能是 risk_001 或 <run_id>:risk_001
        risk_type_by_id: Dict[str, str] = {}
        for row in self.database.conn.execute("SELECT id, type FROM risks").fetchall():
            short = row["id"].split(":", 1)[-1]
            risk_type_by_id[short] = row["type"]

        fp_types = Counter()
        valid_types = Counter()
        for f in feedback:
            short = f["item_id"].split(":", 1)[-1]
            rtype = risk_type_by_id.get(short)
            if not rtype:
                continue
            if f["verdict"] == "false_positive":
                fp_types[rtype] += 1
            else:
                valid_types[rtype] += 1

        suggestions = []
        for rtype, fp_count in fp_types.items():
            valid_count = valid_types.get(rtype, 0)
            ratio = fp_count / max(1, fp_count + valid_count)
            if fp_count < min_false_positives or ratio < 0.5:
                continue
            key = self._rule_key(rtype)
            action = self._action_for(rtype)
            suggestions.append({
                "risk_type": rtype,
                "false_positive_count": fp_count,
                "valid_count": valid_count,
                "false_positive_ratio": round(ratio, 2),
                "config_key": key,
                "suggested_action": action,
                "reason": f"该规则误报 {fp_count} 次、有效 {valid_count} 次，误报率 {ratio:.0%}，建议收紧判定口径",
            })
        return suggestions

    def apply_suggestion(self, suggestion: Dict[str, Any]) -> Dict[str, Any]:
        """人工确认后应用建议，写回配置文件。"""
        key = suggestion.get("config_key")
        action = suggestion.get("suggested_action")
        rules = self.config.setdefault("risk_rules", {})

        if action == "raise_amount_threshold":
            current = float(rules.get("high_amount_threshold", 1000))
            rules["high_amount_threshold"] = int(current * 1.2)
        elif action == "trim_keywords":
            # 保守做法：不做自动删除，标记为待人工复核
            return {"applied": False, "reason": "关键词调整需人工编辑 config.json"}
        elif action == "raise_repeat_threshold":
            rules["repeat_threshold"] = int(rules.get("repeat_threshold", 2)) + 1
        elif action == "increase_gap_hours":
            rules["session_gap_hours"] = float(rules.get("session_gap_hours", 12)) * 1.5
        else:
            return {"applied": False, "reason": f"未知动作: {action}"}

        save_config(self.config, self.config_path)
        return {"applied": True, "config_key": key, "new_value": rules.get(key)}

    @staticmethod
    def _rule_key(rtype: str) -> str:
        if "高额订单" in rtype:
            return "high_amount_threshold"
        if "重复反馈" in rtype:
            return "repeat_threshold"
        if "会话断档" in rtype:
            return "session_gap_hours"
        if "客诉升级" in rtype:
            return "escalation_words"
        if "响应超时" in rtype:
            return "no_reply_words"
        return "general"

    @staticmethod
    def _action_for(rtype: str) -> str:
        if "高额订单" in rtype:
            return "raise_amount_threshold"
        if "重复反馈" in rtype:
            return "raise_repeat_threshold"
        if "会话断档" in rtype:
            return "increase_gap_hours"
        if "客诉升级" in rtype or "响应超时" in rtype:
            return "trim_keywords"
        return "trim_keywords"
