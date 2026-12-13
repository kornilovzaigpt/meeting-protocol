from pathlib import Path
import tempfile
import sys
import unittest
import wave
from copy import deepcopy

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import project_flow as flow
import audio_tools
import listening
from mp_io import put, load, META, TEXT


def signal(path, seconds=17):
    with wave.open(str(path), "wb") as w:
        w.setparams((1, 2, 16000, 0, "NONE", "NONE"))
        w.writeframes((b"\0\x10" * 10 + b"\0\xf0" * 10) * (800 * seconds))


def report(agent, chunk, **values):
    return {"chunk": chunk["id"], "agent": agent, "audio_sha256": chunk["sha256"],
            "heard": [chunk["start_ms"], chunk["end_ms"]], "begin": "первое наблюдение",
            "end": "последнее наблюдение", **values}


def line(a, b, text, **opts):
    return {"start_ms": a, "end_ms": b, "text": text, **opts}


class ListeningTests(unittest.TestCase):
    def setUp(self):
        try:
            audio_tools.ffmpeg_path()
        except ValueError as exc:
            self.skipTest(str(exc))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        signal(self.root / "тест.wav")
        flow.initialize(self.root)
        put(self.root / META / "settings.json", {"chunk_ms": 10000, "overlap_ms": 3000})
        r = flow.start(self.root, mode="transcribe")
        self.case = flow.meeting_path(self.root, r["case_id"])
        self.assertEqual(2, listening.prepare(self.root, self.case)["chunks"])
        self.chunks = listening.chunks(self.root, self.case)["chunks"]
        self.first = report("test-A", self.chunks[0], segments=[
            line(0, 6200, "Проверка.", topic="Условия"), line(7200, 9300, "Не начинать.")])
        self.second = report("test-A", self.chunks[1], segments=[
            line(7300, 9400, "Не начинать."), line(9600, 17000, "До согласования.", flags=["quiet"])])
        self.independent = [report("test-B", c, blind=True, findings=[
            {"kind": "запрет", "finding": "Не начинать", "start_ms": 7300, "end_ms": 9300}]) for c in self.chunks]
        self.review = {"boundaries": {"chunk-002": {"review": "Запрет слышен в обоих фрагментах",
                       "duplicates": {"chunk-002:1": "chunk-001:2"}}},
                       "matches": {"F-chunk-001:1": "chunk-001:2", "F-chunk-002:1": "chunk-002:1"},
                       "issues": [], "comparisons": {"chunk-001": "Запрет совпал", "chunk-002": "Условие сохранено"}}

    def submit(self):
        for doc in (self.first, self.second):
            listening.record(self.root, self.case, "primary", doc)
        for doc in self.independent:
            listening.record(self.root, self.case, "independent", doc)

    def test_incomplete_blind_pass_and_tamper(self):
        listening.record(self.root, self.case, "primary", self.first)
        self.assertRaises(ValueError, listening.merge, self.root, self.case, self.review)
        doc = deepcopy(self.independent[0])
        doc["agent"] = "test-A"
        self.assertRaises(ValueError, listening.record, self.root, self.case, "independent", doc)
        doc = deepcopy(self.first)
        doc["heard"][1] -= 50
        self.assertRaises(ValueError, listening.record, self.root, self.case, "primary", doc)
        doc = deepcopy(self.second)
        doc["segments"][1].update(speaker="Участник", speaker_status="confirmed")
        self.assertRaises(ValueError, listening.record, self.root, self.case, "primary", doc)
        self.assertEqual(["chunk-002"], listening.prepare(self.root, self.case)["missing"]["primary"])
        put(self.case / TEXT / "primary/chunk-001.json", doc)
        self.assertRaises(ValueError, listening.progress, self.root, self.case)

    def test_no_loss_no_duplicate_no_silent_rewrite(self):
        self.submit()
        dup = self.review["boundaries"]["chunk-002"]["duplicates"]
        for bad in [{}, {"chunk-001:1": "chunk-002:1"}, {"chunk-002:2": "chunk-001:2"}]:
            self.review["boundaries"]["chunk-002"]["duplicates"] = bad
            self.assertRaises(ValueError, listening.merge, self.root, self.case, self.review)
        self.review["boundaries"]["chunk-002"]["duplicates"] = dup
        quality = listening.merge(self.root, self.case, self.review)
        self.assertEqual((3, 1, 2), (quality["paragraphs"], quality["duplicates_removed"], quality["independent_chunks"]))
        stored = (self.case / TEXT / "transcript.txt").read_text(encoding="utf-8")
        self.assertEqual("Проверка.\n\nНе начинать.\n\nДо согласования.", stored)
        self.assertEqual(17000, listening.verify(self.root, self.case)["covered_ms"])
        put(self.case / TEXT / "transcript.txt", stored.replace("Не ", ""))
        self.assertRaises(ValueError, listening.verify, self.root, self.case)

    def test_disputed_negation_must_be_reheard(self):
        self.first["segments"][1].update(text="[неразборчиво] начинать.", flags=["unclear", "cut"])
        self.submit()
        self.assertRaises(ValueError, listening.merge, self.root, self.case, self.review)
        clips = audio_tools.extract(self.root, self.case, 7000, 9500, "slow")
        self.review["issues"] = [{"id": "Q-1", "segment": "chunk-001:2", "status": "unresolved",
                                  "question": "Есть ли отрицание?", "variants": ["начинать", "не начинать"],
                                  "risk": "Неверное разрешение", "recommendation": "Уточнить у руководителя",
                                  "reason": "Речи перекрываются", "clips": [clips[0]["path"]]}]
        self.review["matches"]["F-chunk-001:1"] = "Q-1"
        self.assertEqual(1, listening.merge(self.root, self.case, self.review)["unresolved"])
        self.assertEqual(2, load(self.case / TEXT / "unresolved.json")[0]["paragraph"])
        self.assertRaises(ValueError, listening.merge, self.root, self.case, dict(self.review, matches={}))
        self.review["issues"][0].update(status="resolved", replacement="Не начинать.", reason="Слышна частица")
        self.assertEqual(1, listening.merge(self.root, self.case, self.review)["resolved"])
        self.assertEqual(0, listening.verify(self.root, self.case)["unresolved"])
