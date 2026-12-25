"""Partial overlap must not satisfy a purportedly matched independent finding."""
import tempfile
from pathlib import Path
import unittest

import test_review as fixtures
import review

class CompletenessStrictTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def report(self, text, clue, cited, *, finding=False):
        case = fixtures.new_case(self.root, text)
        blind, draft = fixtures.basic_inputs(case)
        blind["items"][0].update(title="Независимая находка", evidence=[[1, clue]])
        draft["items"][0]["evidence"] = [[1, cited]]
        independent = review.independent(self.root, case, blind)
        version = review.prepare(self.root, case, draft)["version"]
        doc = {"agent": "B", "version": version, "checked": [1], "conclusion": "Проверка полноты",
               "matches": {"N1": ["F1" if finding else "T1"]},
               "independent_sha256": independent["independent_sha256"], "findings": []}
        if finding:
            doc["findings"].append({"id": "F1", "item_ids": [], "finding": "Не рассмотрен отдельный результат",
                                    "proposal": "Зафиксировать пропуск", "evidence": [[1, "расход."]]})
        return review.report(self.root, case, "completeness", doc)

    def test_overlap_only_by_surname_does_not_cover_different_action(self):
        with self.assertRaises(ValueError):
            self.report("Проверить комплектность, Иванов, уточнить расход.",
                        "Иванов, уточнить расход.", "Проверить комплектность, Иванов")

    def test_full_independent_quote_in_target_is_accepted(self):
        result = self.report("Проверить комплектность и согласовать объём завтра.",
                             "согласовать объём завтра.", "и согласовать объём завтра.")
        self.assertEqual(0, result["findings"])

    def test_partial_quote_of_separate_finding_records_problem(self):
        result = self.report("Проверить комплектность. Уточнить расход.",
                             "Уточнить расход.", "Проверить комплектность.", finding=True)
        self.assertEqual(1, result["findings"])
