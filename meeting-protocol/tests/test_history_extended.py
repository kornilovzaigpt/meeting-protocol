"""Disposable project histories. All dates, statements and evidence are synthetic."""
from copy import deepcopy
from datetime import date
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
import wave
from zipfile import ZipFile

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))

import history_index as hi
import protocol_history as ph
import source_text
from mp_io import META, REVIEWS, TEXT, digest, load, put, relative, sha256


def serial(value):
    return (date.fromisoformat(value) - date(1899, 12, 30)).days


class RevisionHistory(unittest.TestCase):
    def setUp(self):
        project = tempfile.TemporaryDirectory()
        self.addCleanup(project.cleanup)
        self.root = Path(project.name).resolve()
        self.history = self.root / META / "history"
        self.current = self.root / ph.CURRENT_NAME
        self.base = self.root / "Начало.xlsx"
        self.base.write_bytes((SKILL / "assets/demo/input.xlsx").read_bytes())
        self.text = self.root / "Текст.txt"
        self.task = hi.task_ids(self.root, self.base.read_bytes())[9]

    def plan(self, body, *, number=1, row=9, fields=None, day="2026-03-20", prior=None,
             case=1, external=None, reason="Переслушана дата."):
        self.text.write_bytes(body.encode("utf-8"))
        book = self.current if self.current.exists() else self.base
        meeting = f"M-{number:06d}"
        plan = dict(protocol_contract="1", meeting_id=meeting, meeting_date=day, case_id=meeting,
                    date_basis="Дату сообщил организатор.", workbook_sha256=sha256(book),
                    source_sha256=sha256(self.text), operations=[], dispositions=[],
                    exceptions=[], context=[], constraints=[])
        if prior:
            plan.update(case_id=f"C-{case:06d}", corrects_run=prior.name,
                        previous_source_sha256=sha256(prior / "source.txt"),
                        previous_meeting_date=load(prior / "decisions.json")["meeting_date"],
                        correction_reason=reason)
        if external:
            plan.update(external_basis={"reason": "Пользователь подтвердил редакцию.",
                                        "previous_output_sha256": sha256(external / "after.xlsx")})
        if fields is not None:
            label = date.fromisoformat(day).strftime("%d.%m.%Y") if day else "Дата не установлена"
            task = hi.task_ids(self.root, book.read_bytes())[row]
            plan["operations"] = [dict(op="UPDATE", row=row, task_id=task, items=["T1"],
                                       values={**fields, "K": label}, reason="Уточнение поручения.",
                                       chronology="Проверены даты в книге.",
                                       evidence=[{"paragraph": 1, "quote": body.split("\n\n")[0]}])]
            plan["dispositions"] = [dict(item="T1", result="APPLIED", task_id=task, operation="UPDATE")]
        return plan

    def publish(self, plan):
        current = sha256(self.current) if self.current.exists() else None
        return ph.apply_run(self.current if current else self.base, self.text, plan, self.root,
                            project=True, expected_current_sha256=current)

    def manual(self, **fields):
        edited, _ = ph.edit_workbook(self.current.read_bytes(),
                                     [dict(op="UPDATE", row=9, task_id=self.task, values=fields)])
        self.current.write_bytes(edited)
        return edited

    def test_correct_after_other_meeting_and_manual_change_of_the_same_cell(self):
        first = self.publish(self.plan("Срок 25 марта.", fields={"F": serial("2026-03-25")}))
        original = (first / "source.txt").read_bytes()
        second = self.publish(self.plan("Второй вопрос в работе.", number=2, row=10,
                                        day="2026-03-21", fields={"I": "в работе"}))
        manual = self.manual(C="Новый отдел", F=serial("2026-03-26"))
        plan = self.plan("Поправка. Срок 27 марта.", fields={"F": serial("2026-03-27")},
                         prior=first, external=second)
        with self.assertRaises(ValueError):
            ph.validate_plan(plan, self.text.read_bytes())  # The old output API still separates these actions.
        bad = deepcopy(plan)
        bad["external_basis"]["previous_output_sha256"] = sha256(first / "after.xlsx")
        with self.assertRaises(ValueError):
            self.publish(bad)
        self.assertEqual(manual, self.current.read_bytes())
        result = self.publish(plan)
        meta = load(result / "manifest.json")
        self.assertEqual((first.name, second.name), (meta["corrects_run"], meta["previous_run"]))
        self.assertEqual(sha256(first / "source.txt"), meta["previous_source_sha256"])
        self.assertEqual(sha256(second / "after.xlsx"), sha256(result / "previous-current.xlsx"))
        self.assertEqual(manual, (result / "before.xlsx").read_bytes())
        self.assertEqual(original, (first / "source.txt").read_bytes())
        self.assertEqual("Новый отдел", ph.read_rows(self.current.read_bytes())[9]["C"])
        self.assertEqual("в работе", ph.read_rows(self.current.read_bytes())[10]["I"])
        self.assertEqual(1, hi.build(self.root)["external_edits"])
        rows = hi.search(self.root, run=result.name, task_id=self.task, field="F")
        edits = [r for r in rows if r.get("change", "cell") == "cell"]
        self.assertEqual(["external", "correction"], [r["kind"] for r in edits])
        self.assertEqual(["2026-03-25", "2026-03-26"], [r["before_date"] for r in edits])
        self.assertEqual(["2026-03-26", "2026-03-27"], [r["after_date"] for r in edits])
        self.assertEqual((None, None, [], None), (edits[0]["author"], edits[0]["meeting_id"],
                                                 edits[0]["evidence"], edits[0]["meeting_date"]))
        self.assertEqual("Поправка. Срок 27 марта.", edits[1]["evidence"][0]["quote"])
        self.assertTrue(edits[1]["transcript_changed"])
        self.assertEqual(original, (self.root / edits[1]["previous_source"]).read_bytes())
        self.assertEqual("C-000001", edits[1]["case_id"])
        self.assertEqual(3, hi.verify(self.root)["runs"])
        runs = hi.search(self.root, kind="run", meeting_id="M-000001")
        self.assertEqual([first.name, result.name], [r["run"] for r in runs])
        self.assertEqual(["meeting", "correction"], [r["run_kind"] for r in runs])

    def test_foreign_stale_or_unattributed_source_versions_are_rejected(self):
        first = self.publish(self.plan("Первая редакция."))
        second = self.publish(self.plan("Другая встреча.", number=2))
        correct = self.plan("Уточнённая редакция.", prior=first)
        for field in ("previous_source_sha256", "correction_reason", "corrects_run"):
            bad = deepcopy(correct)
            bad.pop(field)
            with self.subTest(missing=field), self.assertRaises(ValueError):
                self.publish(bad)
        for changes in (dict(corrects_run=second.name), dict(previous_source_sha256="0" * 64),
                        dict(correction_reason="  "), dict(case_id="M-000001"), dict(meeting_id="M-000002")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.publish({**correct, **changes})
        with self.assertRaises(ValueError):
            self.publish(self.plan("Другая встреча.", prior=first))
        result = self.publish(self.plan("Уточнённая редакция.", prior=first))
        with self.assertRaises(ValueError):
            self.publish(self.plan("Ещё одна редакция.", case=2, prior=first))
        with self.assertRaises(ValueError):
            self.publish(self.plan("Ещё одна редакция.", case=1, prior=result))
        with self.assertRaises(ValueError):
            self.publish(self.plan("Первая редакция.", number=3))
        third = self.publish(self.plan("Ещё одна редакция.", case=2, prior=result))
        self.assertEqual(sha256(result / "source.txt"), load(third / "manifest.json")["previous_source_sha256"])
        self.assertEqual(4, hi.build(self.root)["runs"])

    def test_noop_transcript_revision_replays_and_is_searchable(self):
        first = self.publish(self.plan("Дату не расслышали."))
        plan = self.plan("Текст уточнён, Excel менять не требуется.", prior=first)
        result = self.publish(plan)
        self.assertEqual(result, self.publish(plan))
        self.assertEqual(self.base.read_bytes(), self.current.read_bytes())
        self.assertEqual([], hi.search(self.root, kind="correction"))
        row, = hi.search(self.root, kind="run", run=result.name)
        self.assertEqual((True, 0), (row["transcript_changed"], row["operations"]))
        self.assertEqual(2, hi.build(self.root)["runs"])
        report = hi.analytics(self.root, "2026-03-31")[0]
        with ZipFile(self.root / report) as archive:
            xml = archive.read(ph.SHEET).decode()
            self.assertIn("C-000001", xml)
            self.assertIn(sha256(first / "source.txt"), xml)
            self.assertIn(plan["correction_reason"], xml)
        (self.root / report).write_bytes(b"edited")
        new_set = hi.analytics(self.root, "2026-03-31")
        self.assertEqual(5, len(new_set))
        self.assertNotIn(report, new_set)
        self.assertEqual(b"edited", (self.root / report).read_bytes())

    def test_first_publication_from_revised_transcript_is_still_the_first_meeting(self):
        plan = self.plan("Это первая запись в книгу.")
        plan.update(case_id="C-000010", correction_reason="Уточнение до первой публикации.")
        result = self.publish(plan)
        row, = hi.search(self.root, kind="run")
        self.assertEqual(("meeting", None, "C-000010"), (row["run_kind"], row["corrects_run"], row["case_id"]))
        self.assertEqual(result.name, row["run"])
        with self.assertRaises(ValueError):
            self.publish({**self.plan("Пропуск связи с прошлым запуском."), "case_id": "C-000011",
                          "correction_reason": "Повторная правка."})

    def test_an_explicit_date_correction_may_move_its_own_dates_back(self):
        first = self.publish(self.plan("Дата постановки 20 марта.", fields={"E": serial("2026-03-20")}))
        self.manual(C="Другой отдел")
        plan = self.plan("Организатор уточнил дату. 18 марта.", prior=first, day="2026-03-18",
                         external=first, fields={"E": serial("2026-03-18")})
        for changes in (dict(previous_meeting_date=None), dict(previous_meeting_date="2026-03-19"),
                        dict(date_basis=" ")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.publish({**plan, **changes})
        result = self.publish(plan)
        row = ph.read_rows(self.current.read_bytes())[9]
        self.assertEqual(("18.03.2026", str(serial("2026-03-18")), "Другой отдел"), (row["K"], row["E"], row["C"]))
        event, = hi.search(self.root, kind="correction", field="K")
        self.assertEqual(result.name, event["run"])
        self.assertEqual(("2026-03-20", "2026-03-18"), (event["previous_meeting_date"], event["meeting_date"]))

    def test_date_only_update_requires_ownership_even_when_later_date_coincides(self):
        first = self.publish(self.plan("Подготовить отчёт.", fields={"I": "в работе"}))
        own = self.plan("Уточнение даты встречи.", prior=first, day="2026-03-18", fields={})
        own["operations"][0]["field_evidence"] = {"K": own["operations"][0]["evidence"]}
        corrected = self.publish(own)
        self.publish(self.plan("Доклад состоялся.", number=2, day="2026-03-18", fields={"I": "выполнено"}))
        current = self.current.read_bytes()
        with self.assertRaises(ValueError):
            self.publish(self.plan("Ещё одна дата.", case=2, prior=corrected, day="2026-03-17", fields={}))
        self.assertEqual(current, self.current.read_bytes())
        self.assertEqual(3, hi.verify(self.root)["runs"])

    def test_another_meeting_and_a_manual_edit_cannot_be_rolled_back_by_an_older_recording(self):
        first = self.publish(self.plan("Согласование.", fields={"I": "в работе"}))
        second = self.publish(self.plan("Работа завершена.", day="2026-03-24", number=2,
                                        fields={"I": "выполнено"}))
        with self.assertRaises(ValueError):
            self.publish(self.plan("Уточнение старого статуса.", prior=first, fields={"I": "в работе"}))
        manual = self.manual(K="26.03.2026")
        with self.assertRaises(ValueError):
            self.publish(self.plan("Уточнение даты.", prior=first, external=second, day="2026-03-19", fields={}))
        self.assertEqual(manual, self.current.read_bytes())
        self.assertEqual("modified", hi.verify(self.root)["current_state"])

    def test_manifest_and_duplicate_keys_do_not_override_the_hashed_decisions(self):
        first = self.publish(self.plan("Исходный текст."))
        result = self.publish(self.plan("Уточнённый текст.", prior=first))
        target = result / "manifest.json"
        original = target.read_bytes()
        for field in ("previous_source_sha256", "previous_meeting_date", "correction_reason", "case_id",
                      "history_version", "sequence"):
            changed = json.loads(original)
            changed.pop(field)
            put(target, changed)
            with self.subTest(missing=field), self.assertRaises(ValueError):
                hi.build(self.root)
        target.write_bytes(b'{"meeting_id":"M-999999",' + original[1:])
        with self.assertRaises(ValueError):
            ph.verified_history(self.history)
        target.write_bytes(original)
        self.assertEqual(2, hi.build(self.root)["runs"])

    def test_type_change_alone_can_invalidate_a_date(self):
        self.publish(self.plan("Срок 26 марта.", fields={"F": serial("2026-03-26")}))
        self.manual(F=str(serial("2026-03-26")))
        changes = hi.search(self.root, task_id=self.task, field="F", kind="external_pending")
        change, = [v for v in changes if v["change"] == "cell"]
        self.assertEqual(change["before"], change["after"])
        self.assertEqual(("2026-03-26", None), (change["before_date"], change["after_date"]))
        self.assertEqual([], hi.search(self.root, task_id=self.task, overdue_on="2026-04-01"))

    def test_settlement_is_visible_without_rewriting_the_previously_built_indexes(self):
        result = self.publish(self.plan("Установлен срок 25 марта.", fields={"F": serial("2026-03-25")}))
        hi.build(self.root)
        case = self.root / META / "meetings" / "M-000001"
        manual = self.manual(C="Редакция заказчика", F=serial("2026-03-30"))
        path = case / "07-validation" / "manual-after-run" / (ph.sha256(manual) + ".xlsx")
        put(path, manual)
        item = dict(run=result.name, sha256=sha256(path), file=relative(self.root, path),
                    archive_sha256=sha256(result / "after.xlsx"), basis="Сохранена редакция после сбоя.")
        put(path.with_suffix(".json"), item)
        put(case / "07-validation" / "final-report.json", dict(preserved_manual=item, workbook_sha256=sha256(path)))
        put(case / "processing-state.json", dict(stage="published", run=result.name, settlement=digest(item)))
        self.assertEqual("ok", hi.verify(self.root)["indexes"])
        archive, = hi.search(self.root, kind="run")
        action, = hi.search(self.root, kind="meeting", field="F")
        self.assertEqual(item, archive["preserved_manual"])
        self.assertEqual(item, action["preserved_manual"])
        self.assertEqual([], hi.search(self.root, task_id=self.task, overdue_on="2026-03-26"))
        self.assertEqual(manual, self.current.read_bytes())
        path.write_bytes(b"damage")
        with self.assertRaises(ValueError):
            hi.search(self.root, kind="run")

    def test_field_level_links_reach_the_exact_quote_and_its_wav(self):
        # Silence exercises file identity and mapping only. No speech recognition or human review.
        output = BytesIO()
        with wave.open(output, "wb") as stream:
            stream.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            stream.writeframes(bytes(32000))
        case = self.root / META / "meetings" / "M-000001"
        original = case / "01-input" / "recording.wav"
        clip = case / "02-audio" / "enhanced" / "clip.wav"
        for file in (original, clip):
            put(file, output.getvalue())
        parts = ["Назначена учебная группа.", "Срок 25 марта."]
        plan = self.plan("\n\n".join(parts), fields={"C": "Учебная группа", "F": serial("2026-03-25")})
        rows = [dict(paragraph=i+1, text=body, start_ms=i*1000, end_ms=(i+1)*1000, speaker=None,
                     speaker_status="unknown", speaker_basis=None, original=relative(self.root, original),
                     source_sha256=sha256(original), origin={"record": i+1}) for i, body in enumerate(parts)]
        mapping = case / TEXT / "merged-transcript.json"
        put(mapping, rows)
        op = plan["operations"][0]
        op["evidence"] = [source_text.evidence(e, e["text"]) for e in rows]
        op["field_evidence"] = {field: [op["evidence"][i]] for i, field in enumerate("CF")}
        report = {"audio": True, "checks": [dict(task_id=self.task, confirmed=True, fields=["C", "F"],
                 agent="Синтетический пример", conclusion="Пример структуры",
                 files=[dict(path=relative(self.root, clip), sha256=sha256(clip), source_sha256=sha256(original))],
                 proofs=[dict(paragraph=i+1, quote=parts[i], fields=[field], interval=[i*1000, (i+1)*1000],
                              clips=[relative(self.root, clip)]) for i, field in enumerate("CF")])]}
        critical = case / REVIEWS / "critical-fields.json"
        put(critical, report)
        plan["verification"] = dict(critical=digest(report), source_map=sha256(mapping), field_evidence=1)
        bad = deepcopy(plan)
        bad["operations"][0]["field_evidence"]["F"] = [op["evidence"][0]]
        with self.assertRaises(ValueError):
            self.publish(bad)
        self.publish(plan)
        hi.build(self.root)
        for index, field in enumerate("CF"):
            event, = hi.search(self.root, kind="meeting", field=field)
            self.assertEqual("field", event["evidence_scope"])
            self.assertEqual([op["evidence"][index]], event["evidence"])
            self.assertEqual(relative(self.root, critical), event["critical_review"])
            self.assertEqual([report["checks"][0]["proofs"][index]], event["audio_proofs"])
        for path in (critical, mapping, clip, original):
            before = path.read_bytes()
            path.write_bytes(b"[]")
            with self.subTest(changed=path.name), self.assertRaises(ValueError):
                hi.search(self.root, field="F")
            path.write_bytes(before)
        self.assertEqual(1, hi.verify(self.root)["runs"])


if __name__ == "__main__":
    unittest.main()
