"""Public CLI quality contract. All data are synthetic, no audio/model/API."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "asr_quality.py"


def stamp(ms):
    h, rest = divmod(ms, 3600000)
    m, rest = divmod(rest, 60000)
    s, milli = divmod(rest, 1000)
    return f"{h:02}:{m:02}:{s:02},{milli:03}"


class QualityCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def srt(self, name, cues):
        path = self.root / (name + ".srt")
        path.write_text("\n\n".join(
            f"{i}\n{stamp(a)} --> {stamp(b)}\n{text}"
            for i, (a, b, text) in enumerate(cues, 1))
            + ("\n" if cues else ""), encoding="utf-8")
        return path

    def jsonfile(self, name, value):
        path = self.root / (name + ".json")
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return path

    def fact(self, id, a, b, expected, forbidden=()):
        return dict(id=id, start_ms=a, end_ms=b, expected=expected,
                    forbidden=list(forbidden), category="test")

    def invoke(self, ref, candidates, *, facts=None, maps=None, output=None):
        cmd = [sys.executable, "-B", str(SCRIPT), "--reference", str(ref)]
        for name, path in candidates.items():
            cmd.extend(["--candidate", f"{name}={path}"])
        if facts is not None:
            cmd.extend(["--critical-fields", str(facts)])
        if maps is not None:
            cmd.extend(["--speaker-map", str(maps)])
        if output is not None:
            cmd.extend(["--out", str(output)])
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")

    def report(self, ref, candidates, **kwargs):
        result = self.invoke(ref, candidates, **kwargs)
        self.assertEqual(0, result.returncode, result.stderr)
        output = kwargs.get("output")
        report = json.loads(output.read_text(encoding="utf-8") if output else result.stdout)
        self.assertEqual(1, report["schema_version"])
        self.assertEqual(set(candidates), set(report["candidates"]))
        return report["candidates"]

    def statuses(self, result):
        return {r["id"]: r["status"] for r in result["critical_fields"]["results"]}

    def test_exact_metrics_and_unknown_speaker_without_map(self):
        ref = self.srt("gold", [(0, 1000, "кот")])
        run = self.srt("candidate", [(0, 1000, "кит")])
        score = self.report(ref, {"a": run})["a"]
        self.assertEqual(1, score["wer"]["errors"])
        self.assertEqual(1, score["wer"]["reference_units"])
        self.assertEqual(1.0, score["wer"]["rate"])
        self.assertEqual(1, score["cer"]["errors"])
        self.assertEqual(3, score["cer"]["reference_units"])
        self.assertAlmostEqual(1 / 3, score["cer"]["rate"])
        self.assertIsNone(score["speakers"])

    def test_identical_candidates_miss_negation_and_numbers_against_gold(self):
        ref = self.srt("gold", [(0, 4000, "монтаж не начинать завтра"),
                                (4000, 8000, "250 метров до 15 января")])
        wrong = [(0, 4000, "монтаж начинать завтра"), (4000, 8000, "205 метров до 16 января")]
        a = self.srt("a", wrong)
        b = self.srt("b", wrong)
        facts = self.jsonfile("facts", [
            self.fact("negation", 0, 4000, ["не начинать"], ["монтаж начинать"]),
            self.fact("quantity", 4000, 8000, ["250 метров"]),
            self.fact("deadline", 4000, 8000, ["15 января"])])
        scores = self.report(ref, {"a": a, "b": b}, facts=facts)
        for score in scores.values():
            self.assertEqual(3, score["wer"]["errors"])
            self.assertEqual(9, score["wer"]["reference_units"])
            self.assertAlmostEqual(1 / 3, score["wer"]["rate"])
            self.assertEqual({"negation": "conflict", "quantity": "missing", "deadline": "missing"},
                             self.statuses(score))
            self.assertEqual(0, score["critical_fields"]["passed"])
            self.assertEqual(3, score["critical_fields"]["total"])

    def test_forbidden_overrides_expected_and_number_is_not_substring(self):
        ref = self.srt("gold", [(0, 1000, "250 метров"), (1000, 2000, "не разрешено")])
        run = self.srt("candidate", [(0, 1000, "1250 метров"),
                                     (1000, 2000, "не разрешено затем разрешено начинать")])
        facts = self.jsonfile("facts", [
            self.fact("quantity", 0, 1000, ["250"]),
            self.fact("contradiction", 1000, 2000, ["не разрешено"], ["разрешено начинать"])])
        score = self.report(ref, {"a": run}, facts=facts)["a"]
        self.assertEqual({"quantity": "missing", "contradiction": "conflict"}, self.statuses(score))

    def test_different_segmentation_same_words_and_coverage(self):
        ref = self.srt("gold", [(0, 8000, "Иванов: проверить комплектность завтра")])
        run = self.srt("candidate", [(0, 4000, "A: проверить"),
                                     (4000, 8000, "A: комплектность завтра")])
        facts = self.jsonfile("facts", [self.fact("phrase", 0, 8000, ["проверить комплектность"])])
        maps = self.jsonfile("maps", {"a": {"A": "Иванов"}})
        score = self.report(ref, {"a": run}, facts=facts, maps=maps)["a"]
        self.assertEqual(0, score["wer"]["errors"])
        self.assertEqual(0, score["cer"]["errors"])
        self.assertEqual(1.0, score["coverage"]["rate"])
        self.assertEqual({"phrase": "pass"}, self.statuses(score))
        self.assertEqual(8000, score["speakers"]["reference_ms"])
        self.assertEqual(8000, score["speakers"]["correct_ms"])
        self.assertEqual(1.0, score["speakers"]["rate"])

    def test_coverage_union_and_extra_intervals(self):
        ref = self.srt("gold", [(0, 10000, "один два три")])
        run = self.srt("candidate", [(0, 6000, "один"),
                                     (4000, 8000, "два"), (12000, 15000, "три")])
        coverage = self.report(ref, {"a": run})["a"]["coverage"]
        self.assertEqual(10000, coverage["reference_ms"])
        self.assertEqual(8000, coverage["covered_ms"])
        self.assertEqual(2000, coverage["missed_ms"])
        self.assertEqual(3000, coverage["extra_ms"])
        self.assertEqual(0.8, coverage["rate"])

    def test_critical_phrase_at_exact_adjacent_boundary_not_matched(self):
        ref = self.srt("gold", [(1000, 2000, "согласовать проект")])
        run = self.srt("candidate", [(0, 1000, "согласовать проект"),
                                     (1000, 2000, "другой текст")])
        facts = self.jsonfile("facts", [self.fact("project", 1000, 2000, ["согласовать проект"])])
        score = self.report(ref, {"a": run}, facts=facts)["a"]
        self.assertEqual({"project": "missing"}, self.statuses(score))

    def test_do_not_stitch_different_speakers_or_distant_replies(self):
        ref = self.srt("gold", [(0, 1000, "Иванов: не начинать"),
                                (10000, 11000, "Иванов: проверить чертеж")])
        run = self.srt("candidate", [(0, 500, "A: не"), (500, 1000, "B: начинать"),
                                     (10000, 10200, "A: проверить"),
                                     (20000, 20200, "A: чертеж")])
        facts = self.jsonfile("facts", [
            self.fact("neg", 0, 1000, ["не начинать"]),
            self.fact("gap", 10000, 21000, ["проверить чертеж"])])
        score = self.report(ref, {"a": run}, facts=facts)["a"]
        self.assertEqual({"neg": "missing", "gap": "missing"}, self.statuses(score))

    def test_empty_reference_rejected_and_empty_candidate_measured(self):
        empty = self.srt("empty", [])
        gold = self.srt("gold", [(0, 1000, "проверить")])
        self.assertEqual(2, self.invoke(empty, {"a": gold}).returncode)
        speaker_only = self.srt("speaker_only", [(0, 1000, "Иванов: ")])
        self.assertEqual(2, self.invoke(speaker_only, {"a": gold}).returncode)
        facts = self.jsonfile("facts", [self.fact("action", 0, 1000, ["проверить"])])
        score = self.report(gold, {"a": empty}, facts=facts)["a"]
        self.assertEqual(1.0, score["wer"]["rate"])
        self.assertEqual(1.0, score["cer"]["rate"])
        self.assertEqual(0, score["coverage"]["covered_ms"])
        self.assertEqual(0.0, score["coverage"]["rate"])
        self.assertEqual({"action": "uncovered"}, self.statuses(score))

    def test_speaker_time_buckets_preserve_missing_wrong_and_unmapped(self):
        ref = self.srt("gold", [(0, 1000, "Иванов: один"),
                                (1000, 2000, "Петров: два"),
                                (2000, 3000, "Иванов: три"),
                                (3000, 4000, "Петров: четыре"),
                                (4000, 5000, "Иванов: пять")])
        run = self.srt("candidate", [(0, 1000, "A: один"), (1000, 2000, "A: два"),
                                     (2000, 3000, "C: три"),
                                     (4000, 5000, "A: пять"), (4000, 5000, "B: пять")])
        maps = self.jsonfile("maps", {"a": {"A": "Иванов", "B": "Петров"}})
        score = self.report(ref, {"a": run}, maps=maps)["a"]["speakers"]
        for key in ("correct_ms", "wrong_ms", "unmapped_ms", "missing_ms", "ambiguous_ms"):
            self.assertEqual(1000, score[key], key)
        self.assertEqual(5000, score["reference_ms"])
        self.assertEqual(0.2, score["rate"])

    def test_invalid_gold_annotations_rejected(self):
        ref = self.srt("gold", [(0, 1000, "25 метров")])
        facts = self.jsonfile("facts", [self.fact("bad", 0, 1000, ["50 метров"])])
        self.assertEqual(2, self.invoke(ref, {"a": ref}, facts=facts).returncode)
        facts = self.jsonfile("facts", [self.fact("bad", 0, 1000, ["25"], ["25 метров"])])
        self.assertEqual(2, self.invoke(ref, {"a": ref}, facts=facts).returncode)

    def test_report_determinism_and_no_input_modification(self):
        ref = self.srt("gold", [(0, 1000, "да")])
        run = self.srt("candidate", [(0, 1000, "да")])
        facts = self.jsonfile("facts", [self.fact("yes", 0, 1000, ["да"])])
        original = {p: hashlib.sha256(p.read_bytes()).digest() for p in (ref, run, facts)}
        a = self.root / "a.json"
        b = self.root / "b.json"
        self.report(ref, {"x": run}, facts=facts, output=a)
        self.report(ref, {"x": run}, facts=facts, output=b)
        self.assertEqual(a.read_bytes(), b.read_bytes())
        self.assertEqual(original, {p: hashlib.sha256(p.read_bytes()).digest() for p in original})


if __name__ == "__main__":
    unittest.main()
