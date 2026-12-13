"""Synthetic fixtures check file provenance and transitions, never recognition quality."""
from copy import deepcopy
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import audio_tools
import listening
import project_flow as flow
import source_text
from mp_io import AUDIO, INPUT, META, REVIEWS, TEXT, checkpoint, load, put, sha256


def tone(path, seconds, level):
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", "NONE"))
        block = b"".join(v.to_bytes(2, "little", signed=True) * 8 for v in (level, -level))
        stream.writeframes(block * (1000 * seconds))


def passage(start, end, text, **fields):
    return {"start_ms": start, "end_ms": end, "text": text, **fields}


def observation(chunk, agent, **fields):
    return {"chunk": chunk["id"], "agent": agent, "audio_sha256": chunk["sha256"],
            "heard": [chunk["start_ms"], chunk["end_ms"]], "begin": "Тон в начале",
            "end": "Тон в конце", **fields}


class LocalUncertainty(unittest.TestCase):
    def test_text_quotes_and_multiple_markers(self):
        row = dict(passage(0, 10000, "Начать. [помехи] Далее. [неразборчиво]"), paragraph=1)
        questions = source_text.text_questions([row])
        self.assertEqual(len(questions), 2)
        source_text.require_clear_quote(row, "Далее.", questions)
        for quote in ("Начать. [помехи]", "[неразборчиво]", "нет такой цитаты"):
            with self.subTest(quote=quote), self.assertRaises(ValueError):
                source_text.require_clear_quote(row, quote, questions)
        self.assertRaises(ValueError, source_text.require_clear_quote, row, "Далее.", [{"paragraph": 1}])
        self.assertRaises(ValueError, source_text.unique_span, "нет нет", "нет")

    def test_local_quote_must_be_on_the_same_side_as_proof(self):
        row = dict(passage(0, 10000, "Начало [помехи] итог"), paragraph=1)
        q = source_text.text_questions([row])
        q[0].update(start_ms=2500, end_ms=4000)
        source_text.require_clear_interval(row, 0, 2500, q, "Начало")
        source_text.require_clear_interval(row, 4000, 9000, q, "итог")
        for a, b in ((1000, 3000), (4000, 5000), (-1, 600)):
            with self.subTest(a=a), self.assertRaises(ValueError):
                source_text.require_clear_interval(row, a, b, q, "Начало")

    def test_heard_must_be_exact_and_unambiguous(self):
        c = dict(id="chunk-001", sha256="e" * 64, start_ms=0, end_ms=17000)
        primary = observation(c, "p", segments=[passage(0, 13000, "Вопрос")])
        independent = observation(c, "i", findings=[], blind=True, no_findings="Только тон")
        for doc in (dict(primary, no_speech="Тихо"), dict(primary, heard=[False, 17000]),
                    dict(primary, heard=[0, 17000.0]), dict(primary, heard=[0, 16000])):
            self.assertRaises(ValueError, listening.validate_pass, "primary", c, doc)
        self.assertRaises(ValueError, listening.validate_pass, "independent", c,
                          dict(independent, findings=[dict(start_ms=1, end_ms=4, kind="вопрос", finding="Есть")]))

    def test_text_only_rebuilds_every_source_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "вход.txt").write_text("Первый [помехи] ответ.", encoding="utf-8")
            # Exercise the canonicalizer without a book or FFmpeg.
            case = root / "case"
            source_text.save_text(case, root / "вход.txt", "вход.txt", None)
            entry, = load(case / TEXT / "merged-transcript.json")
            q, = load(case / TEXT / "unresolved.json")
            self.assertEqual(q["span"], [7, 15])
            self.assertEqual(entry["text"][slice(*q["span"])], q["uncertain_quote"])
            source_text.require_clear_quote(entry, "ответ.", [q])


class ExtendedListening(unittest.TestCase):
    def setUp(self):
        try:
            audio_tools.ffmpeg_path()
        except ValueError as exc:
            self.skipTest(str(exc))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        flow.initialize(self.root)
        tone(self.root / "первая.wav", 17, 1200)

    def start(self, *, split=False, parallel=False, reference=False):
        if split:
            put(self.root / META / "settings.json", {"chunk_ms": 10000, "overlap_ms": 3000})
        sources = ["первая.wav"]
        options = {"mode": "transcribe"}
        if parallel:
            tone(self.root / "вторая.wav", 23, 1400)
            sources.append("вторая.wav")
            options.update(layout="parallel", basis="Первый телефон основной")
        if reference:
            (self.root / "сверка.txt").write_text("Проверить срок.", encoding="utf-8")
            sources.append("сверка.txt")
            options.update(mode="check", basis="Одна запись и её экспорт")
        result = flow.start(self.root, sources=sources, **options)
        self.case = flow.meeting_path(self.root, result["case_id"])
        self.ready = listening.prepare(self.root, self.case)
        self.chunks = listening.chunks(self.root, self.case)["chunks"]
        self.folder = self.case / TEXT

    def submit(self, index=0, *, text="Подготовить схему.", segments=None, findings=None):
        chunk = self.chunks[index]
        if segments is None:
            segments = [passage(1000, 10000, text, topic="Учебная тема")]
        main = observation(chunk, "A", segments=segments)
        if not segments:
            main["no_speech"] = "Речь отсутствует"
        blind = observation(chunk, "B", findings=findings or [], blind=True)
        if not findings:
            blind["no_findings"] = "На учебном тоне нет речи"
        listening.record(self.root, self.case, "primary", main)
        listening.record(self.root, self.case, "independent", blind)
        return {"boundaries": {}, "comparisons": {c["id"]: "Сопоставлены начало и конец учебного файла"
                                                  for c in self.chunks}, "matches": {}, "issues": []}

    def clips(self, a=6000, b=7000):
        return [c["path"] for c in audio_tools.extract(self.root, self.case, a, b)
                if c["start_ms"] < b and c["end_ms"] > a]

    def merge(self, doc):
        return listening.merge(self.root, self.case, doc)

    def verify(self):
        return listening.verify(self.root, self.case)

    def request(self, case=None):
        case = self.case if case is None else case
        return {"agent": "C", "source_sha256": sha256(case / TEXT / "transcript.txt"),
                "reason": "Повторная сверка", "changes": [
                    {"paragraph": 1, "before": "схему", "replacement": "чертёж", "interval": [6000, 7000],
                     "reason": "Учебная замена", "clips": self.clips()}]}

    def test_notes_times_and_original_reports_survive_resume(self):
        self.start(split=True)
        notes = "!begin Тон\n# Тема\n0:00 Начало.\n0:02.321 <quiet> [помехи]\n!end Шум"
        doc = listening.from_notes(self.root, self.case, "chunk-002", "A", notes)
        self.assertEqual([7000, 9321], [e["start_ms"] for e in doc["segments"]])
        self.assertEqual(doc["notes"], notes)
        self.assertEqual(doc["segments"][-1]["flags"], ["quiet", "unclear"])
        old = deepcopy(doc)
        del old["notes"]
        saved = listening.record(self.root, self.case, "primary", old)
        listening.record(self.root, self.case, "primary", doc)
        self.assertEqual(sha256(self.root / saved["recorded"]), saved["sha256"])
        new_doc = listening.from_notes(self.root, self.case, "chunk-001", "A",
                                       "!begin Тон\n!no_speech Сигнал\n!end Тон")
        listening.record(self.root, self.case, "primary", new_doc)
        status = listening.prepare(self.root, self.case)
        self.assertEqual(status["missing"]["primary"], [])
        self.assertEqual(status["missing"]["independent"], ["chunk-001", "chunk-002"])
        self.assertEqual(load(self.folder / "primary/chunk-002.json"), old)
        for malformed in (notes + "\n!end Ещё раз", notes + "\n# Заголовок", notes + "\n0:01 Раньше"):
            self.assertRaises(ValueError, listening.from_notes, self.root, self.case, "chunk-002", "A", malformed)

    def test_prepare_does_not_replace_a_sealed_manifest_or_candidate_list(self):
        self.start()
        self.submit()
        info = load(self.case / "manifest.json")
        for folder, name in ((AUDIO, "chunks-manifest.json"), (INPUT, "audio-metadata.json")):
            path = self.case / folder / name
            old = path.read_bytes()
            put(path, old + b" ")
            with self.subTest(name=name), self.assertRaises(ValueError):
                listening.prepare(self.root, self.case)
            self.assertEqual(path.read_bytes(), old + b" ")
            self.assertEqual(load(self.case / "manifest.json"), info)
            put(path, old)
        # A previous installation had no separate metadata pin. Preserve its accepted files.
        del info["audio_metadata_sha256"]
        flow.save_manifest(self.case, info)
        hashes = {p: sha256(p) for p in self.folder.rglob("*") if p.is_file()}
        listening.prepare(self.root, self.case)
        self.assertTrue(all(sha256(p) == h for p, h in hashes.items()))
        self.assertIn("audio_metadata_sha256", load(self.case / "manifest.json"))

    def test_status_checks_technical_scope_and_numeric_types(self):
        self.start()
        path = self.case / AUDIO / "coverage.json"
        report = load(path)
        for changed in (dict(report, covered_ms=16000), dict(report, gaps=[[0, 200]]),
                        dict(report, chunk_count=True), dict(report, scope="words_verified")):
            put(path, changed)
            self.assertRaises(ValueError, listening.progress, self.root, self.case)
            self.assertRaises(ValueError, listening.prepare, self.root, self.case)
            self.assertEqual(load(path), changed)

    def test_same_listener_cannot_swap_roles_across_chunks(self):
        self.start(split=True)
        listening.record(self.root, self.case, "primary",
                         observation(self.chunks[0], "Listener", segments=[], no_speech="Тон"))
        blind = observation(self.chunks[1], " listener ", blind=True, findings=[], no_findings="Тон")
        self.assertRaises(ValueError, listening.record, self.root, self.case, "independent", blind)
        self.assertFalse((self.folder / "independent/chunk-002.json").exists())

    def test_overlap_is_not_permission_to_remove_unrelated_replies(self):
        self.start(split=True)
        self.submit(segments=[passage(7000, 7800, "Да.", topic="Диалог")])
        doc = self.submit(1, segments=[passage(8000, 8500, "Да.")])
        doc["boundaries"] = {"chunk-002": {"review": "Два ответа",
                                           "duplicates": {"chunk-002:1": "chunk-001:1"}}}
        self.assertRaises(ValueError, self.merge, doc)
        doc["boundaries"]["chunk-002"]["duplicates"] = {}
        self.assertEqual(self.merge(doc)["paragraphs"], 2)

    def test_differing_boundary_requires_an_actual_wav(self):
        self.start(split=True)
        self.submit(segments=[passage(7100, 8400, "Не начинать.", topic="Условия")])
        doc = self.submit(1, segments=[passage(7200, 8700, "Начинать.")])
        boundary = {"review": "Сопоставлена частица", "duplicates": {"chunk-002:1": "chunk-001:1"}}
        doc["boundaries"] = {"chunk-002": boundary}
        self.assertRaises(ValueError, self.merge, doc)
        boundary["clips"] = self.clips(7000, 10000)
        self.assertEqual(self.merge(doc)["duplicates_removed"], 1)
        self.assertIn("B-chunk-002", load(self.folder / "relistening.json"))

    def test_supplement_recovers_a_missed_segment_without_editing_primary(self):
        self.start()
        finding = {"start_ms": 5400, "end_ms": 7000, "finding": "Восстановить запрос", "kind": "поручение"}
        doc = self.submit(segments=[], findings=[finding])
        doc["matches"] = {"F-chunk-001:1": "S-1"}
        doc["supplements"] = {"S-1": passage(5200, 7200, "Запросите схему.", topic="Проект",
                                                chunk="chunk-001", reason="Ответ был тихим", clips=[])}
        self.assertRaises(ValueError, self.merge, doc)
        doc["supplements"]["S-1"]["clips"] = self.clips()
        self.assertEqual(self.merge(doc)["supplements"], 1)
        self.assertEqual(load(self.folder / "primary/chunk-001.json")["segments"], [])
        self.assertEqual(load(self.folder / "merged-transcript.json")[0]["origin"]["segment"], "S-1")

    def test_disputed_match_and_local_unresolved_then_new_evidence(self):
        self.start()
        finding = {"start_ms": 6100, "end_ms": 6900, "finding": "Тихое слово", "kind": "условие",
                   "disputed": True}
        doc = self.submit(text="Подготовить схему. [помехи]", findings=[finding])
        doc["issues"] = [{"id": "Q-1", "segment": "chunk-001:1", "interval": [6000, 7000],
                          "question": "Есть условие?", "variants": [], "reason": "Шум", "clips": self.clips(),
                          "status": "unresolved", "risk": "Потеря запрета", "recommendation": "Уточнить условие",
                          "uncertain_quote": "[помехи]"}]
        doc["matches"] = {"F-chunk-001:1": "chunk-001:1"}
        self.assertRaises(ValueError, self.merge, doc)
        doc["matches"]["F-chunk-001:1"] = "Q-1"
        quality = self.merge(doc)
        self.assertEqual(quality["reported_heard_ms"], {"primary": 17000, "independent": 17000})
        q, = load(self.folder / "unresolved.json")
        self.assertEqual((q["start_ms"], q["end_ms"]), (6000, 7000))
        row, = load(self.folder / "merged-transcript.json")
        source_text.require_clear_quote(row, "Подготовить схему.", [q])
        self.assertRaises(ValueError, source_text.require_clear_quote, row, row["text"], [q])
        request = self.request()
        edit = request["changes"][0]
        edit.update(before="[помехи]", replacement="После визы.")
        self.assertRaises(ValueError, listening.revise, self.root, self.case, request)
        edit["resolves"] = ["Q-1"]
        listening.revise(self.root, self.case, request)
        self.assertEqual(self.verify()["unresolved"], 0)
        self.assertEqual(self.verify()["resolved"], 1)
        self.assertEqual((self.folder / "transcript.txt").read_text(encoding="utf-8"),
                         "Подготовить схему. После визы.")
        self.assertFalse(load(self.folder / "merged-transcript.json")[0]["unclear"])

    def test_revision_requires_the_right_before_text_full_proof_and_open_stage(self):
        self.start()
        report = self.submit()
        self.merge(report)
        self.assertEqual(self.merge(report), self.merge(report))
        self.assertRaises(ValueError, listening.prepare, self.root, self.case)
        self.assertRaises(ValueError, self.merge, dict(report, topics={"chunk-001:1": "Другая тема"}))
        request = self.request()
        for change in ({"before": "другую строку"}, {"before": "Подготовить схему."},
                       {"clips": []}, {"interval": [0, 1000]}):
            bad = deepcopy(request)
            bad["changes"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                listening.revise(self.root, self.case, bad)
        put(self.case / REVIEWS / "independent-items.json", {"excerpt": "Записано ранее"})
        self.assertRaises(ValueError, listening.revise, self.root, self.case, request)
        self.assertFalse((self.folder / "versions").exists())
        self.assertEqual(self.verify()["paragraphs"], 1)

    def test_interruption_when_committing_first_merge(self):
        self.start()
        report = self.submit()
        with patch.object(flow, "seal_text", side_effect=OSError("учебный обрыв")):
            self.assertRaises(OSError, self.merge, report)
        self.assertTrue((self.case / listening.PENDING).is_file())
        listening.recover(self.root, self.case)
        self.assertFalse((self.case / listening.PENDING).exists())
        self.assertEqual(self.verify()["paragraphs"], 1)
        self.assertIsNone(listening.recover(self.root, self.case))

    def test_recovery_of_revision_never_overwrites_a_third_version(self):
        self.start()
        self.merge(self.submit())
        request = self.request()
        with patch.object(flow, "seal_text", side_effect=OSError("учебный обрыв")):
            self.assertRaises(OSError, listening.revise, self.root, self.case, request)
        path = self.folder / "transcript.txt"
        intended = path.read_bytes()
        put(path, "Чужая правка.")
        self.assertRaises(ValueError, listening.recover, self.root, self.case)
        self.assertEqual(path.read_text(encoding="utf-8"), "Чужая правка.")
        put(path, intended)
        listening.recover(self.root, self.case)
        self.assertEqual(self.verify()["revision"], 1)
        response = listening.revise(self.root, self.case, request)
        self.assertEqual(response["action"], "already_revised")
        self.assertEqual(response["revision"]["number"], 1)

    def test_revision_chain_date_change_and_old_snapshot_tampering(self):
        self.start()
        self.merge(self.submit())
        first = self.request()
        listening.revise(self.root, self.case, first)
        saved = self.folder / "versions/V-000001/transcript.txt"
        self.assertEqual(sha256(saved), first["source_sha256"])
        second = self.request()
        second["changes"][0].update(before="чертёж", replacement="план")
        info = load(self.case / "manifest.json")
        info["meeting_date"] = "2024-01-03"
        info["date_basis"] = "Учебное свидетельство"
        flow.save_manifest(self.case, info)
        put(self.folder / "Расшифровка.md", listening.markdown(self.case, info["meeting_date"]))
        listening.revise(self.root, self.case, second)
        self.assertEqual(self.verify()["revision"], 2)
        self.assertEqual(sha256(self.folder / "versions/V-000002/transcript.txt"), second["source_sha256"])
        self.assertRaises(ValueError, listening.revise, self.root, self.case, first)
        put(saved, "Подмена прежнего текста.")
        self.assertRaises(ValueError, self.verify)

    def test_revised_copy_uses_its_parent_source_and_preserves_parent(self):
        self.start()
        self.merge(self.submit())
        listening.revise(self.root, self.case, self.request())
        prior = load(self.case / "manifest.json")
        child = self.root / META / "corrections/C-000001"
        shutil.copytree(self.folder, child / TEXT)
        flow.save_manifest(child, dict(prior, parent_case=self.case.name, case_id=child.name))
        checkpoint(self.root, child, "transcript_ready")
        correction = self.request(child)
        correction["changes"][0].update(before="чертёж", replacement="план")
        listening.revise(self.root, child, correction)
        self.assertEqual(listening.verify(self.root, child)["revision"], 2)
        self.assertEqual(self.verify()["revision"], 1)
        self.assertEqual(sha256(self.folder / "transcript.txt"), prior["source_sha256"])
        put(child / TEXT / "primary/chunk-001.json", {})
        self.assertRaises(ValueError, listening.verify, self.root, child)

    def test_new_unclear_then_confirmed_without_changing_content(self):
        self.start()
        self.merge(self.submit())
        request = self.request()
        request["changes"][0].update(status="unresolved", replacement="[помехи]",
                                     uncertain_quote="[помехи]", question="Что подготовить?", variants=[],
                                     risk="Неизвестен объект", recommendation="Уточнить")
        new = listening.revise(self.root, self.case, request)
        self.assertEqual(new["unresolved"], 1)
        confirmation = self.request()
        confirmation["changes"][0].update(status="confirmed", before="[помехи]", replacement="[помехи]")
        answer = listening.revise(self.root, self.case, confirmation)
        self.assertEqual(answer["source_sha256"], new["source_sha256"])
        self.assertEqual(self.verify()["unresolved"], 1)
        self.assertEqual(self.verify()["revision"], 2)

    def test_wav_after_revision_remains_required(self):
        self.start()
        self.merge(self.submit())
        request = self.request()
        listening.revise(self.root, self.case, request)
        wav = self.root / request["changes"][0]["clips"][0]
        put(wav.with_suffix(".json"), dict(load(wav.with_suffix(".json")), source_sha256="0" * 64))
        self.assertRaises(ValueError, self.verify)

    def test_parallel_tracks_keep_their_own_lengths_and_monotonic_anchors(self):
        self.start(parallel=True)
        other, = self.ready["parallel"]
        self.assertEqual((self.ready["duration_ms"], other["duration_ms"]), (17000, 23000))
        report = self.submit()
        track = {"status": "aligned", "alignment": "Сопоставлены два события", "result": "Без дополнений",
                 "anchors": [{"main_ms": 1000, "parallel_ms": 1500, "basis": "Первый сигнал"}],
                 "checked": {"chunk-001": "Проверено время сигнала"}}
        report["parallel"] = {other["sha256"]: track}
        self.assertRaises(ValueError, self.merge, report)
        track["anchors"].append({"main_ms": 14000, "parallel_ms": 500, "basis": "Второй сигнал"})
        self.assertRaises(ValueError, self.merge, report)
        track["anchors"][1]["parallel_ms"] = 14500
        quality = self.merge(report)
        self.assertEqual(quality["duration_ms"], 17000)
        self.assertEqual(quality["parallel"][other["sha256"]]["main_minus_parallel_ms"], [-500, -500])
        self.assertEqual(self.verify()["covered_ms"], 17000)

    def test_unconfirmed_sync_does_not_authorize_linking_to_primary_questions(self):
        self.start(parallel=True)
        other, = self.ready["parallel"]
        report = self.submit()
        track = {"status": "unconfirmed", "alignment": "Совпадение не найдено", "result": "Отдельные наблюдения",
                 "checked": {"chunk-001": "Фрагмент без опорных событий"}, "issues": ["Q-1"]}
        report["parallel"] = {other["sha256"]: track}
        self.assertRaises(ValueError, self.merge, report)
        track["issues"] = []
        self.assertEqual(self.merge(report)["parallel"][other["sha256"]]["main_minus_parallel_ms"], [])
        path = self.root / other["folder"] / AUDIO / "coverage.json"
        put(path, dict(load(path), gaps=[[0, 1]]))
        self.assertRaises(ValueError, self.verify)

    def test_comparison_can_report_absence_of_supplied_speech_without_faking_an_utterance(self):
        self.start(reference=True)
        report = self.submit(segments=[])
        report["reference"] = {"1": {"target": "chunk-001", "status": "not_heard", "interval": [0, 17000],
                                     "result": "Звуковая дорожка содержит только сигнал", "clips": self.clips()}}
        self.assertRaises(ValueError, self.merge, report)
        report["reference"]["1"]["clips"] = self.clips(0, 17000)
        self.assertEqual(self.merge(report)["paragraphs"], 0)
        self.assertIn("T-1", load(self.folder / "relistening.json"))
        put(self.case / INPUT / "reference" / TEXT / "transcript.txt", "Подмена.")
        self.assertRaises(ValueError, self.verify)


if __name__ == "__main__":
    unittest.main()
