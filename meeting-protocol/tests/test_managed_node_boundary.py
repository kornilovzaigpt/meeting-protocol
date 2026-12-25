"""Hardlinks and non-regular managed nodes must not be opened for writes."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import mp_io
import protocol_history as ph
from project.discover_inputs import discover


class ManagedNodeBoundary(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "object"
        self.root.mkdir()
        self.outside = self.base / "outside.txt"
        self.outside.write_bytes(b"external")
        self.meta = self.root / mp_io.META

    def link(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(self.outside, path)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"Hardlinks unavailable: {exc}")
        return path

    def test_managed_hardlink_prevents_append_and_preserves_outside(self):
        target = self.link(self.meta / "logs/processing.jsonl")
        before = self.outside.read_bytes()
        with self.assertRaises(ValueError):
            mp_io.event(self.root, "test")
        self.assertEqual(before, self.outside.read_bytes())
        self.assertTrue(target.samefile(self.outside))

    def test_tree_and_local_reject_hardlinked_nodes_but_not_directories(self):
        (self.meta / "a/b").mkdir(parents=True)
        mp_io.safe_tree(self.meta)
        target = self.link(self.meta / "a/b/record.json")
        with self.assertRaises(ValueError):
            mp_io.safe_tree(self.meta)
        with self.assertRaises(ValueError):
            mp_io.local(self.root, target.relative_to(self.root))

    def test_direct_output_lock_rejects_hardlink_before_open(self):
        output = self.meta / "history"
        name = ".protocol-" + ph.sha256(os.path.normcase(str(output.resolve())).encode())[:16] + ".lock"
        self.outside.write_bytes(b"")
        target = self.link(output.parent / name)
        with self.assertRaises(ValueError):
            with ph.output_lock(output):
                self.fail("Entered a lock on an outside inode")
        self.assertEqual(b"", self.outside.read_bytes())
        self.assertTrue(target.samefile(self.outside))

    def test_direct_put_copy_and_atomic_replace_refuse_hardlink(self):
        target = self.link(self.meta / "record.txt")
        same = self.outside.read_bytes()
        for write in (lambda: mp_io.put(target, same),
                      lambda: mp_io.copy_checked(self.outside, target, hashlib.sha256(same).hexdigest()),
                      lambda: ph.atomic_write(target, b"updated")):
            with self.subTest(write=write), self.assertRaises(ValueError):
                write()
            self.assertTrue(target.samefile(self.outside))
            self.assertEqual(same, self.outside.read_bytes())

    def test_windows_reserved_device_names_rejected_portably(self):
        for name in ("CON", "con.txt", "aux.xlsx", "NUL.json", "PRN",
                     "COM1.srt", "LPT9.txt", "folder/CON.txt", "folder/LPT1",
                     ".. /outside.txt", ".../outside.txt", "foo./bar.txt", "folder /bar.txt"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    mp_io.local(self.root, name)
                with self.assertRaises(ValueError):
                    ph._project_path(self.root, self.root / name)

    def test_installer_manifest_rejects_reserved_device_entry(self):
        import importlib.util
        installer_path = SCRIPTS.parents[1] / "install.py"
        if not installer_path.is_file():
            self.skipTest("Installer resides in checkout/unpacked release, not installed skill")
        spec = importlib.util.spec_from_file_location("installer_guard", installer_path)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        (self.root / "SHA256SUMS").write_text("0" * 64 + "  meeting-protocol/CON.txt\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Недопустимый путь"):
            installer.manifest(self.root)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO is POSIX-specific")
    def test_fifo_rejected_before_blocking_reads_or_append(self):
        log = self.meta / "logs/processing.jsonl"
        log.parent.mkdir(parents=True)
        os.mkfifo(log)
        with self.assertRaises(ValueError):
            mp_io.safe_tree(self.meta)
        with self.assertRaises(ValueError):
            mp_io.local(self.root, log.relative_to(self.root))
        code = ("import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
                "import mp_io; mp_io.event(Path(sys.argv[2]), 'probe')")
        result = subprocess.run([sys.executable, "-B", "-c", code, str(SCRIPTS), str(self.root)],
                                capture_output=True, timeout=3)
        self.assertNotEqual(0, result.returncode)
        self.assertIn(b"ValueError", result.stderr)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO is POSIX-specific")
    def test_derived_registry_fifo_does_not_block_discovery(self):
        fifo = self.meta / "registry/derived-audio.json"
        fifo.parent.mkdir(parents=True)
        os.mkfifo(fifo)
        code = ("import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
                "from project.discover_inputs import discover; discover(Path(sys.argv[2]))")
        result = subprocess.run([sys.executable, "-B", "-c", code, str(SCRIPTS), str(self.root)],
                                capture_output=True, timeout=3)
        self.assertNotEqual(0, result.returncode)
        self.assertIn(b"ValueError", result.stderr)


    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO is POSIX-specific")
    def test_direct_transcript_reader_fifo_does_not_block(self):
        fifo = self.root / "source.txt"
        os.mkfifo(fifo)
        code = ("import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
                "import source_text; source_text.canonical_export(Path(sys.argv[2]))")
        result = subprocess.run([sys.executable, "-B", "-c", code, str(SCRIPTS), str(fifo)],
                                capture_output=True, timeout=3)
        self.assertNotEqual(0, result.returncode)
        self.assertIn(b"ValueError", result.stderr)


if __name__ == "__main__":
    unittest.main()
