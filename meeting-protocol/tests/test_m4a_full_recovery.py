"""Generated AAC/M4A acceptance: exact decoded coverage and safe tail recovery."""
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
import wave

from test_audio_tools import audio
import project_flow as flow
from mp_io import AUDIO, META, load, put


class M4AFullRecovery(unittest.TestCase):
    def setUp(self):
        try:
            audio.ffmpeg_version()
        except ValueError as exc:
            self.skipTest(str(exc))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.root = base / "Объект"
        self.root.mkdir()
        # The input is an actual AAC-in-M4A container, not a renamed WAV.
        # Distinct, non-silent final 317 ms guards against an empty tail fixture.
        wav = base / "generated.wav"
        with wave.open(str(wav), "wb") as stream:
            stream.setparams((1, 2, 16000, 0, "NONE", "NONE"))
            body = b"".join(struct.pack("<h", 1400 if n < 8 else -1400) for n in range(16))
            tail = b"".join(struct.pack("<h", 2800 if n < 4 else -2800) for n in range(16))
            stream.writeframes(body * 8000 + tail * 317)
        self.source = self.root / "Запись.m4a"
        subprocess.run([audio.ffmpeg_path(), "-nostdin", "-loglevel", "error", "-i", str(wav),
                        "-c:a", "aac", "-b:a", "64k", "-metadata", "creation_time=2026-03-01T04:05:06Z",
                        str(self.source)], check=True)
        self.original = self.source.read_bytes()
        flow.initialize(self.root)
        put(self.root / META / "settings.json", {"chunk_ms": 4000, "overlap_ms": 1000, "language": "ru"})

    def cli(self, *args):
        script = Path(audio.__file__).with_name("meeting.py")
        completed = subprocess.run([sys.executable, "-B", "-X", "utf8", str(script),
                                    "--project", str(self.root), *args],
                                   capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(0, completed.returncode, completed.stderr + completed.stdout)
        return json.loads(completed.stdout)

    def test_m4a_aac_managed_overlap_validate_and_byte_identical_tail_resume(self):
        probe = audio.probe(self.source)
        self.assertEqual(("aac", 1, 16000), (probe["codec"], probe["channels"], probe["sample_rate"]))
        # AAC can include end padding; actual decoded PCM, never container
        # timestamps or the original WAV duration, defines the accepted timeline.
        self.assertGreaterEqual(probe["pcm_samples"], 8317 * 16)
        self.assertLess(probe["duration_ms"], 8500)
        self.assertEqual((probe["pcm_samples"] + 15) // 16, probe["duration_ms"])
        self.assertIn("2026-03-01", probe["metadata"]["creation_time"])
        created = self.cli("start", "--mode", "transcribe", "--source", self.source.name)
        self.assertEqual("created", created["action"])
        case = flow.meeting_path(self.root, created["case_id"])
        self.cli("prepare", "--case", case.name)
        manifest_file = case / AUDIO / audio.CHUNKS
        manifest = load(manifest_file)
        self.assertEqual(probe["duration_ms"], manifest["duration_ms"])
        self.assertEqual(probe["pcm_samples"], manifest["sources"][0]["pcm_samples"])
        self.assertEqual(probe["pcm_sha256"], manifest["sources"][0]["pcm_sha256"])
        self.assertEqual([(0, 4000), (3000, 7000), (6000, probe["duration_ms"])],
                         [(clip["start_ms"], clip["end_ms"]) for clip in manifest["chunks"]])
        last = manifest["chunks"][-1]
        self.assertEqual(probe["pcm_samples"] - 6000 * 16, last["samples"])
        coverage = audio.validate(self.root, case)
        self.assertEqual(probe["duration_ms"], coverage["covered_ms"])
        self.assertEqual([], coverage["gaps"])
        before = {clip["path"]: (self.root / clip["path"]).read_bytes() for clip in manifest["chunks"]}
        manifest_bytes = manifest_file.read_bytes()
        coverage_file = case / AUDIO / audio.COVERAGE
        coverage_bytes = coverage_file.read_bytes()
        (self.root / last["path"]).unlink()
        with self.assertRaises(ValueError):
            audio.validate(self.root, case)
        self.cli("resume", "--case", case.name)
        self.assertEqual(before, {path: (self.root / path).read_bytes() for path in before})
        self.assertEqual(manifest_bytes, manifest_file.read_bytes())
        self.assertEqual(coverage_bytes, coverage_file.read_bytes())
        self.assertEqual(coverage, audio.validate(self.root, case))
        self.assertEqual(self.original, self.source.read_bytes())
        original_snapshot = self.root / flow.ensure_inputs(self.root, case)["sources"][0]["path"]
        self.assertEqual(self.original, original_snapshot.read_bytes())
        self.assertEqual(hashlib.sha256(self.original).hexdigest(), manifest["sources"][0]["sha256"])
        self.assertFalse((self.root / flow.ph.CURRENT_NAME).exists())
        self.assertEqual("listening", self.cli("verify")["cases"][case.name])
