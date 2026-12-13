import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/project/discover_inputs.py"
spec = importlib.util.spec_from_file_location("discover_inputs", SCRIPT)
inputs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inputs)


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def put(self, name, data=b"data"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def test_project_boundary(self):
        for name in [
            "План.XLSX", "Входящие/11/часть.M4A", "Входящие/11/текст.txt",
            "~$План.xlsx", "PLAN.md", "Последняя сводка.md", "Архив совещаний/a.mp3",
            "meeting-protocol/assets/demo/input.xlsx", "output/old.xlsx",
            "Входящие/.meeting-protocol/c.wav", "Входящие/history/b.xlsx",
            "Входящие/Архив совещаний/old.m4a", "pilot/clip.wav",
        ]:
            self.put(name)
        self.assertEqual(
            {c["kind"]: c["paths"] for c in inputs.discover(self.root)["candidates"]},
            {"workbook": ["План.XLSX"], "audio": ["Входящие/11/часть.M4A"],
             "transcript": ["Входящие/11/текст.txt"]},
        )

    def test_deduplicate_bytes_without_losing_paths(self):
        self.put("Запись.m4a", b"first")
        self.put("Входящие/копия.m4a", b"first")
        self.put("Входящие/Запись.m4a", b"second")
        groups = inputs.discover(self.root)["candidates"]
        self.assertEqual(len(groups), 2)
        self.assertCountEqual([set(g["paths"]) for g in groups], [
            {"Запись.m4a", "Входящие/копия.m4a"}, {"Входящие/Запись.m4a"},
        ])

    def test_local_exclusion_follows_bytes_not_filename(self):
        digest = hashlib.sha256(b"clip").hexdigest()
        self.put(inputs.DERIVED, json.dumps([digest]).encode())
        self.put("15.wav", b"new recording")
        self.put("Входящие/Копия.wav", b"clip")
        report = inputs.discover(self.root)
        self.assertEqual(report["excluded_derived_audio"], ["Входящие/Копия.wav"])
        self.assertEqual([g["paths"] for g in report["candidates"]], [["15.wav"]])

    def test_corrupt_registry_cannot_silently_admit_fragments(self):
        self.put(inputs.DERIVED, b'["bad"]')
        with self.assertRaises(ValueError):
            inputs.discover(self.root)

    def test_empty_project_stays_empty(self):
        self.assertEqual(inputs.discover(self.root)["candidates"], [])
        self.assertEqual(list(self.root.iterdir()), [])
