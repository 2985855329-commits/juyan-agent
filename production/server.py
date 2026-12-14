"""生产 HTTP 服务（标准库实现，零第三方依赖）。

启动：python -m production.server

API（POST 需 Header: X-API-Key，GET 只读开放，适合内网部署）：
  GET  /api/health              健康检查
  GET  /api/config              非敏感配置
  GET  /api/reports             报告列表
  GET  /api/reports/<id>        报告详情（含事实/风险/待办/轨迹）
  GET  /api/stats               运行统计
  GET  /api/feedback            反馈记录
  GET  /api/suggestions         规则优化建议
  POST /api/analyze             触发分析 {"paths":[...]} 或 {"use_inbox":true}
  POST /api/feedback            提交反馈 {"item_id","item_type","verdict","comment"}
  POST /api/suggestions/apply   应用建议 {"config_key","suggested_action",...}
"""
from __future__ import annotations

import json
import os
import sys
import threading
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List
from urllib.parse import urlparse

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from agent.core import Agent
from production.config import load_config
from production.database import Database
from production.feedback import FeedbackLoop
from production.notifier import Notifier
from production.scheduler import Scheduler

CONFIG: Dict[str, Any] = load_config()
DB = Database(CONFIG.get("storage", {}).get("db_path", "output/juyang.db"))
NOTIFIER = Notifier(CONFIG)
FEEDBACK = FeedbackLoop(DB, CONFIG, os.path.join(PROJECT_ROOT, "production", "config.json"))
ANALYSIS_LOCK = threading.Lock()
SCHEDULER: Scheduler | None = None

SUPPORTED_EXT = (".txt", ".md", ".csv", ".json")


def resolve_paths(raw_paths: List[str]) -> List[str]:
    """安全校验：只允许项目目录内的已有文件，防目录穿越。"""
    resolved: List[str] = []
    root = os.path.abspath(PROJECT_ROOT)
    for raw in raw_paths or []:
        path = raw if os.path.isabs(raw) else os.path.join(root, raw)
        path = os.path.abspath(path)
        if path != root and not path.startswith(root + os.sep):
            raise ValueError(f"路径越界: {raw}")
        if not os.path.isfile(path):
            raise FileNotFoundError(f"文件不存在: {raw}")
        if not path.lower().endswith(SUPPORTED_EXT):
            raise ValueError(f"不支持的格式: {raw}")
        resolved.append(path)
    if not resolved:
        raise ValueError("paths 不能为空")
    return resolved


def run_analysis(paths: List[str]) -> str:
    """执行一次完整分析并落库。供 API 与调度器共用。"""
    with ANALYSIS_LOCK:
        agent_cfg = {
            "risk_rules": CONFIG.get("risk_rules", {}),
            "analysis": CONFIG.get("analysis", {}),
        }
        agent = Agent(
            llm_mode=CONFIG.get("analysis", {}).get("llm_mode", "mock"),
            max_steps=int(CONFIG.get("analysis", {}).get("max_steps", 12)),
            config=agent_cfg,
        )
        report, trace = agent.run(paths)
        run_id = f"run_{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"
        DB.save_report(run_id, report, trace, [os.path.relpath(p, PROJECT_ROOT) for p in paths],
                       status=trace.final_status)
        try:
            NOTIFIER.notify_report(run_id, report)
        except Exception:  # noqa: BLE001 - 通知失败不影响分析结果
            pass
        return run_id


class Handler(BaseHTTPRequestHandler):
    server_version = "JuyangAgent/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[HTTP] {self.command} {self.path} {fmt % args}")

    # ---------- 响应工具 ----------
    def _send(self, code: int, data: Any, content_type: str = "application/json") -> None:
        if content_type.startswith("application/json"):
            body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        else:
            body = data.encode("utf-8") if isinstance(data, str) else data
        self.send_response(code)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-API-Key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"请求体不是合法 JSON: {exc}") from exc

    def _authorized(self) -> bool:
        expected = CONFIG.get("service", {}).get("api_key", "")
        if not expected:
            return True
        return self.headers.get("X-API-Key") == expected

    def do_OPTIONS(self) -> None:
        self._send(200, {})

    # ---------- GET ----------
    def do_GET(self) -> None:  # noqa: C901
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                html_path = os.path.join(PROJECT_ROOT, "web", "index.html")
                with open(html_path, "r", encoding="utf-8") as fh:
                    self._send(200, fh.read(), "text/html")
            elif path == "/api/health":
                self._send(200, {
                    "status": "ok",
                    "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "version": "1.0.0",
                    "scheduler": bool(SCHEDULER and SCHEDULER._thread and SCHEDULER._thread.is_alive()),
                })
            elif path == "/api/config":
                self._send(200, {
                    "analysis": CONFIG.get("analysis", {}),
                    "risk_rules": CONFIG.get("risk_rules", {}),
                    "notifier_enabled": bool(CONFIG.get("notifier", {}).get("enabled")),
                    "scheduler": CONFIG.get("scheduler", {}),
                })
            elif path == "/api/reports":
                self._send(200, {"reports": DB.list_reports(limit=50)})
            elif path.startswith("/api/reports/"):
                run_id = path.rsplit("/", 1)[-1]
                report = DB.get_report(run_id)
                self._send(200, report) if report else self._send(404, {"error": "报告不存在"})
            elif path == "/api/stats":
                self._send(200, DB.get_stats())
            elif path == "/api/feedback":
                self._send(200, {"feedback": DB.list_feedback()})
            elif path == "/api/suggestions":
                self._send(200, {"suggestions": FEEDBACK.suggest_rule_updates()})
            elif path == "/api/scheduler/last":
                self._send(200, SCHEDULER.last_result if SCHEDULER else {})
            else:
                self._send(404, {"error": "未知路径"})
        except Exception as exc:  # noqa: BLE001
            self._send(500, {"error": f"{type(exc).__name__}: {exc}"})

    # ---------- POST ----------
    def do_POST(self) -> None:  # noqa: C901
        path = urlparse(self.path).path
        if not self._authorized():
            self._send(401, {"error": "X-API-Key 无效"})
            return
        try:
            body = self._read_json()
            if path == "/api/analyze":
                if body.get("use_inbox"):
                    inbox = CONFIG.get("storage", {}).get("inbox_dir", "data/inbox")
                    inbox_abs = os.path.join(PROJECT_ROOT, inbox)
                    paths = [os.path.join(inbox_abs, n) for n in sorted(os.listdir(inbox_abs))
                             if n.lower().endswith(SUPPORTED_EXT)] if os.path.isdir(inbox_abs) else []
                else:
                    paths = resolve_paths(body.get("paths", []))
                run_id = run_analysis(paths)
                self._send(200, {"run_id": run_id, "status": "success",
                                 "report_url": f"/api/reports/{run_id}"})
            elif path == "/api/feedback":
                result = FEEDBACK.record(
                    str(body.get("item_id", "")), str(body.get("item_type", "")),
                    str(body.get("verdict", "")), str(body.get("comment", "")),
                )
                self._send(200, result)
            elif path == "/api/suggestions/apply":
                result = FEEDBACK.apply_suggestion(body)
                self._send(200, result)
            elif path == "/api/scheduler/scan":
                if SCHEDULER is None:
                    self._send(400, {"error": "调度器未初始化"})
                else:
                    self._send(200, SCHEDULER.scan_once())
            else:
                self._send(404, {"error": "未知路径"})
        except (ValueError, FileNotFoundError) as exc:
            self._send(400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            self._send(500, {"error": f"{type(exc).__name__}: {exc}"})


def start_server() -> None:
    global SCHEDULER
    host = CONFIG.get("service", {}).get("host", "127.0.0.1")
    port = int(CONFIG.get("service", {}).get("port", 8765))
    SCHEDULER = Scheduler(CONFIG, DB, run_analysis)
    if SCHEDULER.start():
        print(f"[Scheduler] 已启动，每 {CONFIG['scheduler'].get('interval_seconds')} 秒扫描 inbox")
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"[Server] http://{host}:{port}  (API Key: {CONFIG.get('service', {}).get('api_key', '')})")
    print("[Server] Ctrl+C 停止")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[Server] 正在停止...")
    finally:
        if SCHEDULER:
            SCHEDULER.stop()
        server.server_close()
        DB.close()


if __name__ == "__main__":
    start_server()
