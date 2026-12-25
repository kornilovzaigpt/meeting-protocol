"""FFmpeg stream-description punctuation/decoder names vary by release."""
import re
from unittest.mock import patch

from test_audio_tools import Fixture, audio


class CodecLogFormat(Fixture):
    def setUp(self):
        super().setUp()
        try:
            audio.ffmpeg_version()
        except ValueError as exc:
            self.skipTest(str(exc))
        source = self.root / self.tone("source.wav", 4000)["path"]
        self.mp3 = self.root / "source.mp3"
        audio._run("-v", "error", "-i", str(source), "-c:a", "libmp3lame",
                   "-b:a", "32k", "-write_xing", "1", "-f", "mp3", str(self.mp3))

    def probe_log(self, name, *, rate=16000, layout="mono"):
        original = audio._run

        def log_format(*args, **kwargs):
            output, log = original(*args, **kwargs)
            log, changed = re.subn(r"(Stream #0:[^\n]*? Audio: )[^,\n]+, \d+ Hz, [^,\n]+,",
                                  rf"\g<1>{name}, {rate} Hz, {layout},", log, count=1)
            self.assertEqual(changed, 1)
            return output, log

        with patch.object(audio, "_run", side_effect=log_format):
            return audio._inspect_chunk(self.mp3, {"id": "test", "samples": 64000})

    def test_mp3_codec_descriptor_and_known_decoder_alias(self):
        for name in ("mp3", "mp3 (mp3float)", "mp3float"):
            with self.subTest(name=name):
                self.assertEqual(64000, self.probe_log(name)["decoded_samples"])

    def test_separate_codec_id_and_wrong_channels_or_rate_rejected(self):
        for name, rate, layout in (("mp3adu", 16000, "mono"), ("mp3on4float", 16000, "mono"),
                                   ("mp3", 22050, "mono"), ("mp3", 16000, "stereo")):
            with self.subTest(name=name, rate=rate, layout=layout), self.assertRaises(ValueError):
                self.probe_log(name, rate=rate, layout=layout)
