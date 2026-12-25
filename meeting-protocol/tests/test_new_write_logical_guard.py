"""New low-level publications cannot downgrade transcript identity checking."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_review import new_case, decide_basic, SKILL
import protocol_history as ph
import publication as pub
from mp_io import META, load, sha256


class NewWriteLogicalGuard(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.history = self.root / META / "history"
        self.current = self.root / ph.CURRENT_NAME

    def direct(self, book, payload, ident, day):
        source = self.root / f"{ident}.txt"
        source.write_bytes(payload)
        plan = dict(protocol_contract="1", meeting_id=ident, meeting_date=day,
                    date_basis="Confirmed independently", source_sha256=sha256(source),
                    workbook_sha256=sha256(book), operations=[], dispositions=[],
                    exceptions=[], context=[], constraints=[])
        return ph.apply_run(book, source, plan, self.root, project=True,
                            expected_current_sha256=sha256(self.current) if self.current.exists() else None)

    def test_new_direct_write_cannot_duplicate_modern_event_by_line_endings(self):
        case = new_case(self.root)
        decide_basic(self.root, case)
        pub.publish(self.root, case)
        original = ph.verified_history(self.history)[0][0]
        self.assertIn("event_identity", load(original / "manifest.json"))
        source = (original / "source.txt").read_bytes()
        changed = source.replace(b"\n", b"\r\n")
        self.assertNotEqual(source, changed)
        before = self.current.read_bytes()
        with self.assertRaisesRegex(ValueError, "different meeting"):
            self.direct(self.current, changed, "M-000002", "2031-02-02")
        self.assertEqual(before, self.current.read_bytes())
        self.assertEqual(1, len(ph.verified_history(self.history)))
        self.assertEqual(source, (original / "source.txt").read_bytes())

    def test_new_direct_noncollision_remains_allowed(self):
        case = new_case(self.root)
        decide_basic(self.root, case)
        pub.publish(self.root, case)
        result = self.direct(self.current, b"Another distinct source.\r\n",
                             "M-000002", "2031-02-02")
        self.assertEqual(2, len(ph.verified_history(self.history)))
        self.assertEqual(result, self.direct(self.current, b"Another distinct source.\r\n",
                             "M-000002", "2031-02-02"))

    def test_historical_v2_distinct_byte_sources_are_not_reinterpreted(self):
        book = self.root / "base.xlsx"
        book.write_bytes((SKILL / "assets/demo/input.xlsx").read_bytes())
        historical_check = ph._check_meeting
        # The isolated fixture emits archives using the previous wire format
        # and exact-only historical check. Reader must not reinterpret them.
        def previous_check(plan, runs, project, **kwargs):
            return historical_check(plan, runs, project)
        with patch.object(ph, "HISTORY_VERSION", 2), patch.object(ph, "_check_meeting", previous_check):
            first = self.direct(book, b"Line one.\n\nLine two.", "M-000001", "2031-02-01")
            second = self.direct(self.current, b"Line one.\r\n\r\nLine two.", "M-000002", "2031-02-02")
        before = {p: p.read_bytes() for entry in (first, second) for p in entry.iterdir()}
        self.assertEqual(2, len(ph.verified_history(self.history)))
        self.assertEqual(before, {p: p.read_bytes() for p in before})

    def test_version3_reader_rejects_unmanaged_logical_collision(self):
        book = self.root / "base.xlsx"
        book.write_bytes((SKILL / "assets/demo/input.xlsx").read_bytes())
        historical_check = ph._check_meeting
        def previous_check(plan, runs, project, **kwargs):
            return historical_check(plan, runs, project)
        with patch.object(ph, "_check_meeting", previous_check):
            self.direct(book, b"Line one.\n\nLine two.", "M-000001", "2031-02-01")
            self.direct(self.current, b"Line one.\r\n\r\nLine two.", "M-000002", "2031-02-02")
        with self.assertRaisesRegex(ValueError, "different meeting"):
            ph.verified_history(self.history)

    def test_exact_correction_of_historical_v2_collision_does_not_create_new_event(self):
        book = self.root / "base.xlsx"
        book.write_bytes((SKILL / "assets/demo/input.xlsx").read_bytes())
        historical_check = ph._check_meeting
        def previous_check(plan, runs, project, **kwargs):
            return historical_check(plan, runs, project)
        original = b"Line one.\n\nLine two."
        with patch.object(ph, "HISTORY_VERSION", 2), patch.object(ph, "_check_meeting", previous_check):
            first = self.direct(book, original, "M-000001", "2031-02-01")
            self.direct(self.current, original.replace(b"\n", b"\r\n"), "M-000002", "2031-02-02")
        source = self.root / "M-000001.txt"
        before = sha256(self.current)
        plan = dict(protocol_contract="1", meeting_id="M-000001", meeting_date="2031-02-01",
                    date_basis="Confirmed independently", source_sha256=sha256(source),
                    workbook_sha256=before, operations=[], dispositions=[],
                    exceptions=[], context=[], constraints=[], corrects_run=first.name)
        correction = ph.apply_run(self.current, source, plan, self.root, project=True,
                                  expected_current_sha256=before)
        self.assertEqual(3, len(ph.verified_history(self.history)))
        self.assertEqual(correction, ph.apply_run(self.current, source, plan, self.root, project=True,
                                                   expected_current_sha256=before))
