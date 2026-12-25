"""Successor-chain integrity and repeated interruption in disposable projects."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_review import new_case, decide_basic
from test_transitions import changed
from mp_io import put, load, ITEMS, INPUT, TEXT, sha256, digest
import project_flow as flow
import meeting


class SuccessorIntegrity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.case = new_case(self.root)
        decide_basic(self.root, self.case)
        self.book = self.root / "План.xlsx"
        put(self.book, changed(self.book.read_bytes(), "Редакция 1"))
        with patch.object(flow, "attach_book", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                flow.refresh(self.root, self.case, self.book.name)
        self.active = self.case / "transition.json"
        self.origin = load(self.active)
        self.archive = self.case / "previous-bases" / self.origin["version"]

    def interrupt_successor(self, value):
        put(self.book, value)
        real_put = flow.put

        def interrupted(path, content, **kwargs):
            if path == self.active:
                raise OSError("interrupted pointer")
            return real_put(path, content, **kwargs)

        with patch.object(flow, "put", side_effect=interrupted):
            with self.assertRaises(OSError):
                flow.refresh(self.root, self.case, self.book.name)

    def test_return_to_original_selection_after_interruption(self):
        first = self.book.read_bytes()
        original_archive = (self.archive / "transition.json").read_bytes()
        self.interrupt_successor(changed(first, "Редакция 2"))
        self.interrupt_successor(first)
        meeting.resume(self.root, self.case)
        self.assertEqual(sha256(self.book), flow.ensure_inputs(self.root, self.case)["workbook_sha256"])
        self.assertFalse(self.active.exists())
        self.assertEqual(original_archive, (self.archive / "transition.json").read_bytes())
        self.assertEqual(2, len(list(self.archive.glob("successor-*.json"))))
        flow.verify_previous(self.case, self.archive)

    def test_resume_after_attached_book_before_checkpoint(self):
        newest = changed(self.book.read_bytes(), "Редакция после сбоя")
        put(self.book, newest)
        source = sha256(self.case / TEXT / "transcript.txt")
        with patch.object(flow, "checkpoint", side_effect=OSError("interrupted checkpoint")):
            with self.assertRaises(OSError):
                flow.refresh(self.root, self.case, self.book.name)
        self.assertEqual(sha256(self.book), flow.ensure_inputs(self.root, self.case)["workbook_sha256"])
        self.assertTrue(self.active.exists())
        meeting.resume(self.root, self.case)
        self.assertFalse(self.active.exists())
        self.assertEqual(source, sha256(self.case / TEXT / "transcript.txt"))
        flow.verify_previous(self.case, self.archive)

    def test_resume_after_partial_attach_before_manifest(self):
        put(self.book, changed(self.book.read_bytes(), "Промежуточная редакция"))
        old = flow.ensure_inputs(self.root, self.case)["workbook_sha256"]
        real_put = flow.put

        def interrupted(path, content, **kwargs):
            if path == self.case / "manifest.json":
                raise OSError("interrupted manifest")
            return real_put(path, content, **kwargs)

        with patch.object(flow, "put", side_effect=interrupted):
            with self.assertRaises(OSError):
                flow.refresh(self.root, self.case, self.book.name)
        self.assertEqual(old, flow.ensure_inputs(self.root, self.case)["workbook_sha256"])
        self.assertTrue((self.case / INPUT / "rows.json").exists())
        meeting.resume(self.root, self.case)
        self.assertEqual(sha256(self.book), flow.ensure_inputs(self.root, self.case)["workbook_sha256"])
        flow.verify_previous(self.case, self.archive)

    def test_resume_before_first_archive_folder_rename(self):
        root = self.root / "different"
        root.mkdir()
        case = new_case(root)
        decide_basic(root, case)
        book = root / "План.xlsx"
        put(book, changed(book.read_bytes(), "Редакция перед переносом"))
        src = sha256(case / TEXT / "transcript.txt")
        real_rename = Path.rename

        def interrupted(path, target):
            if path == case / ITEMS:
                raise OSError("interrupted rename")
            return real_rename(path, target)

        with patch.object(Path, "rename", autospec=True, side_effect=interrupted):
            with self.assertRaises(OSError):
                flow.refresh(root, case, book.name)
        self.assertTrue((case / "transition.json").exists())
        self.assertTrue((case / ITEMS).exists())
        meeting.resume(root, case)
        self.assertFalse((case / "transition.json").exists())
        self.assertEqual(src, sha256(case / TEXT / "transcript.txt"))
        self.assertEqual(sha256(book), flow.ensure_inputs(root, case)["workbook_sha256"])

    def test_unlinked_active_selection_is_rejected(self):
        other = self.root / "Другая.xlsx"
        put(other, changed(self.book.read_bytes(), "Посторонняя редакция"))
        active = load(self.active)
        active["selection"].update(workbook=other.name, selected_sha256=sha256(other))
        put(self.active, active)
        with self.assertRaises(ValueError):
            meeting.resume(self.root, self.case)
        self.assertTrue(self.active.exists())

    def test_deleted_completed_successor_is_detected(self):
        self.interrupt_successor(changed(self.book.read_bytes(), "Редакция 2"))
        meeting.resume(self.root, self.case)
        tip, = self.archive.glob("successor-*.json")
        tip.unlink()
        with self.assertRaises(ValueError):
            flow.verify_previous(self.case, self.archive)

    def test_missing_receipt_for_new_completed_transition_is_detected(self):
        meeting.resume(self.root, self.case)
        (self.archive / "completed.json").unlink()
        with self.assertRaises(ValueError):
            flow.verify_previous(self.case, self.archive)

    def test_completed_pointer_recovery_does_not_reattach_changed_customer_book(self):
        real_unlink = Path.unlink

        def interrupted(path, *args, **kwargs):
            if path == self.active:
                raise OSError("interrupted removal of completed pointer")
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", autospec=True, side_effect=interrupted):
            with self.assertRaises(OSError):
                meeting.resume(self.root, self.case)
        self.assertTrue((self.archive / "completed.json").is_file())
        saved = sha256(self.book)
        put(self.book, changed(self.book.read_bytes(), "Новая ручная редакция"))
        newest = sha256(self.book)
        meeting.resume(self.root, self.case)
        self.assertFalse(self.active.exists())
        self.assertEqual(saved, flow.ensure_inputs(self.root, self.case)["workbook_sha256"])
        self.assertEqual(newest, sha256(self.book))
        flow.verify_previous(self.case, self.archive)

    def fresh_basis(self):
        root = self.root / "different"
        root.mkdir()
        case = new_case(root)
        decide_basic(root, case)
        book = root / "План.xlsx"
        put(book, changed(book.read_bytes(), "Редакция для смены основания"))
        return root, case, book

    def test_initial_active_pointer_precedes_archive_record(self):
        root, case, book = self.fresh_basis()
        real_put = flow.put

        def interrupted(path, content, **kwargs):
            if path.name == "transition.json" and "previous-bases" in path.parts:
                raise OSError("interrupted archive intent")
            return real_put(path, content, **kwargs)

        with patch.object(flow, "put", side_effect=interrupted):
            with self.assertRaises(OSError):
                flow.refresh(root, case, book.name)
        self.assertTrue((case / "transition.json").exists())
        self.assertFalse(list((case / "previous-bases").glob("*/transition.json")))
        meeting.resume(root, case)
        self.assertFalse((case / "transition.json").exists())
        self.assertEqual(sha256(book), flow.ensure_inputs(root, case)["workbook_sha256"])

    def test_interrupted_first_pointer_does_not_create_committed_orphan(self):
        root, case, book = self.fresh_basis()
        real_put = flow.put

        def interrupted(path, content, **kwargs):
            if path == case / "transition.json":
                raise OSError("interrupted first active pointer")
            return real_put(path, content, **kwargs)

        with patch.object(flow, "put", side_effect=interrupted):
            with self.assertRaises(OSError):
                flow.refresh(root, case, book.name)
        self.assertFalse((case / "transition.json").exists())
        self.assertFalse(list((case / "previous-bases").glob("*/transition.json")))
        flow.refresh(root, case, book.name)
        self.assertEqual(sha256(book), flow.ensure_inputs(root, case)["workbook_sha256"])

    def test_edited_successor_is_rejected(self):
        self.interrupt_successor(changed(self.book.read_bytes(), "Редакция 2"))
        path, = self.archive.glob("successor-*.json")
        record = load(path)
        record["transition"]["reason"] = "Подмена"
        put(path, record)
        active = self.active.read_bytes()
        with self.assertRaises(ValueError):
            meeting.resume(self.root, self.case)
        self.assertEqual(active, self.active.read_bytes())

    def test_conflicting_successor_is_rejected_even_with_valid_digest(self):
        self.interrupt_successor(changed(self.book.read_bytes(), "Редакция 2"))
        path, = self.archive.glob("successor-*.json")
        record = load(path)
        other = self.root / "Другая.xlsx"
        put(other, changed(self.book.read_bytes(), "Редакция 3"))
        record["transition"]["selection"].update(workbook=other.name, selected_sha256=sha256(other))
        put(self.archive / ("successor-" + digest(record) + ".json"), record)
        with self.assertRaises(ValueError):
            meeting.resume(self.root, self.case)
        self.assertTrue(self.active.exists())

    def test_transcript_map_is_verified_before_replay(self):
        self.interrupt_successor(changed(self.book.read_bytes(), "Редакция 2"))
        mapping = self.case / TEXT / "merged-transcript.json"
        # Corrupt source map without touching the actual transcript text.
        put(mapping, [])
        with self.assertRaises(ValueError):
            meeting.resume(self.root, self.case)
        self.assertTrue(self.active.exists())


if __name__ == "__main__":
    unittest.main()
