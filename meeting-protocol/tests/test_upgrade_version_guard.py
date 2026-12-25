"""New history format is distinguishable; existing v2 archives remain readable."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_review import new_case, decide_basic
import test_history_index as old_fixture
from mp_io import put, load, META
import project_flow as flow
import protocol_history as ph
import publication
import history_index


class UpgradeVersionGuard(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_new_project_and_run_have_distinct_format(self):
        case = new_case(self.root)
        project = load(self.root / META / "project.json")
        self.assertEqual(3, project["schema"])
        self.assertEqual("2.1.0", project["version"])
        decide_basic(self.root, case)
        result = publication.publish(self.root, case)
        history = self.root / META / "history"
        archived = load(history / result["run"] / "manifest.json")
        self.assertEqual(3, archived["history_version"])
        self.assertEqual(1, len(ph.verified_history(history)))

    def test_initialize_migrates_schema_2_preserves_identity_and_original_bytes(self):
        flow.initialize(self.root)
        project = self.root / META / "project.json"
        value = load(project)
        value.update(schema=2, version="2.0.0")
        put(project, value)
        original = project.read_bytes()
        new = flow.initialize(self.root)
        self.assertEqual(3, new["schema"])
        self.assertEqual(value["project_id"], new["project_id"])
        backup = self.root / META / "migrations/project-schema-2.json"
        self.assertEqual(original, backup.read_bytes())
        flow.initialize(self.root)
        self.assertEqual(original, backup.read_bytes())

    def test_version_2_archived_run_is_still_valid_and_unchanged(self):
        old = old_fixture.IndexTests()
        old.setUp()
        self.addCleanup(old.doCleanups)
        # Reproduce the previous run contract without newer metadata.
        with patch.object(ph, "HISTORY_VERSION", 2):
            run = old.run_change()
        self.assertEqual(2, load(run / "manifest.json")["history_version"])
        before = {p.name: p.read_bytes() for p in run.iterdir()}
        self.assertEqual(1, len(ph.verified_history(old.history)))
        self.assertEqual(1, history_index.build(old.root)["runs"])
        self.assertEqual(before, {p.name: p.read_bytes() for p in run.iterdir()})
