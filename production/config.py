"""配置管理：JSON 配置文件 + 环境变量覆盖 + 原子写入。

环境变量优先级高于配置文件，便于容器化部署时注入密钥而不改文件：
- JUYANG_LLM_MODE      mock | openai
- JUYANG_PORT          服务端口
- JUYANG_API_KEY       API 鉴权密钥
- JUYANG_DB_PATH       SQLite 路径
- JUYANG_INBOX_DIR     待分析资料投放目录
"""
from __future__ import annotations

import json
import os
import tempfile
from typing import Any, Dict

DEFAULT_CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config.json")

_ENV_OVERRIDES = {
    "JUYANG_LLM_MODE": ("analysis", "llm_mode"),
    "JUYANG_HOST": ("service", "host"),
    "JUYANG_PORT": ("service", "port"),
    "JUYANG_API_KEY": ("service", "api_key"),
    "JUYANG_DB_PATH": ("storage", "db_path"),
    "JUYANG_INBOX_DIR": ("storage", "inbox_dir"),
}


def load_config(path: str | None = None) -> Dict[str, Any]:
    cfg_path = path or DEFAULT_CONFIG_PATH
    with open(cfg_path, "r", encoding="utf-8") as fh:
        config: Dict[str, Any] = json.load(fh)

    for env_key, (section, key) in _ENV_OVERRIDES.items():
        value = os.getenv(env_key)
        if value is None or value == "":
            continue
        if env_key == "JUYANG_PORT":
            try:
                value = int(value)
            except ValueError:
                continue
        config.setdefault(section, {})[key] = value
    return config


def save_config(config: Dict[str, Any], path: str | None = None) -> None:
    """原子写入，避免反馈闭环更新配置时产生半截文件。"""
    cfg_path = path or DEFAULT_CONFIG_PATH
    directory = os.path.dirname(os.path.abspath(cfg_path))
    fd, tmp_path = tempfile.mkstemp(suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(config, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_path, cfg_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def get_risk_rules(config: Dict[str, Any]) -> Dict[str, Any]:
    """返回风险规则，缺省值保证旧版配置也能正常工作。"""
    defaults = {
        "escalation_words": ["投诉", "曝光", "12315", "律师", "消协", "差评", "媒体"],
        "no_reply_words": ["没人回", "没人理", "一直等", "没有回复", "不回复", "等多久", "超时"],
        "negative_words": ["生气", "失望", "太差", "愤怒", "无语", "受不了", "几次了"],
        "refund_promise_words": ["给你退款", "为您退款", "安排退款", "会退款", "退款申请", "已提交退款"],
        "high_amount_threshold": 1000,
        "session_gap_hours": 12,
        "repeat_threshold": 2,
    }
    defaults.update(config.get("risk_rules", {}) or {})
    return defaults
