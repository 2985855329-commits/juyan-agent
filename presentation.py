#!/usr/bin/env python3
"""一键演示脚本：按五个考察点分章节输出，适合投屏讲解。

用法：
    python presentation.py              # 带节奏停顿
    python presentation.py --fast       # 不停顿，适合自动化
    python presentation.py --no-color   # 无 ANSI 颜色
"""
from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agent.core import Agent

PATHS = [
    "data/chat_session.txt",
    "data/tickets.csv",
    "data/refunds.json",
]


class Printer:
    def __init__(self, fast: bool = False, color: bool = True):
        self.fast = fast
        self.color = color and sys.stdout.isatty()

    def pause(self, seconds: float = 0.8) -> None:
        if not self.fast:
            time.sleep(seconds)

    def c(self, text: str, code: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.color else text

    def title(self, num: str, title: str, subtitle: str) -> None:
        print("\n" + "=" * 78)
        print(f"  {self.c('考察点 ' + num, '1;36')}  {self.c(title, '1;37')}")
        print(f"  {subtitle}")
        print("=" * 78)
        self.pause(0.6)

    def line(self, text: str = "") -> None:
        print(text)

    def ok(self, text: str) -> None:
        print("  " + self.c("✓", "1;32") + " " + text)

    def warn(self, text: str) -> None:
        print("  " + self.c("!", "1;33") + " " + text)

    def err(self, text: str) -> None:
        print("  " + self.c("✗", "1;31") + " " + text)


def main() -> int:
    parser = argparse.ArgumentParser(description="客服业务分析 Agent 一键演示")
    parser.add_argument("--fast", action="store_true", help="不暂停")
    parser.add_argument("--no-color", action="store_true", help="禁用颜色")
    args = parser.parse_args()
    p = Printer(fast=args.fast, color=not args.no_color)

    print("\n" + "█" * 78)
    print("  深圳聚阳 · 客服业务分析 Agent —— 五考察点一键演示")
    print("  输入：3 份零散资料（会话 / 工单 / 退款流水）")
    print("█" * 78)
    p.pause(1.0)

    agent = Agent(llm_mode="mock")
    report, trace = agent.run(PATHS)

    # ---------- 考察点 1：任务规划与工具编排 ----------
    p.title("1", "任务规划与工具编排", "LLM 生成意图计划 → 白名单校验 → 依赖编排 → 执行中动态重规划")
    p.line("  初始计划：")
    for step in trace.plan:
        p.line(f"    #{step.step_id}  {step.skill:<18} 依赖={step.depends_on or '-'}")
    p.pause()
    p.line("  执行轨迹：")
    for rec in trace.steps:
        if rec.get("type") == "replan":
            p.warn(f"运行时重规划：{rec['reason']} → 插入 {rec['inserted_skill']}")
            continue
        flag = "OK " if rec.get("ok") else "ERR"
        p.line(f"    [{flag}] #{rec['step_id']} {rec['skill']:<18} "
               f"{rec['elapsed_ms']:>7.1f}ms 重试{rec['attempts']}  {rec['observation']}")
    replans = sum(1 for s in trace.steps if s.get("type") == "replan")
    p.ok(f"{len(trace.plan)} 步初始计划，实际调用 {sum(1 for s in trace.steps if s.get('type')=='execute')} 个工具，"
         f"触发 {replans} 次动态重规划")
    p.pause(1.2)

    # ---------- 考察点 2：幻觉处理 ----------
    p.title("2", "大模型幻觉处理", "代码层强制证据引用：无效 ID 整条丢弃，数字无证据则标记待核实")
    llm_val = report.metadata.get("llm_validation", {})
    if llm_val:
        p.line("  模型原始输出：")
        p.err(llm_val.get("raw_claim", ""))
        p.line(f"  引用事实 ID：{llm_val.get('raw_evidence', [])}（事实库中不存在）")
        p.pause(0.7)
        p.line("  校验器处理：")
        p.ok(f"动作 = {llm_val.get('validation_action')} · 置信度 = {llm_val.get('confidence')}")
        p.ok("该结论未进入报告正文；处理过程写入 validation_issues 可审计")
    p.line(f"  本轮共拦截 {len(report.validation_issues)} 条不可信结论")
    p.pause(1.2)

    # ---------- 考察点 3：业务理解 ----------
    p.title("3", "业务理解 · 跨来源矛盾", "单看一份资料发现不了的问题：承诺、流水、工单状态交叉比对")
    for f in report.findings:
        level = self_mark(f.severity)
        p.line(f"  [{level}] {f.title}")
        p.line(f"        {f.detail[:100]}")
        p.line(f"        证据：{', '.join(f.evidence_ids[:3])}")
        p.pause(0.35)
    p.ok(f"发现 {len(report.findings)} 项跨来源矛盾，其中高危 "
         f"{sum(1 for f in report.findings if f.severity == '高')} 项")
    p.pause(1.2)

    # ---------- 考察点 4：任务规划输出 → 风险与待办 ----------
    p.title("4", "结构化输出 · 风险与待办", "所有结论带证据 ID；待办含优先级、负责人、处理时限")
    high = [r for r in report.risks if r.level == "高"]
    p.line(f"  风险 {len(report.risks)} 项（高 {len(high)} / 中 "
           f"{sum(1 for r in report.risks if r.level=='中')} / 低 "
           f"{sum(1 for r in report.risks if r.level=='低')}）")
    for r in high[:4]:
        p.line(f"    [高] {r.type}: {r.description[:70]}")
    p.pause(0.7)
    p.line(f"  待办 {len(report.todos)} 条：")
    for t in report.todos[:5]:
        p.line(f"    {t.priority} {t.title} → {t.owner_hint} / {t.due_hint}")
    p.ok("输出为 JSON + Markdown 双格式，可直接对接工单/消息系统")
    p.pause(1.2)

    # ---------- 考察点 5：工程落地思维 ----------
    p.title("5", "工程落地 · 容错与可观测", "工具重试、降级、白名单、路径安全；全链路轨迹可回放")
    p.line("  容错实测：")
    bad_report, bad_trace = Agent(llm_mode="mock").run(["data/not_exist.txt"])
    p.line(f"    输入不存在的文件 → 状态 {bad_trace.final_status}，错误 {len(bad_trace.errors)} 条，"
           f"输出降级报告而非崩溃")
    p.line("    工具异常自动重试 2 次；LLM 失败回退规则；未注册工具被白名单剔除")
    p.line("  可观测性：")
    p.line(f"    完整轨迹 {len(trace.steps)} 步，耗时 {trace.metadata.get('total_elapsed_ms')} ms，"
           f"工具 {trace.metadata.get('tools_available')}")
    p.ok("事实库每条带来源；结论可一键回溯到原始文件")
    p.pause(1.0)

    print("\n" + "█" * 78)
    print("  演示结束")
    print("  报告：output/report.json · output/report.md · output/trace.json")
    print("  服务：python -m production.server → http://127.0.0.1:8765")
    print("█" * 78 + "\n")
    return 0


def self_mark(level: str) -> str:
    return {"高": "高", "中": "中", "低": "低"}.get(level, level)


if __name__ == "__main__":
    sys.exit(main())
