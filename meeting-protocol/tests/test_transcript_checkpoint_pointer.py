"""Diagnostic pointer after interrupted input sealing, without rewriting evidence."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_review import new_case, decide_basic
from mp_io import META, TEXT, load, put, sha256
import meeting
import project_flow as flow
import protocol_history as ph
import publication


class TranscriptCheckpointPointer(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        first = new_case(self.root)
        decide_basic(self.root, first)
        publication.publish(self.root, first)
        self.pointer = self.root / META / "state.json"
        self.original = self.pointer.read_bytes()
        self.book = self.root / ph.CURRENT_NAME
        self.book_hash = sha256(self.book)
        put(self.root / "next.srt", "1\n00:00:01,000 --> 00:00:02,000\nДругое поручение.\n")

    def create_interrupted(self):
        original = ph.atomic_write

        def fault(path, data, **kwargs):
            original(path, data, **kwargs)
            if path.name == "processing-state.json" and path.parent.name == "M-000002" and load(path)["stage"] == "transcript_ready":
                raise OSError("Имитирован сбой после создания итогового текста")

        with patch.object(ph, "atomic_write", side_effect=fault):
            with self.assertRaises(OSError):
                flow.start(self.root, sources=["next.srt"])
        return flow.meeting_path(self.root, "M-000002")

    def test_interrupted_transcript_ready_repairs_lagging_global_pointer(self):
        case = self.create_interrupted()
        state = load(case / "processing-state.json")
        source = sha256(case / TEXT / "transcript.txt")
        self.assertEqual("transcript_ready", state["stage"])
        self.assertEqual(self.original, self.pointer.read_bytes())
        result = meeting.resume(self.root, case)
        self.assertEqual(state, load(self.pointer))
        self.assertEqual(result, meeting.resume(self.root, case))
        self.assertEqual(source, sha256(case / TEXT / "transcript.txt"))
        self.assertEqual(self.book_hash, sha256(self.book))

    def test_resuming_older_transcript_does_not_replace_newer_pointer(self):
        case = self.create_interrupted()
        put(self.root / "another.wav", b"separate audio input")
        flow.start(self.root, sources=["another.wav"], mode="transcribe")
        newer = self.pointer.read_bytes()
        self.assertNotEqual(self.original, newer)
        meeting.resume(self.root, case)
        self.assertEqual(newer, self.pointer.read_bytes())
