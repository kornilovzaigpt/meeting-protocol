"""Verification notices incomplete receipts and missing transition origin."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import test_recovery_finalization_replay as replay_fixture
from test_review import new_case, decide_basic
from test_transitions import changed
from mp_io import put, load, META, PUBLICATION, sha256
import project_flow as flow
import publication
import meeting
import vocabulary

class RecoveryVerifyIntegrity(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_text_receipt_pending_is_reported_then_completed(self):
        f = replay_fixture.FinalizationReplay()
        f.setUp()
        self.addCleanup(f.doCleanups)
        case = f.accepted_text_case()
        with patch.object(vocabulary, "build", side_effect=OSError("interrupted finalization")):
            with self.assertRaises(OSError):
                publication.publish_text(f.root, case)
        report = publication.verify_project(f.root)
        self.assertIn(case.name, report["unfinished"])
        self.assertEqual([case.name], report["pending_finalization"])
        meeting.resume(f.root, case)
        report = publication.verify_project(f.root)
        self.assertEqual([], report["pending_finalization"])
        self.assertNotIn(case.name, report["unfinished"])
        receipt = case / PUBLICATION / "text-finalization-complete.json"
        bad = load(receipt)
        bad["archive_sha256"] = "0"*64
        put(receipt, bad)
        with self.assertRaises(ValueError):
            publication.verify_project(f.root)

    def test_missing_transition_origin_with_completion_receipt_is_not_ignored(self):
        case = new_case(self.root)
        decide_basic(self.root, case)
        book = self.root / "План.xlsx"
        put(book, changed(book.read_bytes(), "Новый ответственный"))
        result = flow.refresh(self.root, case, book.name)
        archive = self.root / result["archive"]
        self.assertTrue((archive / "completed.json").is_file())
        h = sha256(book)
        (archive / "transition.json").unlink()
        with self.assertRaises(ValueError):
            publication.verify_project(self.root)
        self.assertEqual(h, sha256(book))
