"""核心链路回归测试：python -m unittest discover -s tests -v"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from agent.core import Agent
from agent.grounding import GroundingValidator
from agent.models import Fact
from agent.skills.base import SkillContext
from agent.skills.crosscheck import CrossCheckSkill
from agent.skills.ingest import DocumentIngestSkill
from agent.skills.risk import RiskDetectionSkill
from production.database import Database
from production.feedback import FeedbackLoop


class AgentPipelineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.paths = [
            os.path.join(ROOT, "data", "chat_session.txt"),
            os.path.join(ROOT, "data", "tickets.csv"),
            os.path.join(ROOT, "data", "refunds.json"),
        ]

    def test_ingest_extracts_facts_with_sources(self):
        ctx = SkillContext()
        result = DocumentIngestSkill().run(ctx, paths=self.paths)
        self.assertTrue(result.ok, result.error)
        self.assertGreaterEqual(result.data["fact_count"], 15)
        for fact in ctx.facts:
            self.assertTrue(fact.id)
            self.assertTrue(fact.source)
            self.assertTrue(fact.content)

    def test_risk_detection_requires_facts(self):
        ctx = SkillContext()
        result = RiskDetectionSkill().run(ctx)
        self.assertFalse(result.ok)
        self.assertIn("事实库为空", result.error)

    def test_configurable_threshold_changes_risk_result(self):
        base = Agent(llm_mode="mock", config={"risk_rules": {"high_amount_threshold": 1000}})
        tuned = Agent(llm_mode="mock", config={"risk_rules": {"high_amount_threshold": 999999}})
        r1, _ = base.run(self.paths)
        r2, _ = tuned.run(self.paths)
        self.assertTrue(any("高额订单" in r.type for r in r1.risks))
        self.assertFalse(any("高额订单" in r.type for r in r2.risks))

    def test_cross_check_finds_unfulfilled_refund(self):
        ctx = SkillContext()
        DocumentIngestSkill().run(ctx, paths=self.paths)
        CrossCheckSkill().run(ctx)
        titles = [f.title for f in ctx.findings]
        self.assertIn("退款承诺未见流水", titles)
        self.assertIn("工单结案后仍有投诉", titles)

    def test_full_pipeline_and_dynamic_replan(self):
        report, trace = Agent(llm_mode="mock").run(self.paths)
        self.assertTrue(trace.final_status.startswith("success"))
        self.assertTrue(any(s.get("type") == "replan" for s in trace.steps))
        self.assertGreater(len(report.risks), 0)
        self.assertGreater(len(report.todos), 0)
        self.assertEqual(len(report.validation_issues), 1)
        self.assertEqual(report.validation_issues[0].action, "drop_claim")

    def test_degraded_on_missing_files(self):
        report, trace = Agent(llm_mode="mock").run([os.path.join(ROOT, "data", "none.txt")])
        self.assertEqual(trace.final_status, "degraded")
        self.assertTrue(report.metadata.get("degraded"))


class GroundingTest(unittest.TestCase):
    def setUp(self):
        self.fact = Fact(id="f1", source="chat.txt", source_type="chat",
                         content="客户说订单延迟，金额899元")
        self.validator = GroundingValidator()

    def test_invalid_evidence_drops_claim(self):
        text, issue, conf = self.validator.validate("结论", ["fake_id"], [self.fact])
        self.assertIsNone(text)
        self.assertEqual(issue.action, "drop_claim")

    def test_unverifiable_number_marked(self):
        text, issue, conf = self.validator.validate("满意度下降至 71%", ["f1"], [self.fact])
        self.assertIn("【待核实:71%】", text)
        self.assertEqual(issue.action, "mark_unverified")
        self.assertEqual(conf, 0.5)

    def test_supported_number_passes(self):
        text, issue, conf = self.validator.validate("订单金额899元", ["f1"], [self.fact])
        self.assertIsNone(issue)
        self.assertEqual(conf, 1.0)


class StorageAndFeedbackTest(unittest.TestCase):
    def test_database_roundtrip_and_feedback(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(os.path.join(tmp, "test.db"))
            report, trace = Agent(llm_mode="mock").run([
                os.path.join(ROOT, "data", "chat_session.txt"),
                os.path.join(ROOT, "data", "tickets.csv"),
                os.path.join(ROOT, "data", "refunds.json"),
            ])
            db.save_report("run_test", report, trace, ["data/chat_session.txt"])
            detail = db.get_report("run_test")
            self.assertIsNotNone(detail)
            self.assertGreater(len(detail["risks"]), 0)
            self.assertGreater(len(detail["facts"]), 0)
            self.assertEqual(db.get_stats()["runs"], 1)

            risk_id = detail["risks"][0]["id"].split(":")[-1]
            feedback = FeedbackLoop(db, {})
            feedback.record(risk_id, "risk", "false_positive", "测试误报")
            self.assertEqual(db.get_stats()["false_positives"], 1)
            db.close()

    def test_path_hash_deduplication(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(os.path.join(tmp, "test.db"))
            from production.scheduler import Scheduler
            p = os.path.join(ROOT, "data", "chat_session.txt")
            h = Scheduler._file_hash(p)
            self.assertFalse(db.is_processed(h))
            db.mark_processed(h, p)
            self.assertTrue(db.is_processed(h))
            db.close()


if __name__ == "__main__":
    unittest.main()
