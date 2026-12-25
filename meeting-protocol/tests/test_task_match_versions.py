"""Matcher migration tests: new conservative identities, old immutable projections."""
from pathlib import Path
import tempfile
import re
import shutil
import unittest
from unittest.mock import patch
import test_history_index as hist
from test_review import new_case, decide_basic
from mp_io import put, load, META, INPUT
import history_index as hi
import protocol_history as ph
import project_flow as flow
import review
import publication
import meeting


def renumber(data, *, owner=False, date=False):
    def edit(xml):
        def row(match):
            old = match.group()
            result = old.replace('>1</t>', '>99</t>', 1)
            if owner:
                result = result.replace('Учебный отдел', 'Другой отдел')
            if date:
                result = re.sub(r'(<c r="F9"[^>]*><v>)\d+', r'\g<1>47500', result)
            return result
        return re.sub(r'<row r="9"[^>]*>.*?</row>', row, xml, flags=re.S)
    return hist.modify_sheet(data, edit)


class MatcherVersions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.base = (hist.SKILL / "assets/demo/input.xlsx").read_bytes()

    def test_title_alone_never_confirms_new_identity(self):
        for changes in ({"owner": True}, {"date": True}, {"owner": True, "date": True}):
            with self.subTest(changes=changes):
                candidate = renumber(self.base, **changes)
                self.assertNotEqual(ph.read_rows(self.base)[9], ph.read_rows(candidate)[9])
                delta = [e for e in hi.compare(self.base, candidate) if e.get("row") == 9]
                self.assertTrue(any(e.get("match") == "unresolved" for e in delta))
                self.assertFalse(any(e.get("match") == "title" for e in delta))

    def test_unique_same_payload_renumber_retains_identity(self):
        candidate = renumber(self.base)
        old_id = hi.task_ids(self.root, self.base)[9]
        delta = [e for e in hi.compare(self.base, candidate) if e.get("row") == 9 and e.get("field") == "B"]
        self.assertEqual(1, len(delta))
        self.assertEqual(old_id, delta[0]["task_id"])
        self.assertEqual("title_payload", delta[0]["match"])

    def test_title_only_even_with_empty_payload_is_unresolved(self):
        # Direct matcher input avoids inventing workbook structural edits.
        from types import SimpleNamespace
        old = SimpleNamespace(tasks={9: {"B": "1", "D": "Одинаковое название"}})
        new = SimpleNamespace(tasks={9: {"B": "99", "D": "Одинаковое название"}})
        self.assertEqual({}, hi._match(old, new))
        # A routine status is not an independent identity signal.
        old.tasks[9]["I"] = new.tasks[9]["I"] = "в работе"
        self.assertEqual({}, hi._match(old, new))

    def test_old_archive_keeps_title_relation_and_exact_external_files(self):
        legacy = hist.IndexTests()
        legacy.setUp()
        self.addCleanup(legacy.doCleanups)
        legacy.run_change()
        before = legacy.current.read_bytes()
        candidate = renumber(before, owner=True, date=True)
        legacy.current.write_bytes(candidate)
        second = legacy.run_change(number=2, values={"I": "выполнено"}, external=before,
                                   text="Итоги.\n\nРабота выполнена.", quote="Работа выполнена.")
        self.assertNotIn("task_match_version", load(second / "manifest.json"))
        hi.build(legacy.root)
        ext, = (legacy.history / "external-edits").glob("E-*")
        files = {path.name: path.read_bytes() for path in ext.iterdir()}
        self.assertTrue(any(e.get("match") == "title" and e.get("task_id") == legacy.task
                            for e in load(ext / "differences.json")))
        shutil.rmtree(ext)
        shutil.rmtree(legacy.indexes)
        hi.build(legacy.root)
        self.assertEqual(files, {path.name: path.read_bytes() for path in ext.iterdir()})
        self.assertEqual(legacy.task, hi.task_ids(legacy.root, legacy.current.read_bytes())[9])

    def test_new_external_edit_publishes_with_pinned_version_and_rebuilds(self):
        case = new_case(self.root)
        decide_basic(self.root, case)
        publication.publish(self.root, case)
        current = self.root / ph.CURRENT_NAME
        old_id = hi.task_ids(self.root, current.read_bytes())[9]
        current.write_bytes(renumber(current.read_bytes(), owner=True, date=True))
        expected = hi.task_ids(self.root, current.read_bytes())[9]
        self.assertNotEqual(old_id, expected)
        second = new_case(self.root, "Учебный отчёт завершён.")
        self.assertEqual(2, load(second / INPUT / "selection.json")["task_match_version"])
        self.assertEqual(2, load(second / "manifest.json")["task_match_version"])
        self.assertEqual(expected, next(e["task_id"] for e in load(second / INPUT / "rows.json") if e["row"] == 9))

        def update(draft):
            draft["operations"] = [dict(op="UPDATE", row=9, items=["T1"], reason="Завершён отчёт", chronology="Сверено новое основание",
                                        values={"I": "выполнено"})]
        decide_basic(self.root, second, update)
        plan = review.verified_plan(self.root, second)
        self.assertEqual(2, plan["task_match_version"])
        self.assertEqual(expected, plan["operations"][0]["task_id"])
        result = publication.publish(self.root, second)
        run = self.root / META / "history" / result["run"]
        self.assertEqual(2, load(run / "manifest.json")["task_match_version"])
        self.assertEqual(expected, hi.task_ids(self.root, current.read_bytes())[9])
        ext, = (self.root / META / "history/external-edits").glob("E-*")
        original = {p.name: p.read_bytes() for p in ext.iterdir()}
        self.assertTrue(any(e.get("match") == "unresolved" for e in load(ext / "differences.json")))
        shutil.rmtree(ext)
        shutil.rmtree(self.root / META / "indexes")
        hi.build(self.root)
        self.assertEqual(original, {p.name: p.read_bytes() for p in ext.iterdir()})
        manifest = load(run / "manifest.json")
        manifest.pop("task_match_version")
        put(run / "manifest.json", manifest)
        self.assertRaises(ValueError, ph.verified_history, self.root / META / "history")

    def test_unversioned_pending_selection_replays_v1_not_new_preview(self):
        for transition in (False, True):
            with self.subTest(transition=transition), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                first = new_case(root)
                decide_basic(root, first)
                publication.publish(root, first)
                current = root / ph.CURRENT_NAME
                old_id = hi.task_ids(root, current.read_bytes())[9]
                if transition:
                    second = new_case(root, "Учебный отчёт завершён.")
                current.write_bytes(renumber(current.read_bytes(), owner=True, date=True))
                self.assertNotEqual(old_id, hi.task_ids(root, current.read_bytes())[9])
                if transition:
                    with patch.object(flow, "finish_transition", side_effect=OSError("interrupted")):
                        self.assertRaises(OSError, flow.refresh, root, second, ph.CURRENT_NAME)
                    path = second / "transition.json"
                    saved = load(path)
                    saved["selection"].pop("task_match_version")
                    # Reconstruct the genuine pre-journal wire format; never
                    # treat a stale modern intent digest as a valid legacy case.
                    saved.pop("initial_sha256", None)
                    saved.pop("journal_schema", None)
                    put(path, saved)
                    put(second / "previous-bases" / saved["version"] / "transition.json", saved)
                else:
                    with patch.object(flow, "attach_book", side_effect=OSError("interrupted")):
                        self.assertRaises(OSError, new_case, root, "Учебный отчёт завершён.")
                    second = flow.meeting_path(root, "M-000002")
                    # Emulate an older process that persisted its start intent
                    # before the v2 field existed.
                    for path in (second / INPUT / "selection.json", second / "manifest.json",
                                 second / "source-manifest.json"):
                        saved = load(path)
                        saved.pop("task_match_version")
                        put(path, saved)
                meeting.resume(root, second)
                self.assertNotIn("task_match_version", load(second / INPUT / "selection.json"))
                self.assertNotIn("task_match_version", load(second / "manifest.json"))
                rows = load(second / INPUT / "rows.json")
                self.assertEqual(old_id, next(e["task_id"] for e in rows if e["row"] == 9))
                def update(draft):
                    draft["operations"] = [dict(op="UPDATE", row=9, items=["T1"],
                                                values={"I": "выполнено"}, reason="Завершён отчёт",
                                                chronology="Сверено новое основание")]
                decide_basic(root, second, update)
                plan = review.verified_plan(root, second)
                self.assertNotIn("task_match_version", plan)
                self.assertEqual(old_id, plan["operations"][0]["task_id"])
                result = publication.publish(root, second)
                run = root / META / "history" / result["run"]
                self.assertNotIn("task_match_version", load(run / "manifest.json"))
                self.assertEqual(old_id, hi.task_ids(root, current.read_bytes())[9])

    def test_managed_v2_plan_cannot_omit_matcher_pin(self):
        first = new_case(self.root)
        decide_basic(self.root, first)
        publication.publish(self.root, first)
        current = self.root / ph.CURRENT_NAME
        old_id = hi.task_ids(self.root, current.read_bytes())[9]
        candidate = renumber(current.read_bytes(), owner=True, date=True)
        current.write_bytes(candidate)
        second = new_case(self.root, "Учебный отчёт завершён.")

        def update(draft):
            draft["operations"] = [dict(op="UPDATE", row=9, items=["T1"],
                                        values={"I": "выполнено"}, reason="Завершён отчёт",
                                        chronology="Сверено новое основание")]
        decide_basic(self.root, second, update)
        plan = review.verified_plan(self.root, second)
        self.assertNotEqual(old_id, plan["operations"][0]["task_id"])
        self.assertEqual(2, plan.pop("task_match_version"))
        plan["operations"][0]["task_id"] = old_id
        for disposition in plan["dispositions"]:
            if disposition["result"] == "APPLIED":
                disposition["task_id"] = old_id
        basis = self.root / load(second / "manifest.json")["workbook_copy"]
        source = second / "03-transcription/transcript.txt"
        history = self.root / META / "history"
        before_runs = {p.name for p in history.glob("run-*")}
        with self.assertRaisesRegex(ValueError, "matcher version"):
            ph.apply_run(basis, source, plan, self.root,
                         project=True, expected_current_sha256=ph.sha256(candidate))
        self.assertEqual(candidate, current.read_bytes())
        self.assertEqual(before_runs, {p.name for p in history.glob("run-*")})

    def test_managed_source_requires_its_case_id(self):
        for correction in (False, True):
            for wrong_case in (None, "M-999999"):
                with self.subTest(correction=correction, wrong_case=wrong_case), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    first = new_case(root)
                    decide_basic(root, first)
                    publication.publish(root, first)
                    current = root / ph.CURRENT_NAME
                    old_id = hi.task_ids(root, current.read_bytes())[9]
                    candidate = renumber(current.read_bytes(), owner=True, date=True)
                    current.write_bytes(candidate)
                    second = new_case(root, "Учебный отчёт завершён.")

                    def update(draft):
                        draft["operations"] = [dict(op="UPDATE", row=9, items=["T1"],
                                                    values={"I": "выполнено"}, reason="Завершён отчёт",
                                                    chronology="Сверено новое основание")]
                    decide_basic(root, second, update)
                    plan = review.verified_plan(root, second)
                    plan.pop("task_match_version")
                    plan.pop("verification")
                    plan.pop("case_id")
                    if wrong_case:
                        plan["case_id"] = wrong_case
                        plan["meeting_id"] = wrong_case
                    plan["operations"][0]["task_id"] = old_id
                    for disposition in plan["dispositions"]:
                        if disposition["result"] == "APPLIED":
                            disposition["task_id"] = old_id
                    basis = root / load(second / "manifest.json")["workbook_copy"]
                    source = second / "03-transcription/transcript.txt"
                    if correction:
                        # Even a canonical-looking file under a correction path
                        # without its own manifest may not opt out of case binding.
                        copy = root / META / "corrections/C-000001/03-transcription/transcript.txt"
                        put(copy, source.read_bytes())
                        source = copy
                    history = root / META / "history"
                    before_runs = {p.name for p in history.glob("run-*")}
                    with self.assertRaisesRegex(ValueError, "source case"):
                        ph.apply_run(basis, source, plan, root,
                                     project=True, expected_current_sha256=ph.sha256(candidate))
                    self.assertEqual(candidate, current.read_bytes())
                    self.assertEqual(before_runs, {p.name for p in history.glob("run-*")})

    def test_direct_v2_wrong_legacy_id_refused_before_any_workbook_write(self):
        fixture = hist.IndexTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.run_change()
        before = fixture.current.read_bytes()
        candidate = renumber(before, owner=True)
        fixture.current.write_bytes(candidate)
        existing = {p.name for p in fixture.history.glob("run-*")}
        self.assertNotEqual(fixture.task, hi.task_ids(fixture.root, candidate)[9])
        self.assertRaises(ValueError, fixture.run_change, number=2, values={"I": "выполнено"},
                          external=before, task_id=fixture.task,
                          text="Итоги.\n\nРабота выполнена.", quote="Работа выполнена.",
                          extra=lambda plan: plan.update(task_match_version=2))
        self.assertEqual(candidate, fixture.current.read_bytes())
        self.assertEqual(existing, {p.name for p in fixture.history.glob("run-*")})

    def test_invalid_version_and_mismatched_selection(self):
        case = new_case(self.root)
        choice_file = case / INPUT / "selection.json"
        choice = load(choice_file)
        saved = dict(choice)
        for version in (True, 1, 3, "2", None):
            with self.subTest(version=version):
                choice["task_match_version"] = version
                put(choice_file, choice)
                self.assertRaises(ValueError, flow.ensure_inputs, self.root, case)
        choice = dict(saved)
        choice.pop("task_match_version", None)
        put(choice_file, choice)
        self.assertRaises(ValueError, flow.ensure_inputs, self.root, case)


if __name__ == "__main__":
    unittest.main()
