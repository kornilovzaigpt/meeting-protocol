"""Recover a killed POSIX create-only publication without accepting foreign hardlinks."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from test_review import decide_basic
from mp_io import META, load, put
import project_flow as flow
import protocol_history as ph


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SCRIPT = SCRIPTS / "meeting.py"


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@unittest.skipIf(os.name == "nt", "POSIX create-only publication uses a hardlink")
class CreateOnlyLinkRecovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "object"
        self.root.mkdir()
        self.current = self.root / ph.CURRENT_NAME
        self.original = self.root / "План.xlsx"
        shutil.copyfile(SCRIPTS.parent / "assets/demo/input.xlsx", self.original)
        put(self.root / "Входящие/Текст.txt", "Проверить комплектность завтра.")
        result = self.cli("start", "--source", "Входящие/Текст.txt")
        self.assertEqual(0, result.returncode, result.stderr)
        self.case = flow.meeting_path(self.root, json.loads(result.stdout)["case_id"])
        self.assertEqual(1, load(self.case / "manifest.json")["manual_guard_version"])
        decide_basic(self.root, self.case)
        self.original_sha = sha(self.original)

    def cli(self, *args):
        return subprocess.run([sys.executable, "-B", "-X", "utf8", str(SCRIPT),
                               "--project", str(self.root), *args],
                              capture_output=True, encoding="utf-8", timeout=30)

    def killed_publish(self):
        code = """
import os, sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
root,case=sys.argv[2:]
import meeting, protocol_history as ph
real_link=os.link
def interrupted(source,target,*args,**kwargs):
    result=real_link(source,target,*args,**kwargs)
    if Path(target).name==ph.CURRENT_NAME:
        os._exit(91)
    return result
ph.os.link=interrupted
sys.argv=["meeting.py","--project",root,"publish","--case",case]
raise SystemExit(meeting.main())
"""
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", code,
                                 str(SCRIPTS), str(self.root), self.case.name],
                                capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(91, result.returncode, result.stderr)
        self.assertEqual(2, self.current.stat().st_nlink)
        alias, = [p for p in self.root.glob("." + self.current.name + ".*") if p.samefile(self.current)]
        pending = load(self.root / META / "recovery/pending-publications" / (self.case.name + ".json"))
        run = self.root / META / "history" / pending["run"]
        self.assertEqual(sha(run / "after.xlsx"), sha(self.current))
        return alias, run

    def test_resume_twice_cleans_only_proven_own_alias(self):
        alias, run = self.killed_publish()
        archived = {p.name: sha(p) for p in run.iterdir() if p.is_file()}
        before = sha(self.current)
        for _ in range(2):
            resumed = self.cli("resume", "--case", self.case.name)
            self.assertEqual(0, resumed.returncode, resumed.stderr)
        self.assertFalse(alias.exists())
        self.assertEqual(1, self.current.stat().st_nlink)
        self.assertEqual(before, sha(self.current))
        self.assertEqual(self.original_sha, sha(self.original))
        self.assertEqual(archived, {p.name: sha(p) for p in run.iterdir() if p.is_file()})
        verified = self.cli("verify")
        self.assertEqual(0, verified.returncode, verified.stderr)

    def test_outside_hardlink_is_not_removed_even_with_matching_archive(self):
        alias, run = self.killed_publish()
        alias.unlink()
        outside = self.base / "outside.xlsx"
        os.link(self.current, outside)
        # Another same-shaped local temporary file is not the same inode.
        alias.write_bytes((run / "after.xlsx").read_bytes())
        before = sha(outside)
        resumed = self.cli("resume", "--case", self.case.name)
        self.assertEqual(2, resumed.returncode, resumed.stderr)
        self.assertTrue(outside.samefile(self.current))
        self.assertTrue(alias.exists())
        self.assertEqual(before, sha(outside))
        self.assertEqual(before, sha(alias))

    def test_tampered_pending_intent_does_not_authorize_unlink(self):
        alias, run = self.killed_publish()
        pending = self.root / META / "recovery/pending-publications" / (self.case.name + ".json")
        record = load(pending)
        record["expected_current_sha256"] = "0" * 64
        put(pending, record)
        resumed = self.cli("resume", "--case", self.case.name)
        self.assertEqual(2, resumed.returncode, resumed.stderr)
        self.assertTrue(alias.samefile(self.current))
        self.assertEqual(sha(self.current), sha(run / "after.xlsx"))

    def test_unknown_third_hardlink_and_changed_bytes_fail_closed(self):
        alias, run = self.killed_publish()
        outside = self.base / "outside.xlsx"
        os.link(self.current, outside)
        resumed = self.cli("resume", "--case", self.case.name)
        self.assertEqual(2, resumed.returncode, resumed.stderr)
        self.assertTrue(alias.samefile(outside))
        outside.unlink()
        original = self.current.read_bytes()
        self.current.write_bytes(b"changed")
        resumed = self.cli("resume", "--case", self.case.name)
        self.assertEqual(2, resumed.returncode, resumed.stderr)
        self.assertTrue(alias.samefile(self.current))
        self.assertEqual(b"changed", alias.read_bytes())
        self.assertEqual(original, (run / "after.xlsx").read_bytes())


if __name__ == "__main__":
    unittest.main()
