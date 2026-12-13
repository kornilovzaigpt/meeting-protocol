from pathlib import Path
import tempfile
import shutil
import sys
import unittest
from zipfile import ZipFile

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))
import project_flow as flow
import source_text
import vocabulary
from mp_io import put, load, META, INPUT, TEXT, local, sha256, checkpoint


class ProjectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "Проект"
        self.root.mkdir()
        self.book = self.root / "Основа.xlsx"
        shutil.copyfile(SKILL / "assets/demo/input.xlsx", self.book)

    def test_srt_and_docx_mapping(self):
        file = self.root / "audio.srt"
        put(file, "1\n00:00:02,420 --> 00:00:04,000\nСпикер 1: Подготовить\nматериалы.\n\n"
                  "2\n00:00:05,000 --> 00:00:08,020\n[неразборчиво]\n")
        data, entries = source_text.canonical_export(file)
        self.assertEqual(source_text.paragraphs(data), [e["text"] for e in entries])
        self.assertEqual((2420, "Спикер 1", "reported"), (entries[0]["start_ms"], entries[0]["speaker"], entries[0]["speaker_status"]))
        self.assertTrue(entries[1]["unclear"])
        self.assertEqual(8020, entries[1]["end_ms"])
        self.assertRaises(ValueError, source_text.evidence, entries[0], "Отменить")
        word = self.root / "export.docx"
        with ZipFile(word, "w") as archive:
            archive.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                             '<w:body><w:p><w:r><w:t>Один</w:t><w:br/><w:t>два</w:t></w:r></w:p><w:p/><w:p>'
                             '<w:r><w:t>Три</w:t></w:r></w:p></w:body></w:document>')
        data, entries = source_text.canonical_export(word)
        self.assertEqual("Один\nдва\n\nТри\n", data.decode())
        self.assertEqual(3, entries[1]["origin"]["docx_paragraph"])

    def test_single_text_preserves_bytes_and_resume_after_move(self):
        original = "Первый абзац\r\n\r\n[04:15] Ведущий: задача завтра.\r\n".encode()
        put(self.root / "Буквица.txt", original)
        result = flow.start(self.root)
        self.assertEqual("transcript_ready", result["stage"])
        case = flow.meeting_path(self.root, result["case_id"])
        self.assertEqual(original, (case / TEXT / "transcript.txt").read_bytes())
        self.assertEqual(255000, load(case / TEXT / "merged-transcript.json")[1]["start_ms"])
        self.assertIsNone(load(case / "manifest.json")["meeting_date"])
        dest = self.root.with_name("Перенесено")
        self.root.rename(dest)
        new_case = flow.meeting_path(dest, result["case_id"])
        self.assertEqual(2, flow.ensure_inputs(dest, new_case)["paragraphs"])
        self.assertEqual("resume", flow.start(dest)["action"])
        self.assertNotIn(str(self.root), (new_case / "manifest.json").read_text(encoding="utf-8"))
        self.assertTrue((new_case / INPUT / "rows.json").is_file())
        self.assertIn("legacy-", load(new_case / INPUT / "rows.json")[-1]["task_id"])
        self.assertTrue((dest / "Справочники/Участники проекта.md").is_file())

    def test_parallel_inputs_hash_copy_and_alias(self):
        put(self.root / "На столе.wav", b"one")
        put(self.root / "Входящие/Гость/На столе.wav", b"two")
        copies = ["На столе.wav", "Входящие/Гость/На столе.wav"]
        self.assertEqual("clarify", flow.start(self.root, mode="transcribe")["action"])
        result = flow.start(self.root, mode="transcribe", sources=copies,
                            layout="parallel", basis="Два микрофона, первый основной")
        case = flow.meeting_path(self.root, result["case_id"])
        info = flow.ensure_inputs(self.root, case)
        self.assertEqual(1, len(info["sources"]))
        self.assertNotEqual(info["sources"][0]["path"], info["parallel"][0]["path"])
        self.assertFalse((self.root / flow.ph.CURRENT_NAME).exists())
        put(self.root / "converted.mp3", b"encoded")
        flow.alias(self.root, result["case_id"], "converted.mp3", "Сверены речь и границы")
        self.assertFalse(flow.selection(self.root)["new"])
        self.assertRaises(ValueError, flow.start, self.root, mode="transcribe", sources=copies[::-1],
                          layout="parts", basis="иное")
        put(self.root / info["sources"][0]["path"], b"broken")
        self.assertRaises(ValueError, flow.ensure_inputs, self.root, case)

    def test_parts_and_duplicates(self):
        self.book.unlink()
        for name, value in [("два.wav", b"2"), ("один.wav", b"1"), ("дубль.wav", b"1")]:
            put(self.root / name, value)
        with self.assertRaises(ValueError):
            flow.start(self.root, mode="transcribe", sources=["один.wav", "дубль.wav"], layout="parts", basis="ряд")
        r = flow.start(self.root, mode="transcribe", sources=["один.wav", "два.wav"], layout="parts", basis="порядок в речи")
        case = flow.meeting_path(self.root, r["case_id"])
        info = flow.ensure_inputs(self.root, case)
        self.assertEqual(["один.wav", "два.wav"], [x["original"] for x in info["sources"]])
        checkpoint(self.root, case, "transcribed")
        self.assertEqual("repeat", flow.start(self.root, mode="transcribe", sources=["дубль.wav"])["action"])
        self.assertEqual("no_new_input", flow.start(self.root, mode="transcribe")["action"])
        put(self.root / "один.wav", b"new")
        self.assertEqual(["один.wav"], flow.selection(self.root, mode="transcribe")["sources"])

    def test_book_conflict_no_guess_missing_explicit_or_invalid_date(self):
        put(self.root / "Входящие/ещё.xlsx", b"different")
        put(self.root / "a.mp3", b"a")
        put(self.root / "b.mp3", b"b")
        self.assertEqual(2, len(flow.selection(self.root)["questions"]))
        self.assertRaises(ValueError, flow.selection, self.root, workbook="missing.xlsx")
        self.assertRaises(ValueError, flow.selection, self.root, sources=["missing.mp3"])
        self.assertRaises(ValueError, flow.start, self.root, meeting_date="2026-03-01")
        self.assertRaises(ValueError, flow.start, self.root, meeting_date="2026-02-31", date_basis="устно")
        for name in ("../file", "C:\\outside", "file::stream", "part/../file", "foo/."):
            if name != "foo/.":
                self.assertRaises(ValueError, local, self.root, name)
        self.assertEqual("Основа.xlsx", flow.selection(self.root, workbook="Основа.xlsx")["workbook"])

    def test_hypotheses_do_not_become_corrections_or_change_text(self):
        flow.initialize(self.root)
        vocabulary.confirm(self.root, "people", "Координатор", "Нужна проверка", hypothesis=True)
        vocabulary.confirm(self.root, "corrections", "Верный термин", "Заказчик подтвердил", previous="Вариант")
        vocabulary.build(self.root, self.book.read_bytes(), [])
        ctx = self.root / META / "context"
        self.assertTrue(any(x["value"] == "Координатор" for x in load(ctx / "unconfirmed.json")))
        self.assertEqual("confirmed", load(ctx / "corrections.json")[0]["status"])
        page = self.root / "Справочники/Участники проекта.md"
        put(page, page.read_text(encoding="utf-8") + "\nРучная пометка")
        vocabulary.build(self.root, self.book.read_bytes(), [])
        self.assertIn("Ручная пометка", page.read_text(encoding="utf-8"))

    def test_project_boundary_and_supplements(self):
        put(self.root / "Входящие/Дополнительные материалы/договор.txt", "Только справка")
        put(self.root / "Запись.mp3", b"new")
        put(self.root / "JOURNAL.md", "Служебное")
        self.assertEqual(["Запись.mp3"], flow.selection(self.root)["sources"])
        self.assertRaises(ValueError, flow.check_explicit, self.root, "output/bad.mp3", {"audio"})
        r = flow.start(self.root, mode="transcribe", materials=["Входящие/Дополнительные материалы/договор.txt"])
        case = flow.meeting_path(self.root, r["case_id"])
        self.assertEqual(1, len(flow.ensure_inputs(self.root, case)["materials"]))

    def test_duplicate_canonical_text_no_new_meeting(self):
        put(self.root / "first.txt", "Поручение.\n")
        r = flow.start(self.root)
        case = flow.meeting_path(self.root, r["case_id"])
        checkpoint(self.root, case, "published")
        put(self.root / "экспорт.txt", b"\xef\xbb\xbf" + "Поручение.\n".encode())
        self.assertFalse(flow.selection(self.root)["new"])
        self.assertEqual("repeat", flow.start(self.root, sources=["экспорт.txt"])["action"])
        self.assertEqual(1, len(list(flow.all_cases(self.root))))
