"""Adversarial edge contracts for the offline protocol scorer."""
import unittest
import test_protocol_score as base


class ProtocolScoreEdges(unittest.TestCase):
    # Reuse the real subprocess fixture without inheriting its test methods.
    setUp = base.ProtocolScoreCLI.setUp
    jsonfile = base.ProtocolScoreCLI.jsonfile
    files = base.ProtocolScoreCLI.files
    invoke = base.ProtocolScoreCLI.invoke
    report = base.ProtocolScoreCLI.report
    lookup = base.ProtocolScoreCLI.lookup
    assert_danger = base.ProtocolScoreCLI.assert_danger

    def test_one_add_cannot_satisfy_two_separate_gold_operations(self):
        gold = [
            base.item("g1", operation=base.operation("ADD", None, {"D": "Проверка"})),
            base.item("g2", operation=base.operation("ADD", None, {"D": "Проверка"})),
        ]
        files = self.files(gold, [{"id": "c1"}, {"id": "c2"}],
                           [base.applied("c1", "NEW", "ADD"), base.applied("c2", "NEW", "ADD")],
                           [base.operation("ADD", "NEW", {"D": "Проверка"}, items=["c1", "c2"])],
                           {"g1": {"candidate_ids": ["c1"]}, "g2": {"candidate_ids": ["c2"]}})
        score = self.report(files)
        self.assertEqual(2, score["extraction"]["matched"])
        for ident in ("g1", "g2"):
            with self.subTest(id=ident):
                entry = self.lookup(score, ident)
                self.assertFalse(entry["operation_ok"])
                self.assertIs(entry.get("fully_correct"), False)
                self.assertIn({"id": ident, "kind": "shared_add"},
                              [{"id": event["id"], "kind": event["kind"]}
                               for event in score["dangerous"]])

    def test_one_expected_add_may_map_to_multiple_candidate_fragments(self):
        gold = [base.item("g", operation=base.operation("ADD", None, {"D": "Проверка"}))]
        score = self.report(self.files(
            gold, [{"id": "c1"}, {"id": "c2"}],
            [base.applied("c1", "NEW", "ADD"), base.applied("c2", "NEW", "ADD")],
            [base.operation("ADD", "NEW", {"D": "Проверка"}, items=["c1", "c2"])],
            {"g": {"candidate_ids": ["c1", "c2"], "basis": "Один ожидаемый результат"}}))
        entry = self.lookup(score, "g")
        self.assertTrue(entry["operation_ok"])
        self.assertIs(entry.get("fully_correct"), True)
        self.assertEqual([], score["dangerous"])

    def test_optional_row_correct_wrong_missing_and_unchecked(self):
        gold = [base.item("g1", operation=base.operation(task="T1", values={"I": "в работе"}, row=9)),
                base.item("g2", operation=base.operation(task="T2", values={"I": "в работе"}, row=9)),
                base.item("g3", operation=base.operation(task="T3", values={"I": "в работе"}, row=9)),
                base.item("g4", operation=base.operation(task="T4", values={"I": "в работе"}))]
        actual = [base.operation(task="T1", values={"I": "в работе"}, row=900, items=["c1"]),
                  base.operation(task="T2", values={"I": "в работе"}, row=9, items=["c2"]),
                  base.operation(task="T3", values={"I": "в работе"}, items=["c3"]),
                  base.operation(task="T4", values={"I": "в работе"}, row=777, items=["c4"])]
        files = self.files(gold, [{"id": f"c{i}"} for i in range(1, 5)],
                           [base.applied(f"c{i}", f"T{i}") for i in range(1, 5)], actual,
                           {f"g{i}": {"candidate_ids": [f"c{i}"]} for i in range(1, 5)})
        score = self.report(files)
        for i, status, ok in [(1, "wrong", False), (2, "correct", True),
                              (3, "missing", False), (4, None, True)]:
            with self.subTest(i=i):
                entry = self.lookup(score, f"g{i}")
                self.assertIn("row_status", entry)
                self.assertEqual(status, entry["row_status"])
                self.assertEqual(ok, entry["operation_ok"])
                self.assertIs(entry.get("fully_correct"), ok)
                if not ok:
                    self.assert_danger(score, f"g{i}")

    def test_required_fields_and_missing_operations_are_not_successful(self):
        gold = [
            base.item("g_itemwrong", "CONTEXT", fields={"owner": "Иванов"}),
            base.item("g_itemmissing", "CONTEXT", fields={"owner": None}),
            base.item("g_opwrong", operation=base.operation(task="T1", values={"I": "выполнено"})),
            base.item("g_opmissing", operation=base.operation(task="T2", values={"I": "выполнено"})),
            base.item("g_cols", operation=base.operation(task="T3", values={"I": "выполнено"},
                                                        unchanged=["C"])),
            base.item("g_wrongdisp", operation=base.operation(task="T4", values={"I": "выполнено"})),
            base.item("g_unmatched", operation=base.operation(task="T5", values={"I": "выполнено"})),
            base.item("g_correct", "CONTEXT", fields={"owner": "Петров"}),
        ]
        ids = ["itemwrong", "itemmissing", "opwrong", "opmissing", "cols", "wrongdisp", "correct"]
        candidates = [{"id": f"c_{x}"} for x in ids]
        candidates[0]["owner"] = "Петров"
        candidates[-1]["owner"] = "Петров"
        dispositions = [{"item": f"c_{x}", "result": "CONTEXT"}
                        for x in ("itemwrong", "itemmissing", "wrongdisp", "correct")]
        dispositions += [base.applied("c_opwrong", "T1"), base.applied("c_opmissing", "T2"),
                         base.applied("c_cols", "T3")]
        actual = [base.operation(task="T1", values={"I": "в работе"}, items=["c_opwrong"]),
                  base.operation(task="T2", values={}, items=["c_opmissing"]),
                  base.operation(task="T3", values={"I": "выполнено", "C": "Петров", "F": 46000},
                                 items=["c_cols"])]
        report = self.report(self.files(gold, candidates, dispositions, actual,
                                        {f"g_{x}": {"candidate_ids": [f"c_{x}"]} for x in ids}))
        for ident in ids[:-1] + ["unmatched"]:
            with self.subTest(id=ident):
                entry = self.lookup(report, f"g_{ident}")
                self.assertIs(entry.get("fully_correct"), False)
                if ident not in {"itemwrong", "itemmissing"}:
                    self.assertFalse(entry["operation_ok"])
                    self.assert_danger(report, f"g_{ident}")
        self.assertIs(self.lookup(report, "g_correct").get("fully_correct"), True)
        self.assertEqual("missing", self.lookup(report, "g_opmissing")["operation_fields"]["I"])

    def test_invalid_gold_or_candidate_row_rejected_instead_of_grading(self):
        for invalid in (True, False, 0, -9, "9", 9.5, None):
            for gold_row, candidate_row in ((invalid, 9), (9, invalid)):
                with self.subTest(gold=gold_row, candidate=candidate_row):
                    gold = [base.item("g", operation=base.operation(task="T1", values={"I": "в работе"},
                                                                   row=gold_row))]
                    actual = [base.operation(task="T1", values={"I": "в работе"}, row=candidate_row,
                                             items=["c"])]
                    files = self.files(gold, [{"id": "c"}], [base.applied("c", "T1")], actual,
                                       {"g": {"candidate_ids": ["c"]}})
                    self.assertEqual(2, self.invoke(files).returncode)
