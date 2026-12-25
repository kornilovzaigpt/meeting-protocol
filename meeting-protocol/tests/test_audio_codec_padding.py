"""Known MPEG-2 Layer III gapless tail padding is not a lost source sample."""
import struct
import unittest
import wave
import test_audio_tools as fixtures

audio = fixtures.audio


class CodecPadding(fixtures.Fixture):
    setUpClass = classmethod(fixtures.AudioIntegration.setUpClass.__func__)

    def source_samples(self, count):
        path = self.meeting / "01-input/source.wav"
        path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(path), "wb") as stream:
            stream.setframerate(16000)
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.writeframes(struct.pack("<h", 1200) * count)
        return {"path": path.relative_to(self.root).as_posix(), "sha256": fixtures.digest(path)}

    def assert_replay(self, count, expected_chunks):
        source = self.source_samples(count)
        result = audio.prepare(self.root, self.meeting, [source], 4000, 0)
        self.assertEqual(expected_chunks, [clip["samples"] for clip in result["chunks"]])
        self.assertEqual(count, sum(clip["samples"] for clip in result["chunks"]))
        for clip in result["chunks"]:
            remainder = clip["samples"] % 576
            allowed = {clip["samples"]}
            if 1 <= remainder <= 46:
                allowed.add(clip["samples"] + 47 - remainder)
            self.assertIn(clip["decoded_samples"], allowed)
        coverage = audio.validate(self.root, self.meeting)
        self.assertEqual((count + 15) // 16, coverage["covered_ms"])
        tail = self.root / result["chunks"][-1]["path"]
        encoded = tail.read_bytes()
        tail.unlink()
        self.assertEqual(result, audio.prepare(self.root, self.meeting, [source], 4000, 0))
        self.assertEqual(encoded, tail.read_bytes())
        self.assertEqual(source["sha256"], fixtures.digest(self.root / source["path"]))
        self.assertEqual(coverage, audio.validate(self.root, self.meeting))
        return result

    def test_real_577_sample_final_chunk(self):
        manifest = self.assert_replay(64000 + 577, [64000, 577])
        # Do not let a resume accept even one sample beyond the known MP3 pad.
        tail = manifest["chunks"][-1]
        tail.update(decoded_samples=624, decoded_ms=(624+15)//16)
        (self.work / audio.COVERAGE).unlink()
        audio._save(self.work / audio.CHUNKS, manifest)
        with self.assertRaisesRegex(ValueError, "характеристики"):
            audio.prepare(self.root, self.meeting,
                          [{"path": manifest["sources"][0]["path"], "sha256": manifest["sources"][0]["sha256"]}],
                          4000, 0)

    def test_real_46_sample_chunk_auto_demux_edge(self):
        self.assert_replay(46, [46])


if __name__ == "__main__":
    unittest.main()
