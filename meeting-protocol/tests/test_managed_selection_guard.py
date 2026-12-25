"""Low-level writes must honor the selected managed workbook and matcher pin."""
from pathlib import Path
import tempfile
import unittest

from test_review import new_case, decide_basic
from mp_io import put, load, META, INPUT, TEXT, sha256
import protocol_history as ph
import review


class ManagedSelectionGuard(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.case = new_case(self.root)
        # Model a previously created, identity-less managed case that has been
        # attached to a v2 workbook basis. Only this disposable fixture emulates
        # the historical wire-format; production history is never modified.
        for filename in ("manifest.json", "source-manifest.json"):
            path = self.case / filename
            value = load(path)
            value.pop("event_identity", None)
            put(path, value)
        (self.case / INPUT / "event-identity.json").unlink(missing_ok=True)
        decide_basic(self.root, self.case)
        self.plan = review.verified_plan(self.root, self.case)
        self.book = self.root / load(self.case / "manifest.json")["workbook_copy"]
        self.source = self.case / TEXT / "transcript.txt"

    def test_missing_selection_matcher_pin_detected_before_application(self):
        choice = self.case / INPUT / "selection.json"
        value = load(choice)
        self.assertEqual(2, value.pop("task_match_version"))
        put(choice, value)
        before = sha256(self.book)
        with self.assertRaises(ValueError):
            ph._managed_task_match_pin(self.root, self.plan, self.source)
        with self.assertRaises(ValueError):
            ph.apply_run(self.book, self.source, self.plan, self.root, project=True)
        self.assertEqual(before, sha256(self.book))
        self.assertFalse((self.root / ph.CURRENT_NAME).exists())

    def test_active_transition_blocks_low_level_apply(self):
        put(self.case / "transition.json", {"stage": "unfinished"})
        with self.assertRaises(ValueError):
            ph._managed_task_match_pin(self.root, self.plan, self.source)
        with self.assertRaises(ValueError):
            ph.apply_run(self.book, self.source, self.plan, self.root, project=True)
        self.assertFalse((self.root / ph.CURRENT_NAME).exists())
