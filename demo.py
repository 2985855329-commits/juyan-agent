#!/usr/bin/env python3
"""客服业务分析 Agent - 演示入口。

用法：
    python demo.py --mode mock                 # 离线演示（默认，无需 API Key）
    python demo.py --mode openai               # 接入 OpenAI 兼容模型
    python demo.py --mode mock --data data --out output

产物：
    output/report.json    结构化报告
    output/report.md      人类可读报告
    output/trace.json     Agent 执行轨迹（规划/重规划/工具调用/容错）
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agent.core import Agent
from agent.models import to_dict

SUPPORTED_EXT = (".txt", ".md", ".csv", ".json")


def collect_paths(data_dir: str):
    if not os.path.isdir(data_dir):
        raise FileNotFoundError(f"资料目录不存在: {data_dir}")
    paths = [
        os.path.join(data_dir, name)
        for name in sorted(os.listdir(data_dir))
        if name.lower().endswith(SUPPORTED_EXT)
    ]
    if not paths:
        raise FileNotFoundError(f"目录中没有可解析资料: {data_dir}")
    return paths


def print_console(report, trace) -> None:
    print("\n" + "=" * 72)
    print("  深圳聚阳 | 客服业务分析 Agent - 执行轨迹")
    print("=" * 72)
    print(f"LLM 模式: {trace.mode}    最终状态: {trace.final_status}")
    print(f"总耗时: {trace.metadata.get('total_elapsed_ms', 0)} ms")

    print("\n[1] 任务规划（含运行时调整）")
    for s in trace.plan:
        print(f"    #{s.step_id} {s.skill:<18} 依赖={s.depends_on or '-'}  {s.purpose}")

    print("\n[2] 执行与动态编排")
    for rec in trace.steps:
        if rec.get("type") == "replan":
            print(f"    ↳ 重规划: {rec['reason']} → 插入 {rec['inserted_skill']}")
            continue
        flag = "OK " if rec.get("ok") else "ERR"
        print(f"    [{flag}] #{rec.get('step_id')} {rec.get('skill'):<18} "
              f"{rec.get('elapsed_ms', 0):>7.1f}ms  重试={rec.get('attempts', 1)}  "
              f"{rec.get('observation', rec.get('error', ''))}")

    if trace.errors:
        print("\n[3] 容错记录")
        for err in trace.errors:
            print(f"    ! {err[:160]}")

    print("\n" + "=" * 72)
    print("  结构化报告")
    print("=" * 72)
    print(report.summary)
    print("\n关键指标:")
    for k, v in report.metrics.items():
        print(f"    {k}: {v}")

    print(f"\n风险清单 ({len(report.risks)}):")
    for r in report.risks[:12]:
        print(f"    [{r.level}] {r.type}: {r.description[:80]} (证据 {len(r.evidence_ids)} 条)")

    print(f"\n跨来源核验发现 ({len(report.findings)}):")
    for f in report.findings[:12]:
        print(f"    [{f.severity}] {f.title}: {f.detail[:90]}")

    print(f"\n待办清单 ({len(report.todos)}):")
    for t in report.todos[:15]:
        print(f"    {t.priority} {t.id} {t.title} | 负责人={t.owner_hint} | 时限={t.due_hint}")

    print(f"\n幻觉/事实校验记录 ({len(report.validation_issues)}):")
    for issue in report.validation_issues:
        print(f"    [{issue.action}] {issue.claim_id}: {issue.issue} - {issue.detail[:100]}")

    llm_val = report.metadata.get("llm_validation", {})
    if llm_val:
        print("\nLLM 输出校验:")
        print(f"    原始声明: {llm_val.get('raw_claim', '')[:100]}")
        print(f"    原始引用: {llm_val.get('raw_evidence', [])}")
        print(f"    处理动作: {llm_val.get('validation_action')}")
    print("\n")


def write_markdown(path: str, report, trace) -> None:
    lines = []
    lines.append("# 客服业务分析报告（Agent 自动生成）\n")
    lines.append(f"> LLM 模式: `{trace.mode}` | 执行状态: `{trace.final_status}` | "
                 f"耗时: {trace.metadata.get('total_elapsed_ms', 0)} ms\n")
    lines.append("## 一、执行摘要\n")
    lines.append(report.summary + "\n")
    lines.append("## 二、关键指标\n")
    lines.append("| 指标 | 数值 |\n| --- | --- |")
    for k, v in report.metrics.items():
        lines.append(f"| {k} | {v} |")
    lines.append("")

    lines.append("## 三、Agent 执行流程\n")
    lines.append("| 步骤 | 工具 | 状态 | 耗时(ms) | 重试 | 观察 |\n| --- | --- | --- | --- | --- | --- |")
    for rec in trace.steps:
        if rec.get("type") == "replan":
            lines.append(f"| - | **运行时重规划** | 插入 {rec['inserted_skill']} | - | - | {rec['reason']} |")
            continue
        lines.append(f"| #{rec.get('step_id')} | {rec.get('skill')} | "
                     f"{'成功' if rec.get('ok') else '失败'} | {rec.get('elapsed_ms', 0)} | "
                     f"{rec.get('attempts', 1)} | {rec.get('observation') or rec.get('error', '')[:80]} |")
    lines.append("")

    lines.append("## 四、风险清单\n")
    lines.append("| ID | 等级 | 类型 | 描述 | 建议 | 证据数 | 置信度 |\n| --- | --- | --- | --- | --- | --- | --- |")
    for r in report.risks:
        lines.append(f"| {r.id} | {r.level} | {r.type} | {r.description} | {r.suggestion} | "
                     f"{len(r.evidence_ids)} | {r.confidence:.2f} |")
    lines.append("")

    lines.append("## 五、跨来源核验发现\n")
    lines.append("| ID | 严重度 | 标题 | 详情 | 证据 ID |\n| --- | --- | --- | --- | --- |")
    for f in report.findings:
        lines.append(f"| {f.id} | {f.severity} | {f.title} | {f.detail} | {', '.join(f.evidence_ids)} |")
    lines.append("")

    lines.append("## 六、待办清单\n")
    lines.append("| ID | 优先级 | 事项 | 建议负责人 | 时限 | 依据 |\n| --- | --- | --- | --- | --- | --- |")
    for t in report.todos:
        lines.append(f"| {t.id} | {t.priority} | {t.title} | {t.owner_hint} | {t.due_hint} | {t.reason} |")
    lines.append("")

    lines.append("## 七、事实校验与幻觉处理\n")
    if report.validation_issues:
        lines.append("| 声明 ID | 问题 | 详情 | 处理动作 |\n| --- | --- | --- | --- |")
        for i in report.validation_issues:
            lines.append(f"| {i.claim_id} | {i.issue} | {i.detail} | `{i.action}` |")
    else:
        lines.append("未发现需要降级的内容。")
    llm_val = report.metadata.get("llm_validation", {})
    if llm_val:
        lines.append("\nLLM 输出校验详情：\n")
        lines.append(f"- 模型原始声明：{llm_val.get('raw_claim', '')}")
        lines.append(f"- 模型引用事实 ID：{llm_val.get('raw_evidence', [])}")
        lines.append(f"- 校验动作：`{llm_val.get('validation_action')}`")
        lines.append(f"- 置信度：{llm_val.get('confidence', 0)}")
    lines.append("")

    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


def main() -> int:
    parser = argparse.ArgumentParser(description="客服业务分析 Agent Demo")
    parser.add_argument("--mode", default="mock", choices=["mock", "openai"], help="LLM 模式")
    parser.add_argument("--data", default="data", help="零散业务资料目录")
    parser.add_argument("--out", default="output", help="输出目录")
    args = parser.parse_args()

    try:
        paths = collect_paths(args.data)
    except FileNotFoundError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    print(f"输入资料: {[os.path.basename(p) for p in paths]}")
    print(f"LLM 模式: {args.mode}")

    try:
        agent = Agent(llm_mode=args.mode)
        report, trace = agent.run(paths)
    except Exception as exc:  # noqa: BLE001
        print(f"[ERROR] Agent 运行失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "report.json"), "w", encoding="utf-8") as fh:
        json.dump(to_dict(report), fh, ensure_ascii=False, indent=2)
    with open(os.path.join(args.out, "trace.json"), "w", encoding="utf-8") as fh:
        json.dump(to_dict(trace), fh, ensure_ascii=False, indent=2)
    write_markdown(os.path.join(args.out, "report.md"), report, trace)

    print_console(report, trace)
    print(f"产物已写入: {os.path.abspath(args.out)}/report.json, report.md, trace.json")
    return 0 if trace.final_status.startswith("success") else 1


if __name__ == "__main__":
    sys.exit(main())
