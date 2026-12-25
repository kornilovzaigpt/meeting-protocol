"""Replay must not overwrite context of newer work. Synthetic inputs only."""
from pathlib import Path
import tempfile
import sys
import unittest
from unittest.mock import patch

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))
from test_review import new_case, decide_basic
from test_transitions import changed, signal, line, report
from mp_io import put, load, META, INPUT, sha256
import project_flow as flow
import protocol_history as ph
import publication
import meeting
import listening
import vocabulary


class FinalizationReplay(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.people = self.root / META / "context/people.json"
        self.orgs = self.root / META / "context/organizations.json"

    def accepted_text_case(self):
        audio = self.root / "test.wav"
        signal(audio)
        info = flow.start(self.root, mode="transcribe", sources=[audio.name])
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
        return case

    def test_completed_text_replay_does_not_remove_new_active_owner(self):
        # Establish an archive distinct from the current manually revised book.
        baseline = new_case(self.root)
        decide_basic(self.root, baseline)
        publication.publish(self.root, baseline)
        text_case = self.accepted_text_case()
        archived = publication.publish_text(self.root, text_case)

        current = self.root / ph.CURRENT_NAME
        put(current, changed(current.read_bytes(), "Новый ответственный в активной книге"))
        source = self.root / "next.txt"
        put(source, "Проверить другую схему.")
        active = flow.start(self.root, workbook=current.name, sources=[source.name])
        active_case = flow.meeting_path(self.root, active["case_id"])
        owner = "Новый ответственный в активной книге"
        self.assertIn(owner, {e["value"] for e in load(self.people)})
        context = active_case / INPUT / "context.json"
        self.assertIn(owner, {e["value"] for e in load(context)["people"]})
        page = self.root / "Справочники/Участники проекта.md"
        put(page, page.read_text(encoding="utf-8") + "\nМоя ручная заметка\n")
        original = {p: sha256(p) for p in (current, context, self.people, page)}

        self.assertEqual(archived, meeting.resume(self.root, text_case))
        self.assertEqual(archived, meeting.resume(self.root, text_case))
        self.assertIn(owner, {e["value"] for e in load(self.people)})
        self.assertEqual(original, {p: sha256(p) for p in original})
        self.assertEqual("transcript_ready", load(active_case / "processing-state.json")["stage"])

    def test_text_replay_restores_pending_dictionary_and_preserves_manual_note(self):
        text_case = self.accepted_text_case()
        page = self.root / "Справочники/Участники проекта.md"
        note = "Моя ручная заметка"
        put(page, page.read_text(encoding="utf-8") + "\n" + note + "\n")
        real_build = vocabulary.build
        def fail(root, book, runs, **kwargs):
            raise OSError("падение после registry, перед vocabulary")
        with patch.object(vocabulary, "build", side_effect=fail):
            with self.assertRaises(OSError):
                publication.publish_text(self.root, text_case)
        self.assertEqual("transcribed", load(self.root / META / "registry/meetings.json")[text_case.name]["stage"])
        self.assertNotIn("Иванов", {e["value"] for e in load(self.people)})
        visible = publication.verify_visible(self.root, text_case, only=True)
        self.assertEqual(visible, meeting.resume(self.root, text_case))
        self.assertIn("Иванов", {e["value"] for e in load(self.people)})
        self.assertIn("ООО Заря", {e["value"] for e in load(self.orgs)})
        self.assertIn(note, page.read_text(encoding="utf-8"))
        hashes = {p: sha256(p) for p in (page, self.people, self.orgs)}
        self.assertEqual(visible, meeting.resume(self.root, text_case))
        self.assertEqual(hashes, {p: sha256(p) for p in hashes})

    def test_interrupted_text_finalization_uses_frozen_basis_of_later_active_work(self):
        baseline = new_case(self.root)
        decide_basic(self.root, baseline)
        publication.publish(self.root, baseline)
        text_case = self.accepted_text_case()
        with patch.object(vocabulary, "build", side_effect=OSError("interrupted vocabulary")):
            with self.assertRaises(OSError):
                publication.publish_text(self.root, text_case)
        current = self.root / ph.CURRENT_NAME
        owner = "Новый активный владелец"
        put(current, changed(current.read_bytes(), owner))
        put(self.root / "next.txt", "Проверить другую схему.")
        active = flow.start(self.root, workbook=current.name, sources=["next.txt"])
        active_case = flow.meeting_path(self.root, active["case_id"])
        snapshot_context = active_case / INPUT / "context.json"
        old_context_hash = sha256(snapshot_context)
        original = sha256(current)
        meeting.resume(self.root, text_case)
        self.assertIn(owner, {e["value"] for e in load(self.people)})
        self.assertEqual(original, sha256(current))
        self.assertEqual(old_context_hash, sha256(snapshot_context))
        # Replaying the completed text publication is a no-op on vocabulary.
        h = sha256(self.people)
        meeting.resume(self.root, text_case)
        self.assertEqual(h, sha256(self.people))
