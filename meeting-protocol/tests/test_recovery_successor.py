"""Fault injection demonstrating recovery defects in main. Disposable fixtures.

Run: python -B -m unittest discover -s meeting-protocol/tests -p "test_recovery_*.py" -v
Expected on unmodified main: three failing acceptance tests.
"""
from pathlib import Path
import tempfile
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "meeting-protocol" / "tests"))

from test_review import new_case, decide_basic
from test_transitions import changed, signal, line, report
from mp_io import put, load, META, TEXT, sha256
import project_flow as flow
import protocol_history as ph
import publication
import meeting
import listening


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_interruption_between_superseding_transition_copies_is_recoverable(self):
        case = new_case(self.root)
        decide_basic(self.root, case)
        book = self.root / "План.xlsx"
        source_sha = sha256(case / TEXT / "transcript.txt")
        put(book, changed(book.read_bytes(), "Редакция 1"))
        with patch.object(flow, "attach_book", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                flow.refresh(self.root, case, book.name)
        put(book, changed(book.read_bytes(), "Редакция 2"))
        newest = sha256(book)
        real_put = flow.put

        def interrupt_active_write(path, data, **kwargs):
            if path == case / "transition.json":
                raise OSError("interrupted before updating active intent")
            return real_put(path, data, **kwargs)

        with patch.object(flow, "put", side_effect=interrupt_active_write):
            with self.assertRaises(OSError):
                flow.refresh(self.root, case, book.name)

        # A proven successor may be replayed, never an arbitrary modified JSON.
        # Either resume succeeds immediately or explicit refresh succeeds.
        try:
            meeting.resume(self.root, case)
        except ValueError:
            try:
                flow.refresh(self.root, case, book.name)
            except ValueError as exc:
                self.fail(f"Neither resume nor explicit refresh recovered the intent: {exc}")
        self.assertEqual(newest, flow.ensure_inputs(self.root, case)["workbook_sha256"])
        self.assertEqual(source_sha, sha256(case / TEXT / "transcript.txt"))
        self.assertFalse((case / "transition.json").exists())
        self.assertEqual([case.name], publication.verify_project(self.root)["unfinished"])


    def _open_transition(self):
        case = new_case(self.root)
        decide_basic(self.root, case)
        book = self.root / "План.xlsx"
        put(book, changed(book.read_bytes(), "Редакция 1"))
        with patch.object(flow, "attach_book", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                flow.refresh(self.root, case, book.name)
        return case, book

    def test_unlinked_archive_selection_is_not_trusted(self):
        case, book = self._open_transition()
        intent = load(case / "transition.json")
        old_sha = flow.ensure_inputs(self.root, case)["workbook_sha256"]
        transcript_sha = sha256(case / TEXT / "transcript.txt")
        archive = case / "previous-bases" / intent["version"]
        # An alternative valid workbook has no authorized successor record.
        other = self.root / "Подмена.xlsx"
        put(other, changed(book.read_bytes(), "Посторонняя редакция"))
        intent["selection"].update(workbook=other.name, selected_sha256=sha256(other))
        put(archive / "transition.json", intent)
        with self.assertRaises(ValueError):
            meeting.resume(self.root, case)
        self.assertEqual(old_sha, flow.ensure_inputs(self.root, case)["workbook_sha256"])
        self.assertEqual(transcript_sha, sha256(case / TEXT / "transcript.txt"))
        self.assertFalse((self.root / ph.CURRENT_NAME).exists())

    def test_customer_book_changed_after_intent_never_silently_replayed(self):
        case, book = self._open_transition()
        stage = load(case / "processing-state.json")["stage"]
        old_sha = flow.ensure_inputs(self.root, case)["workbook_sha256"]
        put(book, changed(book.read_bytes(), "Новый конфликт"))
        actual_sha = sha256(book)
        with self.assertRaises(ValueError):
            meeting.resume(self.root, case)
        self.assertEqual(actual_sha, sha256(book))
        self.assertEqual(stage, load(case / "processing-state.json")["stage"])
        self.assertEqual(old_sha, flow.ensure_inputs(self.root, case)["workbook_sha256"])
        flow.refresh(self.root, case, book.name)
        self.assertEqual(actual_sha, flow.ensure_inputs(self.root, case)["workbook_sha256"])
