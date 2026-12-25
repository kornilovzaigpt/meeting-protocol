"""FFmpeg progress timestamps are not decoded sample counters."""
import hashlib
import re
import unittest
from unittest.mock import patch
import wave

from test_audio_tools import Fixture, audio


class ExactProbe(Fixture):
    def setUp(self):
        super().setUp()
        try:
            audio.ffmpeg_version()
        except ValueError as exc:
            self.skipTest(str(exc))

    def test_inaccurate_ffmpeg_progress_cannot_change_exact_pcm_length_or_hash(self):
        source = self.root / self.tone("source.wav", 6317)["path"]
        with wave.open(str(source), "rb") as wav:
            samples = wav.getnframes()
            expected_pcm = wav.readframes(samples)
        original = audio._run

        def inaccurate_progress(*args, **kwargs):
            output, log = original(*args, **kwargs)
            # Old FFmpeg releases report only the last muxed frame's time
            # even after a successful full decode. Keep its actual hash and logs.
            if "-progress" in args:
                output = re.sub(r"^out_time_us=\d+", "out_time_us=6272000", output, flags=re.M)
            return output, log

        with patch.object(audio, "_run", side_effect=inaccurate_progress):
            probe = audio.probe(source)
        self.assertEqual(samples, probe["pcm_samples"])
        self.assertEqual(6317, probe["duration_ms"])
        self.assertEqual(hashlib.sha256(expected_pcm).hexdigest(), probe["pcm_sha256"])
