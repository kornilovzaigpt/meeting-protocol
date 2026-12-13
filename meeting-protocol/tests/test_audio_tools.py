"""Use generated tones only. Nothing here measures speech recognition."""

import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "audio_tools.py"
sys.path.insert(0, str(SCRIPT.parent))
import audio_tools as audio


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.meeting = self.root / ".meeting-protocol" / "meetings" / "M-000001"
        self.meeting.mkdir(parents=True)
        self.work = self.meeting / "02-audio"

    def tone(self, name, ms, *, stereo=False, amplitude=1200):
        path = self.meeting / "01-input" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        # A non-silent end distinguishes empty chunks from real tail coverage.
        with wave.open(str(path), "wb") as stream:
            stream.setframerate(16000)
            stream.setnchannels(2 if stereo else 1)
            stream.setsampwidth(2)
            block = b"".join(struct.pack("<h", (1 if n < 8 else -1) * amplitude)
                             + (b"\x00\x00" if stereo else b"") for n in range(16))
            stream.writeframes(block * ms)
        return {"path": path.relative_to(self.root).as_posix(), "sha256": digest(path)}


class AudioBasics(Fixture):
    def test_exact_windows_no_orphan_clip_and_last_frame(self):
        self.assertEqual(list(audio.windows(600000, 300000, 30000)),
                         [(0, 300000), (270000, 570000), (540000, 600000)])
        self.assertEqual(list(audio.windows(570000, 300000, 30000)),
                         [(0, 300000), (270000, 570000)])
        self.assertEqual(list(audio.windows(570001, 300000, 30000))[-1], (540000, 570001))
        self.assertEqual(list(audio.windows(128, 300000, 30000)), [(0, 128)])
        for args in [(200, 200, 200), (0, 200, 20), (10, 0, 0), (10, 60, -1),
                     (10, 5, True), (10, 10.5, 1)]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                list(audio.windows(*args))

    def test_no_silent_fallback_if_configured_executable_is_wrong(self):
        with patch.dict(os.environ, {"MEETING_FFMPEG": str(self.meeting / "missing.exe")}):
            with self.assertRaisesRegex(ValueError, "FFmpeg"):
                audio.ffmpeg_version()

    def test_packet_cli_reassembles_original_and_checks_hash(self):
        path = self.root / self.tone("сложное имя '2'.wav", 1724)["path"]
        packets = []
        for offset in range(0, path.stat().st_size, 48000):
            response = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), "packet", str(path),
                 "--offset", str(offset), "--size", "48000", "--sha256", digest(path)],
                capture_output=True, check=True)
            self.assertFalse(response.stderr)
            self.assertLessEqual(len(response.stdout), 64000)
            packets.append(response.stdout)
        self.assertEqual(base64.b64decode(b"".join(packets), validate=True), path.read_bytes())
        with self.assertRaises(ValueError):
            audio.packet(path, 0, 48000, "0" * 64)
        for offset, size in [(-1, 120), (0, -3), (0, 1000), (0, 0), (1, 120)]:
            with self.subTest(offset=offset, size=size), self.assertRaises(ValueError):
                audio.packet(path, offset, size)

    def test_reject_paths_and_repeated_parts_before_conversion(self):
        source = self.tone("A.wav", 4000)
        for sources in [[], [source, source], [{**source, "path": "../bad.wav"}],
                        [{**source, "path": str(self.root / source["path"])}],
                        [{**source, "sha256": "0" * 64}]]:
            with self.subTest(sources=sources), self.assertRaises(ValueError):
                audio.prepare(self.root, self.meeting, sources)
        self.assertFalse((self.work / "chunks-manifest.json").exists())

    def test_similarity_requires_measured_duration_or_valid_pcm(self):
        self.assertIsNone(audio.similarity({}, {}))
        self.assertIsNone(audio.similarity({"duration_ms": True}, {"duration_ms": True}))
        self.assertIsNone(audio.similarity({"duration_ms": 1000}, {"duration_ms": 1251}))
        self.assertEqual(audio.similarity({"duration_ms": 1000}, {"duration_ms": 1250})["delta_ms"], 250)


class AudioIntegration(Fixture):
    @classmethod
    def setUpClass(cls):
        try:
            audio.ffmpeg_version()
        except ValueError as exc:
            if os.environ.get("MEETING_FFMPEG") or shutil.which("ffmpeg"):
                raise
            raise unittest.SkipTest("FFmpeg unavailable") from exc

    def test_native_duration_channels_tags_and_bad_input(self):
        source = self.tone("часть 1.wav", 6317, stereo=True)
        origin = self.root / source["path"]
        info = audio.probe(origin)
        self.assertEqual((info["duration_ms"], info["channels"]), (6317, 2))
        m4a = self.root / "тест.m4a"
        subprocess.run([audio.ffmpeg_path(), "-loglevel", "error", "-i", str(origin),
                        "-c:a", "aac", "-metadata", "creation_time=2025-02-03T04:05:06Z",
                        str(m4a)], check=True)
        info = audio.probe(m4a)
        self.assertEqual(info["channels"], 2)
        self.assertLess(abs(info["duration_ms"] - 6317), 70)
        self.assertIn("2025-02-03", info["metadata"]["creation_time"])
        broken = self.root / "повреждено.mp3"
        broken.write_bytes(b"ID3")
        with self.assertRaises(ValueError):
            audio.probe(broken)

    def test_split_overlaps_separate_parts_portable_and_remove_gap(self):
        sources = [self.tone("1/голос.wav", 8001), self.tone("2/голос.wav", 2000, stereo=True)]
        result = audio.prepare(self.root, self.meeting, sources, 4000, 1000)
        self.assertEqual(result["duration_ms"], 10001)
        self.assertEqual([(c["start_ms"], c["end_ms"]) for c in result["chunks"]],
                         [(0, 4000), (3000, 7000), (6000, 8001), (8001, 10001)])
        self.assertEqual(result["chunks"][-1]["local_start_ms"], 0)
        self.assertEqual(result["chunks"][-1]["source_sha256"], sources[1]["sha256"])
        self.assertEqual(result, read(self.work / "chunks-manifest.json"))
        for clip in result["chunks"]:
            self.assertFalse(Path(clip["path"]).is_absolute())
            self.assertEqual(digest(self.root / clip["path"]), clip["sha256"])
            self.assertEqual(audio.probe(self.root / clip["path"])["duration_ms"],
                             clip["end_ms"] - clip["start_ms"])
        for src in sources:
            self.assertEqual(digest(self.root / src["path"]), src["sha256"])
        coverage = audio.validate(self.root, self.meeting)
        self.assertEqual(coverage["covered_ms"], 10001)
        self.assertEqual(coverage["gaps"], [])
        self.assertEqual(coverage, read(self.work / "coverage.json"))
        self.assertEqual(len(coverage["parts"]), 2)
        with tempfile.TemporaryDirectory() as relocated:
            target = Path(relocated) / "перенос"
            shutil.copytree(self.root, target)
            self.assertEqual(coverage, audio.validate(target, target / self.meeting.relative_to(self.root)))
        # Missing audio may be rebuilt from the same source, never silently accepted.
        clip = self.root / result["chunks"][1]["path"]
        clip.unlink()
        with self.assertRaises(ValueError):
            audio.validate(self.root, self.meeting)
        self.assertEqual(audio.prepare(self.root, self.meeting, sources, 4000, 1000), result)
        clip.write_bytes(b"corrupt")
        with self.assertRaises(ValueError):
            audio.validate(self.root, self.meeting)
        with self.assertRaises(ValueError):
            audio.prepare(self.root, self.meeting, sources, 4000, 1000)
        self.assertEqual(clip.read_bytes(), b"corrupt")

    def test_interruption_restores_only_verified_chunks(self):
        src = self.tone("A.wav", 8176)
        encode = audio._encode_chunk
        calls = 0

        def stop_after_one(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise KeyboardInterrupt
            return encode(*args, **kwargs)

        with patch.object(audio, "_encode_chunk", side_effect=stop_after_one):
            with self.assertRaises(KeyboardInterrupt):
                audio.prepare(self.root, self.meeting, [src], 4000, 1000)
        progress = read(self.work / "chunks-manifest.json")
        self.assertEqual(len(progress["chunks"]), 1)
        self.assertFalse((self.work / "coverage.json").exists())
        with self.assertRaises(ValueError):
            audio.validate(self.root, self.meeting)
        with patch.object(audio, "_encode_chunk", wraps=encode) as patched:
            completed = audio.prepare(self.root, self.meeting, [src], 4000, 1000)
            self.assertEqual(patched.call_count, len(completed["chunks"]) - 1)
        self.assertEqual(completed["chunks"][0], progress["chunks"][0])
        with self.assertRaises(ValueError):
            audio.prepare(self.root, self.meeting, [src], 5000, 1000)
        with self.assertRaises(ValueError):
            audio.prepare(self.root, self.meeting, [self.tone("A.wav", 8176, amplitude=999)], 4000, 1000)
        with self.assertRaises(ValueError):
            audio.validate(self.root, self.meeting)

    def test_timing_tampering_and_missing_final_chunk_block_validation(self):
        source = self.tone("clip.wav", 5022)
        manifest = audio.prepare(self.root, self.meeting, [source], 3000, 1000)
        path = self.work / "chunks-manifest.json"
        for key in ["local_end_ms", "start_ms", "decoded_ms"]:
            broken = json.loads(json.dumps(manifest))
            broken["chunks"][-1][key] += 1
            path.write_text(json.dumps(broken), encoding="utf-8")
            with self.subTest(key=key), self.assertRaises(ValueError):
                audio.validate(self.root, self.meeting)
        manifest["chunks"].pop()
        path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(ValueError):
            audio.validate(self.root, self.meeting)

    def test_relisten_variants_boundaries_precise_and_no_source_overwrite(self):
        sources = [self.tone("a.wav", 10000, stereo=True), self.tone("b.wav", 25000)]
        audio.prepare(self.root, self.meeting, sources)
        clips = audio.extract(self.root, self.meeting, 5000, 22000)
        self.assertEqual([(c["local_start_ms"], c["local_end_ms"]) for c in clips],
                         [(5000, 10000), (0, 12000)])
        for variant in ["normalized", "gain", "denoised", "slow"]:
            clip = audio.extract(self.root, self.meeting, 34000, 35000, variant)[0]
            self.assertEqual((clip["start_ms"], clip["end_ms"]), (20000, 35000))
            self.assertEqual(clip["sha256"], digest(self.root / clip["path"]))
            played = audio.probe(self.root / clip["path"])["duration_ms"]
            self.assertLess(abs(played - (18750 if variant == "slow" else 15000)), 120)
        for start, end, variant in [(35100, 36000, "original"), (10, 10, "original"),
                                    (0, 17500, "right"), (0, 17000, "volume=15")]:
            with self.subTest(variant=variant, start=start), self.assertRaises(ValueError):
                audio.extract(self.root, self.meeting, start, end, variant)
        for source in sources:
            self.assertEqual(digest(self.root / source["path"]), source["sha256"])

    def test_separate_channels(self):
        audio.prepare(self.root, self.meeting, [self.tone("stereo.wav", 17000, stereo=True)])
        for selector in ("left", "right", "channel-1", "channel-2"):
            clip = audio.extract(self.root, self.meeting, 0, 15000, selector)[0]
            with wave.open(str(self.root / clip["path"]), "rb") as stream:
                self.assertEqual(stream.getnchannels(), 1)
                self.assertEqual(any(stream.readframes(3000)), selector in {"left", "channel-1"})

    def test_silence_phase_cancellation_and_duration_discrepancy(self):
        source = self.tone("silence.wav", 400, amplitude=0)
        self.assertIn("тишина", " ".join(audio.probe(self.root / source["path"])["warnings"]))
        opposite = self.root / "противофаза.wav"
        with wave.open(str(opposite), "wb") as stream:
            stream.setframerate(16000)
            stream.setnchannels(2)
            stream.setsampwidth(2)
            stream.writeframes(struct.pack("<hh", 1350, -1350) * 16000)
        audio.prepare(self.root, self.meeting, [{"path": opposite.name, "sha256": digest(opposite)}])
        coverage = audio.validate(self.root, self.meeting.relative_to(self.root))
        self.assertIn("каналы", " ".join(coverage["warnings"]))
        # A video may continue after the audio track ends. Never pad it silently.
        video = self.root / "short.mp4"
        subprocess.run([audio.ffmpeg_path(), "-loglevel", "error", "-f", "lavfi", "-i",
                        "color=black:s=64x64:d=2", "-i", str(opposite),
                        "-c:v", "mpeg4", "-c:a", "aac", str(video)], check=True)
        info = audio.probe(video)
        self.assertIn("Контейнер", " ".join(info["warnings"]))
        self.assertLess(info["duration_ms"], 1200)

    def test_multiple_audio_tracks_are_not_silently_discarded(self):
        source = self.tone("mono.wav", 2031)
        tracks = self.root / "two.m4a"
        subprocess.run([audio.ffmpeg_path(), "-loglevel", "error", "-i", str(self.root / source["path"]),
                        "-map", "0:a", "-map", "0:a", "-c:a", "aac", str(tracks)], check=True)
        with self.assertRaisesRegex(ValueError, "дорожка"):
            audio.probe(tracks)

    def test_candidate_remux_lossy_recode_and_other_speech_same_length(self):
        source = self.root / self.tone("export.wav", 4074)["path"]
        original = audio.probe(source)
        for ext, codec, expected in [("flac", "flac", "same_pcm"), ("mp3", "libmp3lame", "similar_duration")]:
            export = source.with_suffix("." + ext)
            subprocess.run([audio.ffmpeg_path(), "-loglevel", "error", "-i", str(source),
                            "-c:a", codec, str(export)], check=True)
            self.assertNotEqual(digest(source), digest(export))
            self.assertEqual(audio.similarity(original, audio.probe(export))["kind"], expected)
        other = self.root / self.tone("different.wav", 4074, amplitude=3500)["path"]
        self.assertEqual(audio.similarity(original, audio.probe(other))["kind"], "similar_duration")

    def test_relisten_proof_bound_to_timing_waveform_and_original(self):
        source = self.tone("proof.wav", 20100)
        audio.prepare(self.root, self.meeting, [source])
        first, = audio.extract(self.root, self.meeting, 500, 17700, "slow")
        self.assertEqual(first, audio.validate_fragment(self.root, self.meeting, first["path"]))
        wavefile = self.root / first["path"]
        sidecar = wavefile.with_suffix(".json")
        for key, value in [("local_end_ms", 5600), ("end_ms", 12000), ("variant", "original"),
                           ("speed", 0.9), ("playback_ms", 21000), ("channels", 2),
                           ("source_sha256", "0" * 64), ("sha256", "1" * 64)]:
            sidecar.write_text(json.dumps({**first, key: value}), encoding="utf-8")
            with self.subTest(key=key), self.assertRaises(ValueError):
                audio.validate_fragment(self.root, self.meeting, first["path"])
        sidecar.write_text(json.dumps(first), encoding="utf-8")
        with self.assertRaises(ValueError):
            audio.validate_fragment(self.root, self.meeting, source["path"])
        audio.validate_fragment(self.root, self.meeting, first["path"])
        (self.root / source["path"]).write_bytes(b"changed")
        with self.assertRaises(ValueError):
            audio.validate_fragment(self.root, self.meeting, first["path"])


if __name__ == "__main__":
    unittest.main()
