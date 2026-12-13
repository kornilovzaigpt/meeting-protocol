from pathlib import Path
import tempfile
import shutil
import sys
import unittest
import json
import subprocess

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))
from test_review import basic_inputs, submit
from test_listening import signal, report, line
from mp_io import put, load, META, INPUT, TEXT, AUDIO, REVIEWS, sha256
import review
import project_flow as flow
import publication
import audio_tools
import history_index


class CommandTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "Проект из чистой папки"
        self.root.mkdir()
        self.script = SKILL / "scripts/meeting.py"

    def run_cli(self, *args, data=None, fail=False):
        command = [sys.executable, "-B", "-X", "utf8", self.script, "--project", self.root, *args]
        if data is not None:
            put(self.root / ".work/agent.json", data)
            command += ["--file", ".work/agent.json"]
        result = subprocess.run(command, capture_output=True, encoding="utf-8", cwd=self.root)
        self.assertEqual(2 if fail else 0, result.returncode, result.stderr + result.stdout)
        return json.loads(result.stderr if fail else result.stdout)

    def test_commands_in_new_processes(self):
        self.assertFalse(self.run_cli("doctor")["project_initialized"])
        self.assertFalse(self.run_cli("inspect")["sources"])
        self.assertFalse(list(self.root.iterdir()))
        self.run_cli("start", "--source", "нет.txt", fail=True)
        shutil.copyfile(SKILL / "assets/demo/input.xlsx", self.root / "данные.xlsx")
        put(self.root / "экспорт.txt", "Решение принято.\n")
        case = self.run_cli("start")["case_id"]
        self.assertEqual("M-000001", case)
        self.assertEqual("transcript_ready", self.run_cli("resume", "--case", case)["state"]["stage"])
        self.assertEqual("2026-01-15", self.run_cli("date", "--date", "2026-01-15", "--basis", "Указал заказчик")["meeting_date"])
        self.assertEqual(case, self.run_cli("status", "--case", case)["meeting_id"])
        self.assertEqual([case], self.run_cli("verify")["unfinished"])
        self.run_cli("publish", fail=True)
        self.run_cli("dictionary", "terms", "--value", "Учебный объект", "--basis", "Указание")
        self.assertFalse((self.root / flow.ph.CURRENT_NAME).exists())

    def test_audio_transcribe_then_attach_then_publish_with_proof(self):
        try:
            audio_tools.ffmpeg_path()
        except ValueError as exc:
            self.skipTest(str(exc))
        signal(self.root / "test.wav")
        r = self.run_cli("start", "--mode", "transcribe")
        case = flow.meeting_path(self.root, r["case_id"])
        self.assertEqual(1, self.run_cli("prepare")["chunks"])
        chunk = load(case / AUDIO / "chunks-manifest.json")["chunks"][0]
        self.run_cli("record", "--pass", "primary", data=report("transcriber", chunk, segments=[
            line(2000, 10000, "Проверить комплектность завтра.", topic="Условия")]))
        self.assertEqual(["chunk-001"], self.run_cli("resume")["missing"]["independent"])
        self.run_cli("record", "--pass", "independent", data=report("listener", chunk, blind=True, findings=[
            {"kind": "поручение", "finding": "Проверить комплектность", "start_ms": 2000, "end_ms": 9000}]))
        self.run_cli("merge", data={"boundaries": {}, "matches": {"F-chunk-001:1": "chunk-001:1"},
                                   "issues": [], "comparisons": {"chunk-001": "Поручение совпало"}})
        transcript = self.run_cli("publish")
        self.assertFalse((self.root / flow.ph.CURRENT_NAME).exists())
        self.assertTrue((self.root / transcript["archive"] / "Расшифровка.md").exists())
        shutil.copyfile(SKILL / "assets/demo/input.xlsx", self.root / "Основа.xlsx")
        self.assertEqual("continue", self.run_cli("start", "--source", "test.wav")["action"])
        blind, draft = basic_inputs(case)
        doc = submit(self.root, case, blind, draft)
        self.run_cli("decide", data=doc, fail=True)
        proof = self.run_cli("extract", "--start-ms", "2000", "--end-ms", "10000")
        task = f"MP-{draft['source_sha256'][:12]}-001"
        doc["critical_fields"] = [{"task_id": task, "agent": "A", "fields": ["C", "D", "I", "J"],
                                    "conclusion": "Проверена связь полей с тестом", "confirmed": True,
                                    "proofs": [{"paragraph": 1, "clips": [p["path"] for p in proof]}]}]
        self.assertEqual(1, self.run_cli("decide", data=doc)["operations"])
        ready = self.run_cli("resume")
        self.assertEqual(1, self.run_cli("verify")["history"]["runs"])
        self.assertNotEqual(ready["archive"], transcript["archive"])
        result = self.run_cli("search", "--task-id", task, "--kind", "meeting")
        self.assertEqual("00:00:02", result[0]["evidence"][0]["time_start"])
        self.assertEqual(sha256(self.root / "test.wav"), result[0]["evidence"][0]["original_sha256"])
        self.assertEqual("repeat", self.run_cli("start", "--source", "test.wav")["action"])

    def test_comparison_and_relative_path_protection(self):
        try:
            audio_tools.ffmpeg_path()
        except ValueError as exc:
            self.skipTest(str(exc))
        signal(self.root / "test.wav")
        put(self.root / "Экспорт.txt", "Встреча.")
        self.run_cli("start", "--mode", "check", "--source", "test.wav", "--source", "Экспорт.txt",
                     "--basis", "Запись и её расшифровка")
        self.run_cli("prepare")
        case = flow.meeting_path(self.root, "M-000001")
        c = load(case / AUDIO / "chunks-manifest.json")["chunks"][0]
        self.run_cli("record", "--pass", "primary", "--file", "../outside.json", fail=True)
        self.run_cli("record", "--pass", "primary", data=report("a", c, segments=[
            line(0, 3000, "Встреча.", topic="Начало")]))
        self.run_cli("record", "--pass", "independent", data=report("b", c, blind=True, findings=[],
                                                              no_findings="Только приветствие"))
        doc = {"boundaries": {}, "matches": {}, "issues": [], "comparisons": {"chunk-001": "Нет решений"}}
        self.run_cli("merge", data=doc, fail=True)
        self.run_cli("merge", data=dict(doc, reference={"1": {"target": "chunk-001:1", "result": "Совпадает"}}))
        visible = self.run_cli("publish")
        self.assertTrue((self.root / visible["archive"] / "Сверка с аудио.md").is_file())
        self.assertFalse((self.root / flow.ph.CURRENT_NAME).exists())
