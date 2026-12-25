"""Compound numerical literals are atomic in critical-field checks."""
import unittest
import test_asr_quality as base


class CompoundNumbers(unittest.TestCase):
    setUp = base.QualityCLI.setUp
    srt = base.QualityCLI.srt
    jsonfile = base.QualityCLI.jsonfile
    fact = base.QualityCLI.fact
    invoke = base.QualityCLI.invoke
    report = base.QualityCLI.report
    statuses = base.QualityCLI.statuses

    def assert_status(self, expected, actual, status):
        ref = self.srt("gold", [(0, 1000, expected)])
        run = self.srt("run", [(0, 1000, actual)])
        fields = self.jsonfile("facts", [self.fact("n", 0, 1000, [expected])])
        score = self.report(ref, {"x": run}, facts=fields)["x"]
        self.assertEqual({"n": status}, self.statuses(score))

    def test_operator_not_equivalent_to_word_separator(self):
        for compound, separate in (("1/2", "1 2"), ("15:30", "15 30"),
                                   ("1:5", "1 5"), ("6×4", "6 4")):
            with self.subTest(compound=compound):
                self.assert_status(compound, separate, "missing")
                self.assert_status(separate, compound, "missing")

    def test_single_number_not_inside_compound(self):
        for expected, compound in (("25", "1/25"), ("1", "1/25"),
                                   ("30", "15:30"), ("4", "6×4")):
            with self.subTest(expected=expected, compound=compound):
                self.assert_status(expected, compound, "missing")

    def test_negative_sign_variants_preserve_sign(self):
        for signed in ("- 25", "–25", "−25", "– 25"):
            with self.subTest(signed=signed):
                self.assert_status("25", signed, "missing")
                self.assert_status(signed, "25", "missing")
                self.assert_status("-25", signed, "pass")

    def test_operator_whitespace_and_compound_chain(self):
        for expected, actual in (("1/25", "1 / 25"), ("15:30:45", "15 : 30 : 45"),
                                 ("6×4", "6 × 4"), ("-1/25", "– 1 / 25")):
            with self.subTest(expected=expected, actual=actual):
                self.assert_status(expected, actual, "pass")
                self.assert_status(expected, "25", "missing")

    def test_numeric_ranges_are_atomic_and_preserve_endpoint_signs(self):
        for value in ("10–20", "10—20", "10-20", "10 - 20"):
            with self.subTest(value=value):
                self.assert_status("10–20", value, "pass")
                self.assert_status("10", value, "missing")
                self.assert_status("20", value, "missing")
                self.assert_status("10 20", value, "missing")
                self.assert_status(value, "10 20", "missing")
        self.assert_status("-10–-5", "−10 — −5", "pass")
        self.assert_status("-10–-5", "10–5", "missing")
        self.assert_status("-5", "-10–-5", "missing")

    def test_dot_and_iso_dates_are_atomic_without_semantic_equivalence(self):
        for date, fragments in (("25.12.2026", ["25", "12", "2026", "25.12", "25 12 2026"]),
                                ("2026-12-25", ["2026", "12", "25", "2026-12", "2026 12 25"])):
            with self.subTest(date=date):
                for fragment in fragments:
                    self.assert_status(fragment, date, "missing")
                    self.assert_status(date, fragment, "missing")
                self.assert_status(date, date, "pass")
        self.assert_status("25.12.2026", "2026-12-25", "missing")
        self.assert_status("2026-12-25", "2026–12–25", "missing")
        self.assert_status("2026", "25.12.2026г.", "missing")


if __name__ == "__main__":
    unittest.main()
