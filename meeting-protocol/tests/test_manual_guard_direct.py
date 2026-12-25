"""A copied source cannot opt out of enabled manual-edit protection."""
import unittest
from unittest.mock import patch
import test_manual_guard as guard
import test_history_index as hist
from mp_io import put, load, TEXT
import project_flow as flow
import protocol_history as ph
import publication
import review


class DirectGuard(unittest.TestCase):
    def setUp(self):
        self.fixture = guard.ManualGuard()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def reject_direct(self, case, manual):
        x = self.fixture
        src = x.root / "copy.txt"
        src.write_bytes((case / TEXT / "transcript.txt").read_bytes())
        runs = list(x.history.glob("run-*"))
        plan = dict(protocol_contract="1", meeting_id="M-999999", meeting_date=None,
                    workbook_sha256=ph.sha256(manual), source_sha256=ph.sha256(src.read_bytes()),
                    operations=[dict(op="UPDATE", task_id=x.task, row=x.row,
                                     values={"F": 47543, "K": "Дата не установлена"},
                                     evidence=[{"paragraph": 1, "quote": "Срок переносится на 1 марта."}], items=["T1"])],
                    dispositions=[dict(item="T1", result="APPLIED", task_id=x.task, operation="UPDATE")],
                    exceptions=[], context=[], constraints=[])
        last = ph.verified_history(x.history)[-1][1]["after_sha256"]
        if last != ph.sha256(manual):
            plan["external_basis"] = {"previous_output_sha256": last, "reason": "Подтверждена текущая редакция"}
        with self.assertRaisesRegex(ValueError, "Manual guard"):
            ph.apply_run(x.current, src, plan, x.root, project=True,
                         expected_current_sha256=ph.sha256(manual))
        self.assertEqual(manual, x.current.read_bytes())
        self.assertEqual(runs, list(x.history.glob("run-*")))

    def test_active_case_and_archived_v4_block_copied_source(self):
        x = self.fixture
        manual = x.manual(F=47500)
        case = x.start("Срок переносится на 1 марта.")
        conflicts, matching, decision = x.prepare(case, values={"F": 47543})
        self.assertEqual(1, len(conflicts))
        self.reject_direct(case, manual)
        matching["manual_conflicts"] = x.allow(conflicts)
        review.report(x.root, case, "matching", matching)
        review.decide(x.root, case, decision)
        result = publication.publish(x.root, case)
        self.assertEqual(4, load(x.history / result["run"] / "manifest.json")["history_version"])
        relocated = x.root / "saved-case"
        case.rename(relocated)
        self.reject_direct(relocated, x.current.read_bytes())

    def test_interrupted_refresh_pin_blocks_before_manifest_update(self):
        x = self.fixture
        case = guard.fixtures.new_case(x.root, "Срок переносится на 1 марта.")
        self.assertNotIn("manual_guard_version", load(case / "manifest.json"))
        manual = x.manual(F=47500)
        with patch.object(flow, "finish_transition", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                flow.refresh(x.root, case, ph.CURRENT_NAME, manual_guard=True)
        self.assertNotIn("manual_guard_version", load(case / "manifest.json"))
        self.assertEqual(1, load(case / "transition.json")["selection"]["manual_guard_version"])
        self.reject_direct(case, manual)

    def test_exact_standalone_v3_replay_remains_allowed(self):
        legacy = hist.IndexTests()
        legacy.setUp()
        self.addCleanup(legacy.doCleanups)
        run = legacy.run_change(number=77)
        plan = load(run / "decisions.json")
        put(legacy.root / "Входящие/Текст.txt", "Новое совещание.")
        flow.start(legacy.root, sources=["Входящие/Текст.txt"], manual_guard=True)
        current = legacy.current.read_bytes()
        self.assertEqual(run, ph.apply_run(run / "before.xlsx", legacy.source, plan, legacy.root,
                                          project=True, expected_current_sha256=ph.sha256(current)))
        self.assertEqual(current, legacy.current.read_bytes())


if __name__ == "__main__":
    unittest.main()
