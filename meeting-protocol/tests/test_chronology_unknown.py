"""Regression: an undated recording cannot overwrite a dated workbook fact."""
import unittest
import test_history_extended as fixtures
import protocol_history as ph


class UnknownMeetingChronology(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.RevisionHistory()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_undated_meeting_cannot_replace_dated_status_or_k(self):
        f = self.fixture
        f.publish(f.plan("Работа завершена.", fields={"I": "выполнено"}))
        old = f.current.read_bytes()
        plan = f.plan("Работа не завершена.", number=2, day=None, fields={"I": "в работе"})
        with self.assertRaisesRegex(ValueError, "K9"):
            f.publish(plan)
        self.assertEqual(old, f.current.read_bytes())
        self.assertEqual(1, len(ph.verified_history(f.history)))

    def test_undated_meeting_cannot_delete_dated_row(self):
        f = self.fixture
        f.publish(f.plan("Работа завершена.", fields={"I": "выполнено"}))
        plan = {"meeting_date": None, "operations": [
            {"op": "DELETE", "row": 9, "task_id": f.task}]}
        with self.assertRaisesRegex(ValueError, "K9"):
            ph._check_chronology(f.current.read_bytes(), plan)

    def test_add_and_updates_to_undated_rows_remain_allowed(self):
        f = self.fixture
        f.publish(f.plan("Работа завершена.", fields={"I": "выполнено"}))
        ph._check_chronology(f.current.read_bytes(), {
            "meeting_date": None, "operations": [{"op": "ADD"}]})
        f.publish(f.plan("Другая задача проверена.", number=2, row=10,
                         day=None, fields={"I": "выполнено"}))
        rows = ph.read_rows(f.current.read_bytes())
        self.assertEqual("20.03.2026", rows[9]["K"])
        self.assertEqual("Дата не установлена", rows[10]["K"])
        self.assertEqual("выполнено", rows[10]["I"])

    def test_explicit_correction_can_retract_its_own_date(self):
        f = self.fixture
        first = f.publish(f.plan("Работа завершена.", fields={"I": "выполнено"}))
        plan = f.plan("Организатор отозвал дату встречи.", prior=first, day=None, fields={})
        plan["operations"][0]["field_evidence"] = {"K": plan["operations"][0]["evidence"]}
        f.publish(plan)
        row = ph.read_rows(f.current.read_bytes())[9]
        self.assertEqual("Дата не установлена", row["K"])
        self.assertEqual("выполнено", row["I"])

    def test_undated_meeting_cannot_overwrite_known_assignment_date(self):
        f = self.fixture
        original = f.base.read_bytes()
        data, _ = ph.edit_workbook(original, [{
            "op": "UPDATE", "row": 9, "task_id": f.task,
            "values": {"E": fixtures.serial("2026-03-20")}}])
        plan = {"meeting_date": None, "operations": [
            {"op": "UPDATE", "row": 9, "task_id": f.task,
             "values": {"E": fixtures.serial("2026-03-19")}}]}
        with self.assertRaisesRegex(ValueError, "E9"):
            ph._check_chronology(data, plan)


if __name__ == "__main__":
    unittest.main()
