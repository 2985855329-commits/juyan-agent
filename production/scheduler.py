"""定时调度：扫描 inbox 目录，自动分析新增资料并归档。

零依赖守护线程实现。文件用「路径 + 修改时间 + 大小」哈希去重，
避免同一份资料被重复分析；分析失败不标记为已处理，下轮自动重试。
"""
from __future__ import annotations

import hashlib
import os
import threading
from typing import Any, Callable, Dict, List

SUPPORTED_EXT = (".txt", ".md", ".csv", ".json")


class Scheduler:
    def __init__(self, config: Dict[str, Any], database: Any,
                 callback: Callable[[List[str]], str]):
        self.cfg = config.get("scheduler", {}) or {}
        self.inbox_dir = config.get("storage", {}).get("inbox_dir", "data/inbox")
        self.database = database
        self.callback = callback
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_result: Dict[str, Any] = {}

    def start(self) -> bool:
        if not self.cfg.get("enabled"):
            return False
        if self._thread and self._thread.is_alive():
            return True
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="juyang-scheduler")
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        interval = max(30, int(self.cfg.get("interval_seconds", 300)))
        while not self._stop.wait(interval):
            try:
                self.scan_once()
            except Exception as exc:  # noqa: BLE001 - 调度线程不能死
                self.last_result = {"error": str(exc)[:200]}

    def scan_once(self) -> Dict[str, Any]:
        os.makedirs(self.inbox_dir, exist_ok=True)
        files = [
            os.path.join(self.inbox_dir, name)
            for name in sorted(os.listdir(self.inbox_dir))
            if name.lower().endswith(SUPPORTED_EXT)
        ]
        analyzed, skipped, failed = [], [], []
        for path in files:
            digest = self._file_hash(path)
            if self.database.is_processed(digest):
                skipped.append(os.path.basename(path))
                continue
            try:
                run_id = self.callback([path])
                self.database.mark_processed(digest, path)
                analyzed.append({"file": os.path.basename(path), "run_id": run_id})
            except Exception as exc:  # noqa: BLE001
                failed.append({"file": os.path.basename(path), "error": str(exc)[:160]})
        self.last_result = {"analyzed": analyzed, "skipped": skipped, "failed": failed}
        return self.last_result

    @staticmethod
    def _file_hash(path: str) -> str:
        stat = os.stat(path)
        raw = f"{os.path.abspath(path)}|{stat.st_mtime_ns}|{stat.st_size}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()
