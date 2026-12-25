import unittest
import test_asr_quality as base


class QualityEdges(unittest.TestCase):
    setUp = base.QualityCLI.setUp
    srt = base.QualityCLI.srt
    jsonfile = base.QualityCLI.jsonfile
    fact = base.QualityCLI.fact
    invoke = base.QualityCLI.invoke
    report = base.QualityCLI.report
    statuses = base.QualityCLI.statuses

    def test_partial_cue_critical_is_ambiguous(self):
        ref = self.srt('gold', [(10000, 11000, 'согласовать проект')])
        run = self.srt('run', [(0, 10001, 'согласовать проект')])
        fields = self.jsonfile('facts', [self.fact('act', 10000, 11000, ['согласовать проект'])])
        self.assertEqual({'act': 'ambiguous'}, self.statuses(self.report(ref, {'x': run}, facts=fields)['x']))

    def test_full_cue_match_not_downgraded_by_partial_match(self):
        ref = self.srt('gold', [(10000, 11000, 'согласовать проект')])
        run = self.srt('run', [(0, 10001, 'согласовать проект'), (10001, 11000, 'согласовать проект')])
        fields = self.jsonfile('facts', [self.fact('act', 10000, 11000, ['согласовать проект'])])
        self.assertEqual({'act': 'pass'}, self.statuses(self.report(ref, {'x': run}, facts=fields)['x']))

    def test_no_join_across_sentence_boundary(self):
        ref = self.srt('gold', [(0, 1000, 'A: не начинать')])
        fields = self.jsonfile('facts', [self.fact('neg', 0, 1000, ['не начинать'])])
        for mark in '.!?':
            with self.subTest(mark=mark):
                run = self.srt('run', [(0, 500, 'A: не' + mark), (500, 1000, 'A: начинать')])
                self.assertEqual({'neg': 'missing'}, self.statuses(self.report(ref, {'x': run}, facts=fields)['x']))

    def test_multiline_different_labels_rejected(self):
        ref = self.srt('gold', [(0, 1000, 'A: нет')])
        run = self.srt('run', [(0, 1000, 'A: нет\nB: начинать')])
        self.assertEqual(2, self.invoke(ref, {'x': run}).returncode)

    def test_colon_in_plain_speech_not_stripped(self):
        ref = self.srt('gold', [(0, 1000, 'Срок выполнения: 15 января')])
        run = self.srt('run', [(0, 1000, '15 января')])
        score = self.report(ref, {'x': run})['x']
        self.assertEqual(4, score['wer']['reference_units'])
        self.assertEqual(2, score['wer']['errors'])
        self.assertAlmostEqual(0.5, score['wer']['rate'])

    def test_explicit_and_standard_speaker_labels(self):
        ref = self.srt('gold', [(0, 1000, 'Иванов: готово'), (1000, 2000, 'Петров: верно'), (2000, 3000, 'Петров: точно')])
        run = self.srt('run', [(0, 1000, 'Custom label: готово'), (1000, 2000, 'speaker_0: верно'), (2000, 3000, 'Спикер 2: точно')])
        maps = self.jsonfile('maps', {'x': {'Custom label': 'Иванов', 'speaker_0': 'Петров', 'Спикер 2': 'Петров'}})
        score = self.report(ref, {'x': run}, maps=maps)['x']
        self.assertEqual(0, score['wer']['errors'])
        self.assertEqual(3000, score['speakers']['correct_ms'])

    def test_numeric_literal_distinctions(self):
        cases = [('-25', '25'), ('2,5', '2 5'), ('50%', '50'), ('1 250', '250'), ('1 250', '125 0')]
        for good, bad in cases:
            with self.subTest(good=good, bad=bad):
                ref = self.srt('gold', [(0, 1000, good)])
                run = self.srt('run', [(0, 1000, bad)])
                fields = self.jsonfile('facts', [self.fact('n', 0, 1000, [good])])
                self.assertEqual({'n': 'missing'}, self.statuses(self.report(ref, {'x': run}, facts=fields)['x']))

    def test_grouped_number_not_substring(self):
        ref = self.srt('gold', [(0, 1000, '250')])
        run = self.srt('run', [(0, 1000, '1 250')])
        fields = self.jsonfile('facts', [self.fact('n', 0, 1000, ['250'])])
        self.assertEqual({'n': 'missing'}, self.statuses(self.report(ref, {'x': run}, facts=fields)['x']))

    def test_output_create_only(self):
        ref = self.srt('gold', [(0, 1000, 'да')])
        run = self.srt('run', [(0, 1000, 'да')])
        out = self.root / 'report.json'
        out.write_bytes(b'old report')
        original = out.read_bytes()
        self.assertEqual(2, self.invoke(ref, {'x': run}, output=out).returncode)
        self.assertEqual(original, out.read_bytes())


if __name__ == '__main__':
    unittest.main()
