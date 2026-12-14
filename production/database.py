"""SQLite 持久化层：报告归档、事实索引、反馈闭环、资料去重。

零第三方依赖，线程安全（HTTP 服务多线程访问）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional

from agent.models import to_dict


class Database:
    def __init__(self, db_path: str):
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.db_path = db_path
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        schema = """
        CREATE TABLE IF NOT EXISTS runs (
            id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            llm_mode TEXT,
            status TEXT,
            summary TEXT,
            metrics TEXT,
            paths TEXT,
            trace TEXT,
            validation_issues TEXT DEFAULT '[]',
            llm_validation TEXT DEFAULT '{}'
        );
        CREATE TABLE IF NOT EXISTS facts (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            source TEXT,
            source_type TEXT,
            content TEXT,
            category TEXT,
            entities TEXT,
            timestamp TEXT
        );
        CREATE TABLE IF NOT EXISTS risks (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            level TEXT,
            type TEXT,
            description TEXT,
            evidence_ids TEXT,
            suggestion TEXT,
            confidence REAL
        );
        CREATE TABLE IF NOT EXISTS findings (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            severity TEXT,
            title TEXT,
            detail TEXT,
            evidence_ids TEXT
        );
        CREATE TABLE IF NOT EXISTS todos (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            title TEXT,
            priority TEXT,
            owner_hint TEXT,
            due_hint TEXT,
            evidence_ids TEXT,
            reason TEXT,
            status TEXT DEFAULT 'open'
        );
        CREATE TABLE IF NOT EXISTS feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id TEXT NOT NULL,
            item_type TEXT NOT NULL,
            verdict TEXT NOT NULL,
            comment TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS processed_files (
            path_hash TEXT PRIMARY KEY,
            path TEXT,
            processed_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_facts_run ON facts(run_id);
        CREATE INDEX IF NOT EXISTS idx_risks_run ON risks(run_id);
        CREATE INDEX IF NOT EXISTS idx_todos_run ON todos(run_id);
        """
        with self._lock:
            self.conn.executescript(schema)
            # 兼容已存在的旧库：缺列时补齐，避免升级后查询失败
            columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(runs)").fetchall()}
            if "validation_issues" not in columns:
                self.conn.execute("ALTER TABLE runs ADD COLUMN validation_issues TEXT DEFAULT '[]'")
            if "llm_validation" not in columns:
                self.conn.execute("ALTER TABLE runs ADD COLUMN llm_validation TEXT DEFAULT '{}'")
            self.conn.commit()

    @staticmethod
    def _now() -> str:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _dump(value: Any) -> str:
        return json.dumps(to_dict(value), ensure_ascii=False)

    def save_report(self, run_id: str, report: Any, trace: Any,
                    paths: List[str], status: str = "success") -> None:
        """一次事务写入完整报告。ID 冲突时覆盖，便于重跑修正。"""
        now = self._now()
        with self._lock:
            cur = self.conn.cursor()
            cur.execute("BEGIN")
            try:
                cur.execute(
                    "INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (run_id, now, trace.mode, status, report.summary,
                     self._dump(report.metrics), self._dump(paths), self._dump(trace),
                     self._dump(report.validation_issues),
                     self._dump(report.metadata.get("llm_validation", {}))),
                )
                cur.execute("DELETE FROM facts WHERE run_id=?", (run_id,))
                cur.execute("DELETE FROM risks WHERE run_id=?", (run_id,))
                cur.execute("DELETE FROM findings WHERE run_id=?", (run_id,))
                cur.execute("DELETE FROM todos WHERE run_id=?", (run_id,))

                # 事实索引保留原有 ID，跨 run 可能重复，故加 run 前缀保证全局唯一
                for fact in report.metadata.get("facts_index", []):
                    cur.execute(
                        "INSERT OR REPLACE INTO facts VALUES (?,?,?,?,?,?,?,?)",
                        (f"{run_id}:{fact.get('id', '')}", run_id, fact.get("source", ""),
                         fact.get("source_type", ""), fact.get("content", ""), "",
                         "{}", ""),
                    )
                for risk in report.risks:
                    cur.execute(
                        "INSERT OR REPLACE INTO risks VALUES (?,?,?,?,?,?,?,?)",
                        (f"{run_id}:{risk.id}", run_id, risk.level, risk.type,
                         risk.description, self._dump(risk.evidence_ids),
                         risk.suggestion, risk.confidence),
                    )
                for finding in report.findings:
                    cur.execute(
                        "INSERT OR REPLACE INTO findings VALUES (?,?,?,?,?,?)",
                        (f"{run_id}:{finding.id}", run_id, finding.severity,
                         finding.title, finding.detail, self._dump(finding.evidence_ids)),
                    )
                for todo in report.todos:
                    cur.execute(
                        "INSERT OR REPLACE INTO todos VALUES (?,?,?,?,?,?,?,?,?)",
                        (f"{run_id}:{todo.id}", run_id, todo.title, todo.priority,
                         todo.owner_hint, todo.due_hint, self._dump(todo.evidence_ids),
                         todo.reason, "open"),
                    )
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

    def get_report(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self.conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["metrics"] = json.loads(result["metrics"] or "{}")
            result["paths"] = json.loads(result["paths"] or "[]")
            result["trace"] = json.loads(result["trace"] or "{}")
            result["validation_issues"] = json.loads(result.get("validation_issues") or "[]")
            result["llm_validation"] = json.loads(result.get("llm_validation") or "{}")
            result["risks"] = [self._row_dict(r) for r in self.conn.execute(
                "SELECT * FROM risks WHERE run_id=?", (run_id,)).fetchall()]
            result["findings"] = [self._row_dict(r) for r in self.conn.execute(
                "SELECT * FROM findings WHERE run_id=?", (run_id,)).fetchall()]
            result["todos"] = [self._row_dict(r) for r in self.conn.execute(
                "SELECT * FROM todos WHERE run_id=?", (run_id,)).fetchall()]
            result["facts"] = [self._row_dict(r) for r in self.conn.execute(
                "SELECT * FROM facts WHERE run_id=?", (run_id,)).fetchall()]
            for key in ("risks", "findings", "todos"):
                for item in result[key]:
                    item["evidence_ids"] = json.loads(item.get("evidence_ids") or "[]")
            return result

    def list_reports(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT id, created_at, llm_mode, status, summary FROM runs "
                "ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            return [self._row_dict(r) for r in rows]

    def add_feedback(self, item_id: str, item_type: str,
                     verdict: str, comment: str = "") -> int:
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO feedback (item_id,item_type,verdict,comment,created_at) "
                "VALUES (?,?,?,?,?)",
                (item_id, item_type, verdict, comment, self._now()),
            )
            self.conn.commit()
            if item_type == "todo" and verdict in ("valid", "false_positive"):
                self.conn.execute(
                    "UPDATE todos SET status=? WHERE id=? OR id LIKE ?",
                    ("confirmed" if verdict == "valid" else "dismissed", item_id, f"%:{item_id}"),
                )
                self.conn.commit()
            return int(cur.lastrowid)

    def list_feedback(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM feedback ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [self._row_dict(r) for r in rows]

    def mark_processed(self, path_hash: str, path: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO processed_files VALUES (?,?,?)",
                (path_hash, path, self._now()),
            )
            self.conn.commit()

    def is_processed(self, path_hash: str) -> bool:
        with self._lock:
            return self.conn.execute(
                "SELECT 1 FROM processed_files WHERE path_hash=?", (path_hash,)).fetchone() is not None

    def get_stats(self) -> Dict[str, Any]:
        with self._lock:
            def count(table: str, where: str = "") -> int:
                sql = f"SELECT COUNT(*) FROM {table}" + (f" WHERE {where}" if where else "")
                return int(self.conn.execute(sql).fetchone()[0])
            return {
                "runs": count("runs"),
                "facts": count("facts"),
                "risks": count("risks"),
                "todos": count("todos"),
                "open_todos": count("todos", "status='open'"),
                "findings": count("findings"),
                "feedback": count("feedback"),
                "false_positives": count("feedback", "verdict='false_positive'"),
                "processed_files": count("processed_files"),
            }

    @staticmethod
    def _row_dict(row: sqlite3.Row) -> Dict[str, Any]:
        return dict(row)

    def close(self) -> None:
        with self._lock:
            self.conn.close()
