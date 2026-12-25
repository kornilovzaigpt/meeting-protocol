"""Regression cases for interrupted workbook-publication finalization."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_review import new_case, decide_basic
from mp_io import META, load, put, sha256
import meeting
import project_flow as flow
import protocol_history as ph
import publication as pub


class TerminalRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.first = new_case(self.root)
        decide_basic(self.root, self.first)
        pub.publish(self.root, self.first)
        self.case = new_case(self.root, "Проверить другой комплект документов.")
        decide_basic(self.root, self.case)
        self.book = self.root / ph.CURRENT_NAME
        self.global_state = self.root / META / "state.json"
        self.latest = self.root / pub.LATEST
        self.manual = self.root / META / "history/manual-summaries"

    def interrupt(self, path, *, published=False):
        original = ph.atomic_write

        def fault(target, data, **kwargs):
            original(target, data, **kwargs)
            if Path(target) == path and (not published or load(path)["stage"] == "published"):
                raise OSError("Имитирован сбой непосредственно после записи")

        with patch.object(ph, "atomic_write", side_effect=fault):
            with self.assertRaises(OSError):
                pub.publish(self.root, self.case)

    def publication_hashes(self):
        return sha256(self.book), [(p.name, sha256(p / "manifest.json")) for p, _ in flow.history(self.root)]

    def test_terminal_resume_repairs_global_pending_checkpoint_without_republishing(self):
        self.interrupt(self.case / "processing-state.json", published=True)
        self.assertEqual("published", load(self.case / "processing-state.json")["stage"])
        self.assertEqual("pending", load(self.global_state)["stage"])
        self.assertTrue(pub.pending_file(self.root, self.case).is_file())
        before = self.publication_hashes()
        report = meeting.resume(self.root, self.case)
        self.assertEqual(load(self.case / "processing-state.json"), load(self.global_state))
        self.assertFalse(pub.pending_file(self.root, self.case).exists())
        self.assertEqual(report, meeting.resume(self.root, self.case))
        self.assertEqual(before, self.publication_hashes())
        self.assertEqual([], pub.verify_project(self.root)["unfinished"])

    def test_existing_terminal_pointer_repair_after_old_resume_removed_pending(self):
        self.interrupt(self.case / "processing-state.json", published=True)
        pub.pending_file(self.root, self.case).unlink()
        before = self.publication_hashes()
        meeting.resume(self.root, self.case)
        self.assertEqual(load(self.case / "processing-state.json"), load(self.global_state))
        self.assertEqual(before, self.publication_hashes())

    def test_settled_terminal_replay_preserves_manual_workbook(self):
        from test_transitions import changed
        with patch.object(pub, "_visible", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                pub.publish(self.root, self.case)
        put(self.book, changed(self.book.read_bytes(), "Ручной отдел"))
        manual = sha256(self.book)
        original = ph.atomic_write
        terminal = self.case / "processing-state.json"

        def fault(path, data, **kwargs):
            original(path, data, **kwargs)
            if path == terminal and load(terminal)["stage"] == "published":
                raise OSError("interrupted")

        with patch.object(ph, "atomic_write", side_effect=fault):
            with self.assertRaises(OSError):
                pub.publish(self.root, self.case, keep_current=manual, basis="Ручная редакция сохранена")
        self.assertEqual("pending", load(self.global_state)["stage"])
        before = self.publication_hashes()
        meeting.resume(self.root, self.case)
        self.assertEqual(load(self.case / "processing-state.json"), load(self.global_state))
        self.assertEqual(manual, sha256(self.book))
        self.assertEqual(before, self.publication_hashes())
        self.assertEqual("modified", pub.verify_project(self.root)["history"]["current_state"])

    def test_terminal_replay_of_older_case_preserves_current_case_pointer(self):
        before = self.global_state.read_bytes()
        meeting.resume(self.root, self.first)
        self.assertEqual(before, self.global_state.read_bytes())
        self.assertEqual("decided", load(self.global_state)["stage"])

    def test_inconsistent_pending_pointer_cannot_be_overwritten(self):
        self.interrupt(self.case / "processing-state.json", published=True)
        pending = load(self.global_state)
        pending["plan_sha256"] = "0"*64
        put(self.global_state, pending)
        before = self.publication_hashes()
        with self.assertRaises(ValueError):
            meeting.resume(self.root, self.case)
        self.assertEqual(pending, load(self.global_state))
        self.assertTrue(pub.pending_file(self.root, self.case).exists())
        self.assertEqual(before, self.publication_hashes())

    def test_latest_write_replay_does_not_archive_generated_as_manual(self):
        old_hash = load(self.root / META / "last-summary.json")["sha256"]
        self.interrupt(self.latest)
        generated = self.latest.read_bytes()
        self.assertNotEqual(old_hash, sha256(self.latest))
        before = self.publication_hashes()
        report = meeting.resume(self.root, self.case)
        self.assertEqual(generated, self.latest.read_bytes())
        self.assertEqual([], list(self.manual.glob("*.md")))
        self.assertEqual(report, meeting.resume(self.root, self.case))
        self.assertEqual(before, self.publication_hashes())
        self.assertEqual(sha256(self.latest), load(self.root / META / "last-summary.json")["sha256"])

    def test_real_manual_summary_before_and_after_interrupted_latest_is_preserved(self):
        previous = "Ручной комментарий до публикации".encode()
        put(self.latest, previous)
        self.interrupt(self.latest)
        self.assertEqual(previous, (self.manual / (ph.sha256(previous) + ".md")).read_bytes())
        after = "Ручной комментарий после прерывания".encode()
        put(self.latest, after)
        meeting.resume(self.root, self.case)
        self.assertEqual({previous, after}, {p.read_bytes() for p in self.manual.glob("*.md")})
        self.assertEqual(sha256(self.latest), load(self.root / META / "last-summary.json")["sha256"])
