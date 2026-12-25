"""Integration: text digest identifies bytes, not necessarily a real-world meeting."""
from pathlib import Path
import tempfile
import shutil
import sys
import unittest

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))
import project_flow as flow
import protocol_history as ph
import meeting
import listening
import audio_tools
from test_listening import signal, report, line
import publication as pub
import history_index
from mp_io import put, load, META, INPUT, TEXT, DECISIONS, sha256
import test_review as fixtures


class DistinctMeetingIdentity(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        shutil.copyfile(SKILL / "assets/demo/input.xlsx", self.root / "План.xlsx")
        self.first = self.start("first.srt", 1, "2026-12-01")
        fixtures.decide_basic(self.root, self.first)
        self.first_run = pub.publish(self.root, self.first)

    def start(self, name, begin, date, basis=None):
        path = self.root / name
        put(path, f"1\n00:00:{begin:02d},000 --> 00:00:{begin+1:02d},000\nA: Проверить комплектность завтра.\n")
        kwargs = dict(sources=[name], meeting_date=date, date_basis="Дата подтверждена заказчиком")
        if basis:
            kwargs["separate_event_basis"] = basis
        result = flow.start(self.root, **kwargs)
        self.assertEqual("created", result["action"], result)
        return flow.meeting_path(self.root, result["case_id"])

    def second(self):
        return self.start("second.srt", 31, "2026-12-02", "Заказчик подтвердил отдельное совещание и отдельную запись.")

    def test_confirmed_distinct_meeting_published_retried_and_first_corrected(self):
        second = self.second()
        self.assertEqual(sha256(self.first / TEXT / "transcript.txt"), sha256(second / TEXT / "transcript.txt"))
        self.assertNotEqual(load(self.first / "manifest.json")["set_sha256"], load(second / "manifest.json")["set_sha256"])
        fixtures.decide_basic(self.root, second)
        second_run = pub.publish(self.root, second)
        self.assertEqual(2, pub.verify_project(self.root)["history"]["runs"])
        canonical = sha256(second / TEXT / "transcript.txt")
        self.assertEqual([self.first.name, second.name], flow.registry(self.root)["canonical_sources"][canonical])
        source_index = load(self.root / META / "indexes/source-index.json")
        self.assertEqual({self.first.name, second.name}, {entry["meeting_id"] for entry in source_index[canonical]})
        self.assertEqual("01.12.2026", ph.read_rows((self.root / ph.CURRENT_NAME).read_bytes())[12]["K"])
        self.assertEqual("02.12.2026", ph.read_rows((self.root / ph.CURRENT_NAME).read_bytes())[13]["K"])
        self.assertEqual(self.first_run, pub.publish(self.root, self.first))
        self.assertEqual(second_run, pub.publish(self.root, second))
        for filename, case, day in (("first.srt", self.first, "2026-12-01"), ("second.srt", second, "2026-12-02")):
            result = flow.start(self.root, sources=[filename], meeting_date=day, date_basis="Подтверждена")
            self.assertEqual(("repeat", case.name), (result["action"], result["case_id"]))
            self.assertTrue(history_index.search(self.root, meeting_id=case.name))
        result = flow.correction(self.root, self.first.name, "Уточнить условие первого поручения")
        self.assertEqual(self.first_run["run"], result["corrects_run"])
        corrected = flow.meeting_path(self.root, result["case_id"])
        def adjust(draft):
            draft["operations"] = [{"op": "UPDATE", "row": 12, "items": ["T1"], "reason": "Тот же результат",
                                    "chronology": "Сопоставлена актуальная строка",
                                    "values": {"J": "Условия: согласовать с заказчиком."}}]
        fixtures.decide_basic(self.root, corrected, adjust)
        third_run = pub.publish(self.root, corrected)
        runs = flow.history(self.root)
        self.assertEqual([self.first.name, second.name, self.first.name], [m["meeting_id"] for _, m in runs])
        self.assertEqual([self.first_run["run"], second_run["run"], third_run["run"]], [p.name for p, _ in runs])
        self.assertEqual(3, pub.verify_project(self.root)["history"]["runs"])
        self.assertEqual(3, history_index.build(self.root)["runs"])

    def test_check_does_not_assign_canonical_copy_to_unrelated_known_audio(self):
        wav = self.root / "unrelated.wav"
        signal(wav, seconds=4)
        flow.start(self.root, sources=[wav.name], mode="transcribe", meeting_date="2026-12-03",
                   date_basis="Подтверждена")
        copy = self.root / "first-copy.srt"
        put(copy, b"\xef\xbb\xbf" + (self.root / "first.srt").read_bytes())
        with self.assertRaises(ValueError):
            flow.start(self.root, sources=[wav.name, copy.name], mode="check")

    def test_logical_line_endings_repeat_without_rewriting_canonical_bytes(self):
        lf = self.root / "lf.txt"
        crlf = self.root / "crlf.txt"
        payload = "Проверить другое.\n\nДо согласования.".encode()
        put(lf, payload)
        result = flow.start(self.root, sources=[lf.name], meeting_date="2026-12-03",
                            date_basis="Подтверждена заказчиком")
        case = flow.meeting_path(self.root, result["case_id"])
        fixtures.decide_basic(self.root, case)
        pub.publish(self.root, case)
        archive = flow.history(self.root)[-1][0]
        self.assertEqual(payload, (archive / "source.txt").read_bytes())
        put(crlf, payload.replace(b"\n", b"\r\n"))
        self.assertNotEqual(sha256(lf), sha256(crlf))
        repeated = flow.start(self.root, sources=[crlf.name], meeting_date="2026-12-03",
                              date_basis="Подтверждена")
        self.assertEqual(("repeat", case.name), (repeated["action"], repeated["case_id"]))
        conflict = flow.start(self.root, sources=[crlf.name], meeting_date="2026-12-04",
                              date_basis="Подтверждена")
        self.assertEqual("clarify", conflict["action"])
        self.assertEqual(2, len(flow.history(self.root)))
        self.assertEqual(payload, (archive / "source.txt").read_bytes())

    def test_raw_alias_with_canonical_hash_still_resolves_one_event(self):
        second = self.second()
        fixtures.decide_basic(self.root, second)
        pub.publish(self.root, second)
        canonical = sha256(second / TEXT / "transcript.txt")
        raw_alias = self.root / "canonical-alias.txt"
        put(raw_alias, (second / TEXT / "transcript.txt").read_bytes())
        self.assertEqual(canonical, sha256(raw_alias))
        inquiry = flow.start(self.root, sources=[raw_alias.name])
        self.assertEqual("clarify", inquiry["action"])
        flow.alias(self.root, second.name, raw_alias.name, "Подтверждена копия второй записи")
        result = flow.start(self.root, sources=[raw_alias.name])
        self.assertEqual(("repeat", second.name), (result["action"], result["case_id"]))
        self.assertEqual([self.first.name, second.name], flow.registry(self.root)["canonical_sources"][canonical])
        self.assertEqual(second.name, flow.registry(self.root)["sources"][canonical])
        with self.assertRaises(ValueError):
            flow.alias(self.root, self.first.name, raw_alias.name, "Несовместимый повтор")

    def test_legacy_managed_archive_without_identity_replays_exactly_and_collision_fails_closed(self):
        put(self.root / "old.srt", "1\n00:00:11,000 --> 00:00:12,000\nПроверить другое.\n")
        result = flow.start(self.root, sources=["old.srt"], meeting_date="2026-12-03",
                            date_basis="Подтверждена")
        old = flow.meeting_path(self.root, result["case_id"])
        # Construct pre-migration managed checkpoint; do not rewrite any archive.
        info = load(old / "manifest.json")
        info.pop("event_identity")
        (old / INPUT / "event-identity.json").unlink()
        flow.save_manifest(old, info)
        fixtures.decide_basic(self.root, old)
        archived = pub.publish(self.root, old)
        archive = self.root / META / "history" / archived["run"]
        manifest_hash = sha256(archive / "manifest.json")
        plan = load(old / DECISIONS / "decisions.json")
        self.assertNotIn("event_identity", plan)
        current = self.root / ph.CURRENT_NAME
        self.assertEqual(archive, ph.apply_run(current, old / TEXT / "transcript.txt", plan, self.root,
                                              project=True, expected_current_sha256=sha256(current)))
        self.assertEqual(manifest_hash, sha256(archive / "manifest.json"))
        put(self.root / "old-collision.srt", "1\n00:00:21,000 --> 00:00:22,000\nПроверить другое.\n")
        with self.assertRaises(ValueError):
            flow.start(self.root, sources=["old-collision.srt"], meeting_date="2026-12-04",
                       date_basis="Подтверждена", separate_event_basis="Отдельная встреча")
        self.assertEqual(2, pub.verify_project(self.root)["history"]["runs"])

    def test_explicit_audio_distinction_scoped_to_named_prior_event(self):
        try:
            audio_tools.ffmpeg_path()
        except ValueError as exc:
            self.skipTest(str(exc))
        # Audio merge emits no terminal newline. Start a first text case whose
        # exact bytes match the synthetic merged transcript.
        text = self.root / "prior.txt"
        put(text, "Проверить комплектность завтра.")
        result = flow.start(self.root, sources=[text.name], meeting_date="2026-12-03",
                            date_basis="Подтверждена заказчиком")
        prior = flow.meeting_path(self.root, result["case_id"])
        fixtures.decide_basic(self.root, prior)
        pub.publish(self.root, prior)
        wav = self.root / "next.wav"
        signal(wav, seconds=4)
        result = flow.start(self.root, sources=[wav.name], meeting_date="2026-12-04",
                            date_basis="Подтверждена заказчиком", separate_event_basis="Отдельная запись",
                            separate_from=[prior.name])
        case = flow.meeting_path(self.root, result["case_id"])
        listening.prepare(self.root, case)
        chunk, = listening.chunks(self.root, case)["chunks"]
        phrase = text.read_text(encoding="utf-8")
        listening.record(self.root, case, "primary", report("A", chunk, segments=[line(0, 4000, phrase, topic="Проверка")]))
        listening.record(self.root, case, "independent", report("B", chunk, blind=True, findings=[], no_findings="Никаких важных расхождений"))
        listening.merge(self.root, case, {"boundaries": {}, "matches": {}, "issues": [],
                                         "comparisons": {chunk["id"]: "Текст сверен"}})
        self.assertEqual(sha256(prior / TEXT / "transcript.txt"), sha256(case / TEXT / "transcript.txt"))
        def context(draft):
            draft["operations"] = []
            draft["context"] = [{"id": "T1", "reason": "Повторное обсуждение"}]
        fixtures.decide_basic(self.root, case, context)
        pub.publish(self.root, case)
        self.assertEqual(3, pub.verify_project(self.root)["history"]["runs"])

    def test_date_changed_to_colliding_event_blocks_second_publication(self):
        second = self.second()
        meeting.set_day(self.root, second, "2026-12-01", "Изменена дата")
        with self.assertRaises(ValueError):
            fixtures.decide_basic(self.root, second)
        self.assertEqual(1, len(flow.history(self.root)))

    def test_prior_source_tampered_after_review_blocks_application(self):
        second = self.second()
        fixtures.decide_basic(self.root, second)
        source = self.root / load(self.first / "manifest.json")["sources"][0]["path"]
        put(source, "tampered snapshot")
        before = sha256(self.root / ph.CURRENT_NAME)
        with self.assertRaises(ValueError):
            pub.publish(self.root, second)
        self.assertEqual(before, sha256(self.root / ph.CURRENT_NAME))
        self.assertEqual(1, len(flow.history(self.root)))

    def test_explicit_basis_cannot_relabel_exact_source_or_same_date(self):
        same = flow.start(self.root, sources=["first.srt"], meeting_date="2026-12-02",
                          date_basis="Дата подтверждена", separate_event_basis="Отдельная встреча")
        self.assertEqual("clarify", same["action"])
        put(self.root / "other.srt", "1\n00:00:31,000 --> 00:00:32,000\nA: Проверить комплектность завтра.\n")
        with self.assertRaises(ValueError):
            flow.start(self.root, sources=["other.srt"], meeting_date="2026-12-01",
                       date_basis="Дата подтверждена", separate_event_basis="Отдельная встреча")
        self.assertEqual(1, len(list(flow.all_cases(self.root))))

    def test_unrelated_confirmation_is_not_blanket_permission(self):
        put(self.root / "unrelated.srt", "1\n00:00:31,000 --> 00:00:32,000\nA: Другой текст.\n")
        with self.assertRaises(ValueError):
            flow.start(self.root, sources=["unrelated.srt"], meeting_date="2026-12-02",
                       date_basis="Дата подтверждена", separate_event_basis="Отдельная встреча")

    def test_identity_schema_accepts_new_and_legacy_and_requires_complete_proof(self):
        try:
            from jsonschema import Draft202012Validator, FormatChecker
            from referencing import Registry, Resource
        except ImportError:
            self.skipTest("Не установлен необязательный jsonschema")
        schema_dir = SKILL / "schemas"
        schemas = {p.stem.split(".")[0]: load(p) for p in schema_dir.glob("*.schema.json")}
        registry = Registry().with_resources((schema["$id"], Resource.from_contents(schema))
                                             for schema in schemas.values())
        second = self.second()
        fixtures.decide_basic(self.root, second)
        pub.publish(self.root, second)
        run = flow.history(self.root)[-1][0]
        docs = {"meeting": load(second / "manifest.json"),
                "decisions": load(second / DECISIONS / "decisions.json"),
                "history": load(run / "manifest.json")}
        for name, doc in docs.items():
            with self.subTest(schema=name):
                validator = Draft202012Validator(schemas[name], registry=registry, format_checker=FormatChecker())
                validator.validate(doc)
                legacy = {key: value for key, value in doc.items()
                          if key not in {"event_identity", "source_logical_sha256"}}
                validator.validate(legacy)
                malformed = dict(doc, event_identity=dict(doc["event_identity"], set_sha256="not a hash"))
                self.assertFalse(validator.is_valid(malformed))
                if name != "meeting":
                    incomplete = dict(doc)
                    incomplete.pop("source_logical_sha256")
                    self.assertFalse(validator.is_valid(incomplete))

    def test_removed_manifest_identity_cannot_hide_existing_pin(self):
        put(self.root / "pin.txt", "Иной вопрос.")
        created = flow.start(self.root, sources=["pin.txt"], meeting_date="2026-12-03",
                             date_basis="Подтверждена заказчиком")
        case = flow.meeting_path(self.root, created["case_id"])
        info = load(case / "manifest.json")
        info.pop("event_identity")
        flow.save_manifest(case, info)
        self.assertTrue((case / INPUT / "event-identity.json").is_file())
        with self.assertRaises(ValueError):
            flow.ensure_inputs(self.root, case)

    def test_existing_managed_case_cannot_omit_identity_in_low_level_publication(self):
        put(self.root / "unrelated.txt", "Иной вопрос.")
        created = flow.start(self.root, sources=["unrelated.txt"], meeting_date="2026-12-03",
                             date_basis="Подтверждена заказчиком")
        case = flow.meeting_path(self.root, created["case_id"])
        fixtures.decide_basic(self.root, case)
        plan = load(case / DECISIONS / "decisions.json")
        current = self.root / ph.CURRENT_NAME
        before = sha256(current)
        plan.pop("event_identity")
        plan.pop("source_logical_sha256")
        with self.assertRaises(ValueError):
            ph.apply_run(current, case / TEXT / "transcript.txt", plan, self.root,
                         project=True, expected_current_sha256=before)
        self.assertEqual(before, sha256(current))
        self.assertEqual(1, len(flow.history(self.root)))
        # Omitting the case ID too cannot disguise a known managed meeting.
        plan.pop("case_id")
        with self.assertRaises(ValueError):
            ph.apply_run(current, case / TEXT / "transcript.txt", plan, self.root,
                         project=True, expected_current_sha256=before)
        self.assertEqual(before, sha256(current))

    def test_low_level_identity_forgery_with_valid_shape_rejected(self):
        plan = load(self.first / DECISIONS / "decisions.json")
        current = self.root / ph.CURRENT_NAME
        plan.update(case_id="M-000002", meeting_id="M-000002", meeting_date="2026-12-02",
                    workbook_sha256=sha256(current))
        forged = dict(plan["event_identity"], meeting_id="M-000002", set_sha256="7"*64,
                      raw_sha256=["8"*64], date="2026-12-02", separate_event_basis="Выдумано",
                      separate_from=["M-000001"])
        plan["event_identity"] = forged
        plan["operations"] = []
        plan["dispositions"] = []
        plan["items"] = []
        plan["constraints"] = []
        self.assertTrue(ph._separate_events(plan, flow.history(self.root)[0][1]))
        with self.assertRaisesRegex(ValueError, "Нет сохранённой обработки"):
            ph.apply_run(current, self.first / TEXT / "transcript.txt", plan, self.root,
                         project=True, expected_current_sha256=sha256(current))
        self.assertEqual(1, len(flow.history(self.root)))

    def test_forged_decision_metadata_cannot_bypass_case_identity(self):
        plan = load(self.first / DECISIONS / "decisions.json")
        current = self.root / ph.CURRENT_NAME
        plan.update(case_id="M-000002", meeting_id="M-000002", meeting_date="2026-12-02",
                    workbook_sha256=sha256(current), separate_event_basis="Выдумано", source_set_sha256="7"*64)
        plan["operations"] = []
        plan["dispositions"] = []
        plan["items"] = []
        plan["constraints"] = []
        with self.assertRaises(ValueError):
            ph.apply_run(current, self.first / TEXT / "transcript.txt", plan, self.root,
                         project=True, expected_current_sha256=sha256(current))
        self.assertEqual(1, len(flow.history(self.root)))


if __name__ == "__main__":
    unittest.main()
