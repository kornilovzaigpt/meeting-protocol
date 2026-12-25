"""Versioned visible summaries derived from the verified applied workbook delta."""
from datetime import date
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_review import new_case, decide_basic, basic_inputs, submit
from mp_io import DECISIONS, META, PUBLICATION, TEXT, load, sha256
import meeting
import project_flow as flow
import protocol_history as ph
import publication as pub
import review


def serial(value):
    return (date.fromisoformat(value) - date(1899, 12, 30)).days


class VersionedSummary(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def summary(self, report):
        return (self.root / report["archive"] / "Сводка совещания.md").read_text(encoding="utf-8")

    def test_new_summary_shows_applied_add_update_and_delete_not_draft_label(self):
        first = new_case(self.root, "Учебный координатор проверяет комплект чертежей до 30.03.2026. Только после согласования.")
        meeting.set_day(self.root, first, "2026-03-01", "Учебная дата")

        def add(draft):
            draft["operations"][0]["values"] = {"C": "Учебный координатор", "D": "Проверить комплект чертежей",
                "F": serial("2026-03-30"), "I": "в работе", "J": "Условия: только после согласования."}

        decide_basic(self.root, first, add)
        first_report = pub.publish(self.root, first)
        first_text = self.summary(first_report)
        self.assertEqual(2, load(first / PUBLICATION / "intent.json")["summary_version"])
        for text in ("Добавлено", "Проверить комплект чертежей", "Учебный координатор", "30.03.2026",
                     "в работе", "только после согласования"):
            self.assertIn(text, first_text)
        self.assertNotIn(str(serial("2026-03-30")), first_text)
        first_path = self.root / first_report["archive"] / "Сводка совещания.md"
        first_hash = sha256(first_path)

        second = new_case(self.root, "Учебная группа завершила проверку комплекта чертежей. Срок переносился на 31.03.2026. Проверено по учебному списку.")
        meeting.set_day(self.root, second, "2026-04-01", "Учебная дата")

        def update(draft):
            draft["items"][0]["title"] = "Редакционный ярлык, не название строки"
            draft["operations"] = [{"op": "UPDATE", "row": 12, "items": ["T1"], "reason": "Тот же комплект",
                                    "chronology": "Сопоставлена актуальная строка",
                                    "values": {"C": "Учебная группа", "F": serial("2026-03-31"), "I": "выполнено",
                                               "J": "Контроль: проверено по учебному списку."}}]

        decide_basic(self.root, second, update)
        second_report = pub.publish(self.root, second)
        second_text = self.summary(second_report)
        for text in ("Обновлено", "Проверить комплект чертежей", "Учебный координатор", "Учебная группа",
                     "30.03.2026", "31.03.2026", "в работе", "выполнено", "проверено по учебному списку"):
            self.assertIn(text, second_text)
        self.assertNotIn("Редакционный ярлык", second_text)
        self.assertNotIn(str(serial("2026-03-31")), second_text)

        third = new_case(self.root, "Удалить запись о проверенном комплекте чертежей из реестра, по явному указанию.")
        meeting.set_day(self.root, third, "2026-04-02", "Учебная дата")

        def delete(draft):
            draft["operations"] = [{"op": "DELETE", "row": 12, "items": ["T1"],
                                    "reason": "Явное требование удалить запись", "chronology": "Сопоставлена актуальная строка"}]

        decide_basic(self.root, third, delete)
        third_report = pub.publish(self.root, third)
        summary = self.summary(third_report)
        for text in ("Удалено из реестра", "Проверить комплект чертежей", "Учебная группа", "31.03.2026",
                     "Статус до удаления", "выполнено", "Явное требование удалить запись"):
            self.assertIn(text, summary)
        self.assertEqual(summary, (self.root / pub.LATEST).read_text(encoding="utf-8"))
        self.assertEqual(first_hash, sha256(first_path))
        self.assertEqual(3, pub.verify_project(self.root)["history"]["runs"])

    def test_text_serial_deadline_is_not_invented_as_calendar_date(self):
        first = new_case(self.root)
        decide_basic(self.root, first)
        pub.publish(self.root, first)
        book = self.root / ph.CURRENT_NAME
        key = ph.read_rows(book.read_bytes())[12]["B"]
        # A legacy/manual textual serial is not a typed Excel date.
        edited, _ = ph.edit_workbook(book.read_bytes(), [
            {"op": "UPDATE", "task_id": key, "row": 12, "values": {"F": "47500"}}])
        book.write_bytes(edited)
        second = new_case(self.root, "Уточнить условия проверки по учебному списку.")

        def update(draft):
            draft["operations"] = [{"op": "UPDATE", "row": 12, "items": ["T1"], "reason": "Тот же результат",
                                    "chronology": "Сопоставлена актуальная строка",
                                    "values": {"J": "Условия: проверка по учебному списку."}}]
        decide_basic(self.root, second, update)
        report = pub.publish(self.root, second)
        self.assertIn("47500 (как в книге; календарная дата не установлена)", self.summary(report))
        self.assertEqual("47500", ph.read_rows(book.read_bytes())[12]["F"])

    def test_summary_version_marker_disagreement_fails_closed(self):
        from mp_io import put
        case = new_case(self.root)
        decide_basic(self.root, case)
        report = pub.publish(self.root, case)
        summary_file = self.root / report["archive"] / "Сводка совещания.md"
        before = summary_file.read_bytes()
        intent = case / PUBLICATION / "intent.json"
        value = load(intent)
        del value["summary_version"]
        put(intent, value)
        with self.assertRaises(ValueError):
            pub.verify_project(self.root)
        self.assertEqual(before, summary_file.read_bytes())

    def test_summary_v2_displays_untrusted_markup_literally_in_all_visible_reports(self):
        from display_markdown import literal_markdown
        payload = "![метка](https://example.invalid/r) <img src=x>"
        clear = "Согласовано: " + payload
        unclear = "[неразборчиво] " + payload
        case = new_case(self.root, clear + "\n\n" + unclear)
        blind, draft = basic_inputs(case)
        draft["summary"] = payload
        draft["operations"][0]["values"] = {"C": payload, "D": "Проверить " + payload,
                                            "I": "-", "J": "Условия: " + payload}
        draft["items"].append({**draft["items"][0], "id": "T2", "title": payload, "evidence": [[2, unclear]]})
        draft["constraints"] = []
        draft["coverage"] = [{"first": 1, "last": 1, "items": ["T1"]},
                             {"first": 2, "last": 2, "items": ["T2"]}]
        draft["exceptions"] = [{"id": "T2", "reason": payload, "risk": payload, "recommendation": payload}]
        blind["items"][0]["evidence"] = [[1, clear], [2, unclear]]
        review.decide(self.root, case, submit(self.root, case, blind, draft))
        raw = (case / TEXT / "transcript.txt").read_bytes()
        original_path = self.root / flow.ensure_inputs(self.root, case)["sources"][0]["path"]
        original = original_path.read_bytes()
        report = pub.publish(self.root, case)
        self.assertEqual(1, load(case / PUBLICATION / "intent.json")["display_version"])
        self.assertEqual(1, report["display_version"])
        archive = self.root / report["archive"]
        required = {"Сводка совещания.md", "Изменения протокола.md", "Расшифровка.md",
                    "Исключения.md", "Неразборчивые фрагменты.md"}
        for path in archive.glob("*.md"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("![", text, path.name)
            self.assertNotIn("<img", text, path.name)
            self.assertNotIn("https://", text, path.name)
            if path.name in required:
                self.assertIn(literal_markdown(payload), text)
                required.remove(path.name)
        self.assertEqual(set(), required)
        self.assertEqual(raw, (case / TEXT / "transcript.txt").read_bytes())
        self.assertEqual(original, original_path.read_bytes())
        self.assertEqual(original, (archive / "Исходные материалы/Текст.txt").read_bytes())
        run = flow.history(self.root)[0][0]
        self.assertEqual(raw, (run / "source.txt").read_bytes())
        self.assertEqual(report, pub.publish(self.root, case))

    def test_text_only_visible_display_pin_escapes_audio_topic_speaker_and_text(self):
        from display_markdown import literal_markdown
        from test_listening import signal, report, line
        import audio_tools
        import listening
        try:
            audio_tools.ffmpeg_path()
        except ValueError as exc:
            self.skipTest(str(exc))
        payload = "![метка](https://example.invalid/r) <img src=x>"
        signal(self.root / "sample.wav", seconds=4)
        created = flow.start(self.root, sources=["sample.wav"], mode="transcribe")
        case = flow.meeting_path(self.root, created["case_id"])
        listening.prepare(self.root, case)
        chunk, = listening.chunks(self.root, case)["chunks"]
        listening.record(self.root, case, "primary", report("A", chunk, segments=[
            line(0, 4000, payload, topic=payload, speaker=payload,
                 speaker_status="tentative", speaker_basis="Учебное свидетельство")]))
        listening.record(self.root, case, "independent", report("B", chunk, blind=True, findings=[],
                                                                  no_findings="Учебная фиксация"))
        listening.merge(self.root, case, {"boundaries": {}, "matches": {}, "issues": [],
                                         "comparisons": {chunk["id"]: "Учебное сравнение"}})
        raw = (case / TEXT / "transcript.txt").read_bytes()
        internal_markup = (case / TEXT / "Расшифровка.md").read_bytes()
        published = pub.publish_text(self.root, case)
        intent = load(case / PUBLICATION / "transcript/intent.json")
        self.assertEqual(1, intent["display_version"])
        self.assertNotIn("summary_version", intent)
        self.assertEqual(1, published["display_version"])
        visible = (self.root / published["archive"] / "Расшифровка.md").read_text(encoding="utf-8")
        self.assertEqual(3, visible.count(literal_markdown(payload)))
        self.assertNotIn("![", visible)
        self.assertNotIn("<img", visible)
        self.assertNotIn("https://", visible)
        self.assertEqual(raw, (case / TEXT / "transcript.txt").read_bytes())
        self.assertEqual(internal_markup, (case / TEXT / "Расшифровка.md").read_bytes())
        self.assertEqual(published, meeting.resume(self.root, case))
        self.assertEqual([], pub.verify_project(self.root)["unfinished"])

    def test_old_intent_interrupted_after_actual_summary_write_replays_exact_bytes(self):
        case = new_case(self.root)
        decide_basic(self.root, case)
        plan = load(case / DECISIONS / "decisions.json")
        info = flow.ensure_inputs(self.root, case)
        archive = pub._archive_name(info)
        intent = case / PUBLICATION / "intent.json"
        target = self.root / archive / "Сводка совещания.md"
        old_put = pub.put

        def emulate_legacy_publication_then_interrupt(path, data, **kwargs):
            if path == intent:
                # The actual old writer had precisely these keys. Do not
                # retroactively add a renderer version to this accepted intent.
                data = {k: data[k] for k in ("folder", "case", "plan")}
            old_put(path, data, **kwargs)
            if path == target:
                raise OSError("Имитирован сбой после записи старой сводки")

        with patch.object(pub, "put", side_effect=emulate_legacy_publication_then_interrupt):
            with self.assertRaises(OSError):
                pub.publish(self.root, case)
        task = plan["operations"][0]["task_id"]
        golden = (f"# Совещание №001\n\nДата — не установлена.\n\nПроверка при согласовании.\n\n"
                  f"Добавлено — 1. Изменено — 0. Удалено — 0. Исключений — 0.\n\n"
                  f"## Изменения\n\n- {task} · Проверить комплектность\n\n\n\n"
                  "Подробные изменения, цитаты, исключения и отчёт о качестве находятся в архиве встречи.\n\n"
                  f"`{archive}`\n").encode()
        self.assertEqual(golden, target.read_bytes())
        self.assertNotIn("summary_version", load(intent))
        before_intent = intent.read_bytes()
        before_workbook = sha256(self.root / ph.CURRENT_NAME)
        run = flow.history(self.root)[0][0]
        before_history = {path.name: sha256(path) for path in run.iterdir() if path.is_file()}
        result = meeting.resume(self.root, case)
        self.assertEqual(result, meeting.resume(self.root, case))
        self.assertEqual(golden, target.read_bytes())
        self.assertEqual(before_intent, intent.read_bytes())
        self.assertEqual(before_history, {path.name: sha256(path) for path in run.iterdir() if path.is_file()})
        self.assertEqual(before_workbook, sha256(self.root / ph.CURRENT_NAME))
        self.assertEqual(1, pub.verify_project(self.root)["history"]["runs"])

    def test_new_intent_pins_renderer_before_summary_and_replay_is_byte_identical(self):
        case = new_case(self.root)
        decide_basic(self.root, case)
        info = flow.ensure_inputs(self.root, case)
        folder = pub._archive_name(info)
        target = self.root / folder / "Сводка совещания.md"
        intent = case / PUBLICATION / "intent.json"
        original = pub.put

        def interrupt(path, data, **kwargs):
            original(path, data, **kwargs)
            if path == target:
                raise OSError("Имитирован сбой после записи новой сводки")

        with patch.object(pub, "put", side_effect=interrupt):
            with self.assertRaises(OSError):
                pub.publish(self.root, case)
        self.assertEqual(2, load(intent)["summary_version"])
        before = target.read_bytes()
        receipt = intent.read_bytes()
        result = meeting.resume(self.root, case)
        self.assertEqual(result, meeting.resume(self.root, case))
        self.assertEqual(before, target.read_bytes())
        self.assertEqual(receipt, intent.read_bytes())
        self.assertEqual([], list((self.root / META / "history/manual-summaries").glob("*.md")))
