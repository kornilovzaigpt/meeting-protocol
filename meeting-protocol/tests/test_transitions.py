"""Synthetic fixtures exercise state, identity and recovery. No claims about real speech."""
from pathlib import Path
import tempfile
import sys
import shutil
import unittest
from unittest.mock import patch

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))
import meeting
import project_flow as flow
import protocol_history as ph
import publication
import review
import listening
import audio_tools
import comparisons
import vocabulary
import history_index
from mp_io import put, load, META, INPUT, TEXT, VALIDATION, sha256, digest
from test_review import new_case, decide_basic, basic_inputs, submit
from test_listening import line, signal, report


def changed(data, name):
    return ph.edit_workbook(data, [{"op": "UPDATE", "task_id": "legacy", "row": 9,
                                    "values": {"C": name}}])[0]


class FlowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.current = self.root / ph.CURRENT_NAME

    def test_progress_three_reports_and_justified_reopen(self):
        case = new_case(self.root)
        blind, draft = basic_inputs(case)
        doc = submit(self.root, case, blind, draft)
        self.assertEqual([], meeting.status(self.root, case)["missing_reviews"])
        self.assertRaises(ValueError, flow.reopen, self.root, case, "")
        before = sha256(case / TEXT / "transcript.txt")
        prior = flow.reopen(self.root, case, "Новое подтверждение исполнителя")
        self.assertTrue((self.root / prior["archive"] / "05-review/review-matching.json").is_file())
        self.assertEqual("transcript_ready", meeting.status(self.root, case)["state"]["stage"])
        self.assertEqual(before, sha256(case / TEXT / "transcript.txt"))
        self.assertRaises(ValueError, review.decide, self.root, case, doc)
        decide_basic(self.root, case)
        publication.publish(self.root, case)
        self.assertEqual([], publication.verify_project(self.root)["unfinished"])
        put(self.root / prior["archive"] / "05-review/review-matching.json", {})
        self.assertRaises(ValueError, publication.verify_project, self.root)

    def test_two_meetings_serial_and_preserve_known_basis(self):
        put(self.root / "раньше.txt", "Решено уточнить схему.")
        put(self.root / "позже.txt", "Уточнить дополнительно список.")
        shutil.copyfile(SKILL / "assets/demo/input.xlsx", self.root / "Основа.xlsx")
        self.assertEqual("clarify", flow.start(self.root)["action"])
        first = flow.start(self.root, sources=["раньше.txt"], order_basis="Указан порядок из двух встреч")
        self.assertEqual("resume", flow.start(self.root, sources=["позже.txt"])["action"])
        case = flow.meeting_path(self.root, first["case_id"])
        self.assertIn("порядок", load(case / "manifest.json")["order_basis"])
        decide_basic(self.root, case)
        publication.publish(self.root, case)
        other = flow.start(self.root)
        self.assertEqual("M-000002", other["case_id"])
        self.assertEqual(ph.CURRENT_NAME, other["workbook"])
        self.assertEqual(["позже.txt"], other["sources"])

    def test_interrupted_rebase_and_date_restart(self):
        case = new_case(self.root)
        decide_basic(self.root, case)
        original = self.root / "План.xlsx"
        put(original, changed(original.read_bytes(), "Отдел"))
        with patch.object(flow, "attach_book", side_effect=OSError("interrupted")):
            self.assertRaises(OSError, flow.refresh, self.root, case, original.name)
        self.assertEqual("resume", meeting.status(self.root, case)["action"])
        self.assertEqual("transcript_ready", meeting.resume(self.root, case)["state"]["stage"])
        self.assertEqual(sha256(original), load(case / "manifest.json")["workbook_sha256"])
        with patch.object(listening, "markdown", side_effect=OSError("interrupted")):
            self.assertRaises(OSError, meeting.set_day, self.root, case, "2026-03-10", "Письмо заказчика")
        self.assertEqual("2026-03-10", meeting.resume(self.root, case)["meeting_date"])
        self.assertFalse((case / "date-pending.json").exists())
        self.assertEqual(1, len(list((case / INPUT / "dates").glob("*.json"))))

    def test_pending_history_does_not_replace_manual_book(self):
        case = new_case(self.root)
        decide_basic(self.root, case)
        with patch.object(publication, "_visible", side_effect=OSError("interrupt")):
            self.assertRaises(OSError, publication.publish, self.root, case)
        run, record = flow.history(self.root)[0]
        put(self.current, changed(self.current.read_bytes(), "Новый отдел"))
        manual = sha256(self.current)
        self.assertRaises(ValueError, meeting.resume, self.root, case)
        self.assertRaises(ValueError, flow.refresh, self.root, case, self.current.name)
        self.assertRaises(ValueError, publication.publish, self.root, case, keep_current="0"*64, basis="Иная версия")
        self.assertRaises(ValueError, publication.publish, self.root, case, keep_current=manual, basis="")
        settled = publication.publish(self.root, case, keep_current=manual, basis="После записи изменён C9")
        self.assertEqual(manual, sha256(self.current))
        self.assertEqual(record["after_sha256"], sha256(run / "after.xlsx"))
        self.assertEqual("modified", publication.verify_project(self.root)["history"]["current_state"])
        self.assertEqual(1, len(flow.history(self.root)))
        self.assertTrue(history_index.search(self.root, kind="external_pending", field="C"))
        saved = self.root / settled["preserved_manual"]["file"]
        self.assertEqual(manual, sha256(saved))
        self.assertIn("Сохранена ручная редакция", (self.root / publication.LATEST).read_text(encoding="utf-8"))
        self.assertFalse(publication.pending_file(self.root, case).exists())
        self.assertRaises(ValueError, publication.publish, self.root, case, keep_current=manual, basis="повтор")
        correction = flow.correction(self.root, case.name, "Ручной выбор перед уточнением")
        new = flow.meeting_path(self.root, correction["case_id"])
        info = flow.ensure_inputs(self.root, new)
        self.assertEqual(record["after_sha256"], info["external_basis"]["previous_output_sha256"])
        self.assertEqual(manual, info["workbook_sha256"])
        put(saved, b"tamper")
        self.assertRaises(ValueError, publication.verify_project, self.root)

    def test_vocabulary_affiliations_and_notes(self):
        flow.initialize(self.root)
        vocabulary.confirm(self.root, "people", "Координатор", "Указал заказчик",
                           role="Прораб", organization="Учебный центр")
        vocabulary.confirm(self.root, "people", "Инженер", "По сходству терминов",
                           hypothesis=True, organization="Предположение")
        vocabulary.build(self.root, None, [])
        ctx = self.root / META / "context"
        known = load(ctx / "affiliations.json")
        self.assertEqual(["Учебный центр"], [a["organization"] for a in known])
        self.assertTrue(any(x["value"] == "Предположение" for x in load(ctx / "unconfirmed.json")))
        page = self.root / "Справочники/Участники проекта.md"
        put(page, "Моя заметка\n<!-- mp:end -->\n<!-- mp:begin -->")
        saved = sha256(page)
        vocabulary.build(self.root, None, [])
        self.assertEqual(saved, sha256(page))
        self.assertEqual(saved, sha256(ctx / "manual-pages" / (saved + ".md")))
        self.assertTrue((ctx / "people.md").is_file())

    def test_derived_alias_after_preparation_and_no_chain(self):
        put(self.root / "первая.wav", b"first")
        r = flow.start(self.root, mode="transcribe")
        put(self.root / "перекодирована.mp3", b"copy")
        second = flow.start(self.root, mode="transcribe", sources=["перекодирована.mp3"])
        case = flow.meeting_path(self.root, second["case_id"])
        self.assertRaises(ValueError, flow.duplicate, self.root, case, case.name, "дубль", "а", "б")
        self.assertRaises(ValueError, flow.duplicate, self.root, case, r["case_id"], "та же длина", "", "")
        state = flow.duplicate(self.root, case, r["case_id"], "тот же разговор", "то же открытие", "то же завершение")
        self.assertEqual("duplicate", state["stage"])
        self.assertEqual(r["case_id"], flow.registry(self.root)["sources"][sha256(self.root / "перекодирована.mp3")])
        self.assertEqual(r["case_id"], flow.start(self.root, sources=["перекодирована.mp3"], mode="transcribe")["case_id"])
        self.assertTrue((case / "duplicate.json").is_file())
        self.assertEqual([r["case_id"]], publication.verify_project(self.root)["unfinished"])
        put(case / "duplicate.json", {})
        with self.assertRaises((ValueError, KeyError)):
            flow.registry(self.root)


class AudioContinuation(unittest.TestCase):
    def setUp(self):
        try:
            audio_tools.ffmpeg_path()
        except ValueError as exc:
            self.skipTest(str(exc))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.audio = self.root / "тест.wav"
        signal(self.audio)
        self.text = self.root / "экспорт.txt"

    def accepted(self, case, with_reference=False):
        listening.prepare(self.root, case)
        data = listening.chunks(self.root, case)["chunks"][0]
        listening.record(self.root, case, "primary", report("author", data, segments=[
            line(2000, 9000, "Уточнить план.", topic="Подготовка")]))
        listening.record(self.root, case, "independent", report("B", data, blind=True, findings=[
            {"kind": "поручение", "finding": "Уточнение", "start_ms": 2000, "end_ms": 9000}]))
        doc = {"boundaries": {}, "matches": {"F-chunk-001:1": "chunk-001:1"},
               "comparisons": {"chunk-001": "Одно действие"}, "issues": []}
        if with_reference:
            doc["reference"] = {"1": {"target": "chunk-001:1", "result": "Совпадает"}}
        listening.merge(self.root, case, doc)
        return publication.publish(self.root, case)

    def start_audio(self):
        r = flow.start(self.root, mode="transcribe")
        case = flow.meeting_path(self.root, r["case_id"])
        return case, self.accepted(case)

    def test_checked_auto_continue_keeps_archive_and_its_date(self):
        put(self.text, "Уточнить план.")
        r = flow.start(self.root, mode="check")
        case = flow.meeting_path(self.root, r["case_id"])
        first = self.accepted(case, True)
        self.assertIn("Сверка", first["archive"])
        shutil.copyfile(SKILL / "assets/demo/input.xlsx", self.root / "План.xlsx")
        self.audio.unlink()
        self.text.unlink()
        self.assertEqual("continue", flow.start(self.root)["action"])
        meeting.set_day(self.root, case, "2026-01-11", "Указание")
        self.assertEqual(first, publication.verify_visible(self.root, case, only=True))
        self.assertEqual([case.name], publication.verify_project(self.root)["unfinished"])

    def test_later_text_compare_and_append_only_relisten(self):
        case, archive = self.start_audio()
        put(self.text, "Учесть план.")
        request = flow.start(self.root, mode="check")
        self.assertEqual("compare", request["action"])
        self.assertEqual(1, len(publication.verify_project(self.root)["pending_comparisons"]))
        difference = {"result": "difference", "paragraphs": [1], "reason": "Вариант глагола"}
        doc = {"agent": "listener", "text_sha256": sha256(self.text), "source_sha256": request["source_sha256"],
               "reference": {"1": difference}, "conclusion": "Есть различие"}
        self.assertRaises(ValueError, comparisons.compare, self.root, case, doc)
        wav = audio_tools.extract(self.root, case, 2000, 9000, "original")
        clips = [w["path"] for w in wav]
        difference["proofs"] = [{"paragraph": 1, "clips": clips}]
        checked = comparisons.compare(self.root, case, doc)
        self.assertEqual("compared", checked["action"])
        self.assertTrue((self.root / checked["report"]).is_file())
        self.assertEqual(checked, flow.start(self.root, mode="check"))
        self.assertEqual(archive, publication.verify_visible(self.root, case, only=True))
        receipt = comparisons.relisten(self.root, case, dict(
            agent="listener", source_sha256=request["source_sha256"], paragraph=1, quote="Уточнить",
            question="Какой глагол?", outcome="confirmed", conclusion="Первое чтение сохранено", clips=clips))
        self.assertFalse(publication.verify_project(self.root)["pending_comparisons"])
        put(self.root / receipt["path"], {})
        self.assertRaises(ValueError, publication.verify_project, self.root)

    def test_text_published_first_then_audio_same_meeting(self):
        put(self.text, "Уточнить план.")
        shutil.copyfile(SKILL / "assets/demo/input.xlsx", self.root / "План.xlsx")
        r = flow.start(self.root, sources=[self.text.name])
        m = flow.meeting_path(self.root, r["case_id"])
        decide_basic(self.root, m)
        first = publication.publish(self.root, m)
        book = sha256(self.root / ph.CURRENT_NAME)
        extra = flow.start(self.root, mode="check")
        c = flow.meeting_path(self.root, extra["case_id"])
        self.assertEqual(c, flow.audio_case(self.root, load(c / "manifest.json")))
        self.assertEqual(m.name, flow.ensure_inputs(self.root, c)["meeting_id"])
        self.accepted(c, True)
        self.assertEqual(book, sha256(self.root / ph.CURRENT_NAME))
        self.assertEqual("repeat", flow.start(self.root, sources=[self.audio.name])["action"])
        next_case = flow.correction(self.root, m.name, "Уточнение текста из записи")
        self.assertEqual(first["run"], next_case["corrects_run"])
        self.assertEqual(c.name, next_case["parent_case"])
        self.assertEqual(1, publication.verify_project(self.root)["history"]["runs"])

    def test_new_text_version_before_first_application(self):
        case, before = self.start_audio()
        created = flow.correction(self.root, case.name, "Переслушана реплика")
        new = flow.meeting_path(self.root, created["case_id"])
        clips = [w["path"] for w in audio_tools.extract(self.root, case, 1000, 10000, "original")]
        revision = {"agent": "listener", "source_sha256": load(new / "manifest.json")["source_sha256"],
                    "reason": "Уточнение текста после прослушивания",
                    "changes": [{"paragraph": 1, "before": "Уточнить план.", "replacement": "Уточнить список.",
                                 "reason": "Другой объект", "clips": clips}]}
        listening.revise(self.root, new, revision)
        after = publication.publish(self.root, new)
        self.assertNotEqual(before["archive"], after["archive"])
        self.assertEqual(before, publication.verify_visible(self.root, case, only=True))
        shutil.copyfile(SKILL / "assets/demo/input.xlsx", self.root / "План.xlsx")
        self.assertEqual(new.name, flow.start(self.root)["case_id"])
        self.assertEqual([new.name], publication.verify_project(self.root)["unfinished"])
