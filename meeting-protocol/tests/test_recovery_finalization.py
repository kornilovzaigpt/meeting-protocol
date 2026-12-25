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

    def test_update_terminal_replay_repairs_registry_without_republishing(self):
        case = new_case(self.root)
        decide_basic(self.root, case)
        original_registry = flow.registry

        def interrupt_after_checkpoint(root, *, save=False):
            if save and load(case / "processing-state.json")["stage"] == "published":
                raise OSError("interrupted before registry write")
            return original_registry(root, save=save)

        with patch.object(flow, "registry", side_effect=interrupt_after_checkpoint):
            with self.assertRaises(OSError):
                publication.publish(self.root, case)

        original_workbook = sha256(self.root / ph.CURRENT_NAME)
        original_runs = list(flow.history(self.root))
        meeting.resume(self.root, case)
        registry = load(self.root / META / "registry/meetings.json")
        self.assertEqual("published", registry[case.name]["stage"])
        self.assertEqual(original_workbook, sha256(self.root / ph.CURRENT_NAME))
        self.assertEqual(original_runs, flow.history(self.root))
        self.assertEqual([], publication.verify_project(self.root)["unfinished"])

    def test_text_terminal_replay_repairs_dictionary_and_registry(self):
        signal(self.root / "test.wav")
        info = flow.start(self.root, mode="transcribe")
        case = flow.meeting_path(self.root, info["case_id"])
        listening.prepare(self.root, case)
        chunk = listening.chunks(self.root, case)["chunks"][0]
        listening.record(self.root, case, "primary", report("author", chunk, segments=[
            line(2000, 9000, "ООО Заря уточнит план.", speaker="Иванов",
                 speaker_status="tentative", speaker_basis="Назвался в записи", topic="Поручение")]))
        listening.record(self.root, case, "independent", report("B", chunk, blind=True, findings=[
            dict(kind="поручение", finding="Уточнить план", start_ms=2000, end_ms=9000)]))
        listening.merge(self.root, case, {
            "boundaries": {}, "matches": {"F-chunk-001:1": "chunk-001:1"},
            "comparisons": {"chunk-001": "Совпало"}, "issues": []})
        original_registry = flow.registry

        def interrupt(root, *, save=False):
            if save and load(case / "processing-state.json")["stage"] == "transcribed":
                raise OSError("interrupted before registry and dictionary")
            return original_registry(root, save=save)

        with patch.object(flow, "registry", side_effect=interrupt):
            with self.assertRaises(OSError):
                publication.publish_text(self.root, case)

        visible = publication.verify_visible(self.root, case, only=True)
        recovered = meeting.resume(self.root, case)
        self.assertEqual(visible, recovered)
        registry = load(self.root / META / "registry/meetings.json")
        self.assertEqual("transcribed", registry[case.name]["stage"])
        people = load(self.root / META / "context/people.json")
        organizations = load(self.root / META / "context/organizations.json")
        self.assertIn("Иванов", {entry["value"] for entry in people})
        self.assertIn("ООО Заря", {entry["value"] for entry in organizations})
        self.assertFalse((self.root / ph.CURRENT_NAME).exists())
        self.assertEqual([], publication.verify_project(self.root)["unfinished"])


    def test_index_rebuild_repairs_registry_without_changing_published_content(self):
        case = new_case(self.root)
        decide_basic(self.root, case)
        original_registry = flow.registry

        def interrupt_after_checkpoint(root, *, save=False):
            if save and load(case / "processing-state.json")["stage"] == "published":
                raise OSError("interrupted before registry write")
            return original_registry(root, save=save)

        with patch.object(flow, "registry", side_effect=interrupt_after_checkpoint):
            with self.assertRaises(OSError):
                publication.publish(self.root, case)
        visible = publication.verify_visible(self.root, case)
        workbook = self.root / ph.CURRENT_NAME
        run = flow.history(self.root)[0][0]
        hashes = {path: sha256(path) for path in [workbook, run / "manifest.json", run / "before.xlsx",
                                                   run / "after.xlsx", run / "source.txt"]}
        self.assertEqual("match", publication.verify_project(self.root)["history"]["current_state"])
        self.assertEqual("ok", meeting.execute(self.root, {"action": "index"})["indexes"])
        self.assertEqual("published", load(self.root / META / "registry/meetings.json")[case.name]["stage"])
        self.assertEqual(hashes, {path: sha256(path) for path in hashes})
        self.assertEqual(visible, meeting.resume(self.root, case))
        self.assertEqual([], publication.verify_project(self.root)["unfinished"])
