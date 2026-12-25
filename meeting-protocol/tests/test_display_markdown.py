"""Visible untrusted strings must be literal, without changing source evidence."""
import html
import importlib
import inspect
import json
import tempfile
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))


class DisplayMarkdownTests(unittest.TestCase):
    def helper(self):
        self.assertIsNotNone(importlib.util.find_spec("display_markdown"),
                             "Missing literal presentation helper")
        return importlib.import_module("display_markdown").literal_markdown

    def test_remote_resources_and_html_remain_literal(self):
        literal = self.helper()
        original = ('Итог: ![x](https://example.invalid/x.png)\n'
                    '[r]: //example.invalid/a\n<img src="https://example.invalid/b">\n'
                    '<https://example.invalid>\nwww.example.invalid mail@example.invalid\n'
                    '&lt;img src=x&gt;')
        visible = literal(original)
        self.assertEqual(html.unescape(visible), original)
        for active in ("![", "[r]:", "<img", "https://", "//example", "www.", "mail@", "&lt;"):
            self.assertNotIn(active, visible)

    def test_block_and_table_syntax_cannot_be_introduced_by_literals(self):
        literal = self.helper()
        original = '    indented\n\tindented\n```\n# heading\n> quote\n1. ordered\n| column |\n---\n**bold**'
        visible = literal(original)
        self.assertEqual(html.unescape(visible), original)
        for active in ('    ', '\t', '```', '# heading', '> quote', '1. ordered', '| column |', '---', '**bold**'):
            self.assertNotIn(active, visible)

    def test_literal_transcript_preserves_legacy_and_audio_structure(self):
        import source_text
        self.assertIn("literal", inspect.signature(source_text.render).parameters)
        remote = "![x](https://example.invalid/x.png)"
        entries = [{"paragraph": 1, "text": remote, "speaker": remote,
                    "speaker_status": "reported", "start_ms": 0, "end_ms": 1000}]
        legacy = source_text.render(entries, None)
        visible = source_text.render(entries, None, literal=True)
        audio_legacy = source_text.render(entries, None, {"1": remote}, audio=True)
        audio_visible = source_text.render(entries, None, {"1": remote}, audio=True, literal=True)
        self.assertIn(remote, legacy)
        for display, raw in ((visible, legacy), (audio_visible, audio_legacy)):
            self.assertNotIn("https://", display)
            self.assertEqual(html.unescape(display), raw)
        self.assertIn("## ", audio_visible)
        self.assertIn("**00:00:00–00:00:01 · ", audio_visible)
        self.assertEqual(entries[0]["text"], remote)

    def test_visible_audio_transcript_reconstructs_from_exact_saved_map_and_topics(self):
        import listening
        self.assertIn("literal", inspect.signature(listening.markdown).parameters)
        remote = "![x](https://example.invalid/x.png)"
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            folder = case / "03-transcription"
            folder.mkdir()
            files = {case / "manifest.json": {"kind": "audio"},
                     folder / "topics.json": {"1": remote},
                     folder / "merged-transcript.json": [{"paragraph": 1, "text": remote,
                        "speaker": remote, "speaker_status": "reported", "start_ms": 0, "end_ms": 1000}]}
            original = {}
            for path, data in files.items():
                path.write_text(json.dumps(data), encoding="utf-8")
                original[path] = path.read_bytes()
            legacy = listening.markdown(case, None)
            visible = listening.markdown(case, None, literal=True)
            self.assertEqual(html.unescape(visible), legacy)
            self.assertNotIn("https://", visible)
            self.assertEqual(original, {path: path.read_bytes() for path in files})


if __name__ == '__main__':
    unittest.main()
