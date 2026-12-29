"""actions/sonar-lcov: an llvm-cov LCOV report becomes one SonarCloud's Rust sensor reads in full."""
from pathlib import Path
import contextlib
import io
import os
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'actions/sonar-lcov'))
import sonar_lcov  # noqa: E402

MAX = 2**31 - 1
U64_MAX = 2**64 - 1

CLI_COPY = """SF:/w/apps/cli/src/../../app/src/prefs.rs
FN:3,_RNvCs1_3cli5prefs
FN:9,_RNvCs1_3cli4load
FNDA:4,_RNvCs1_3cli5prefs
FNDA:0,_RNvCs1_3cli4load
FNF:2
FNH:1
DA:3,4
DA:4,4
DA:9,0
DA:10,0
LF:4
LH:2
end_of_record
"""

APP_COPY = """SF:/w/apps/app/src/prefs.rs
FN:3,_RNvCs2_3app5prefs
FNDA:7,_RNvCs2_3app5prefs
FNF:1
FNH:1
DA:3,7
DA:4,0
DA:9,0
DA:12,1
LF:4
LH:2
end_of_record
"""

OTHER = """SF:/w/apps/app/src/main.rs
FN:1,_RNvCs2_3app4main
FNDA:1,_RNvCs2_3app4main
FNF:1
FNH:1
DA:1,1
DA:2,0
LF:2
LH:1
end_of_record
"""


def record(text, path):
    """Return the lines of the record for `path` in a report."""
    lines = text.split('\n')
    start = lines.index(f'SF:{path}')
    return lines[start:lines.index('end_of_record', start) + 1]


def single(count, kind='DA'):
    body = {
        'DA': f'DA:1,{count}\nDA:2,0\nLF:2\nLH:1\n',
        'FNDA': f'FN:1,f\nFNDA:{count},f\nFNF:1\nFNH:1\nDA:1,1\nLF:1\nLH:1\n',
        'BRDA': f'BRDA:1,0,0,{count}\nBRDA:1,0,1,-\nBRF:2\nBRH:1\nDA:1,1\nLF:1\nLH:1\n',
    }[kind]
    return f'SF:/w/src/lib.rs\n{body}end_of_record\n'


class RewriteTests(unittest.TestCase):
    def test_records_for_one_file_merge_with_summed_hits(self):
        result, merged, clamped = sonar_lcov.rewrite(CLI_COPY + OTHER + APP_COPY)
        self.assertEqual((merged, clamped), (1, 0))
        self.assertEqual(result.count('SF:'), 2)
        self.assertEqual(record(result, '/w/apps/app/src/prefs.rs'), [
            'SF:/w/apps/app/src/prefs.rs',
            'FN:3,_RNvCs1_3cli5prefs',
            'FN:9,_RNvCs1_3cli4load',
            'FN:3,_RNvCs2_3app5prefs',
            'FNDA:4,_RNvCs1_3cli5prefs',
            'FNDA:0,_RNvCs1_3cli4load',
            'FNDA:7,_RNvCs2_3app5prefs',
            'FNF:3',
            'FNH:2',
            'DA:3,11',
            'DA:4,4',
            'DA:9,0',
            'DA:10,0',
            'DA:12,1',
            'LF:5',
            'LH:3',
            'end_of_record',
        ])
        # The merged record takes the first one's place; the file's other records keep theirs.
        self.assertLess(result.index('SF:/w/apps/app/src/prefs.rs'), result.index('SF:/w/apps/app/src/main.rs'))
        self.assertEqual(record(result, '/w/apps/app/src/main.rs'), OTHER.rstrip('\n').split('\n'))

    def test_merged_branches_sum_and_keep_never_reached_branches(self):
        first = 'SF:/w/a/../b.rs\nBRDA:2,0,0,-\nBRDA:2,0,1,3\nBRF:2\nBRH:1\nDA:2,3\nLF:1\nLH:1\nend_of_record\n'
        second = 'SF:/w/b.rs\nBRDA:2,0,0,-\nBRDA:2,0,1,0\nBRDA:5,0,0,2\nBRF:2\nBRH:1\nDA:2,0\nLF:1\nLH:0\nend_of_record\n'
        result, merged, _ = sonar_lcov.rewrite(first + second)
        self.assertEqual(merged, 1)
        self.assertEqual(record(result, '/w/b.rs'), [
            'SF:/w/b.rs', 'FNF:0', 'FNH:0',
            'BRDA:2,0,0,-', 'BRDA:2,0,1,3', 'BRDA:5,0,0,2', 'BRF:3', 'BRH:2',
            'DA:2,3', 'LF:1', 'LH:1', 'end_of_record',
        ])

    def test_count_above_the_sensor_limit_is_clamped(self):
        for kind in ('DA', 'FNDA', 'BRDA'):
            with self.subTest(kind=kind):
                result, merged, clamped = sonar_lcov.rewrite(single(MAX + 1, kind))
                self.assertEqual((merged, clamped), (0, 1))
                self.assertEqual(result, single(MAX, kind))

    def test_u64_max_is_clamped(self):
        result, _, clamped = sonar_lcov.rewrite(single(U64_MAX))
        self.assertEqual(clamped, 1)
        self.assertEqual(result, single(MAX))

    def test_count_at_the_limit_and_zero_are_kept(self):
        for value in (0, MAX):
            with self.subTest(value=value):
                text = single(value)
                self.assertEqual(sonar_lcov.rewrite(text), (text, 0, 0))

    def test_summed_counts_that_overflow_are_clamped(self):
        first = f'SF:/w/x/../lib.rs\nDA:1,{MAX}\nDA:2,0\nLF:2\nLH:1\nend_of_record\n'
        second = f'SF:/w/lib.rs\nDA:1,{MAX}\nDA:2,0\nLF:2\nLH:1\nend_of_record\n'
        result, merged, clamped = sonar_lcov.rewrite(first + second)
        self.assertEqual((merged, clamped), (1, 0))
        self.assertIn(f'DA:1,{MAX}\n', result)
        self.assertIn('DA:2,0\n', result)

    def test_record_listing_a_line_twice_is_summed_once(self):
        text = f'SF:/w/lib.rs\nDA:1,{MAX}\nDA:1,5\nLF:2\nLH:2\nend_of_record\n'
        result, merged, _ = sonar_lcov.rewrite(text)
        self.assertEqual(merged, 0)
        self.assertEqual(result, f'SF:/w/lib.rs\nFNF:0\nFNH:0\nDA:1,{MAX}\nLF:1\nLH:1\nend_of_record\n')

    def test_report_without_duplicates_or_large_counts_is_byte_identical(self):
        # The last record's line order and summary are not the ones a merge would write.
        unusual = 'SF:/w/src/c.rs\nDA:1,1\nFN:1,f\nFNDA:1,f\nFNH:1\nLF:1\nLH:1\nend_of_record\n'
        text = 'TN:\n' + CLI_COPY.replace('/cli/src/../../app/', '/other/') + OTHER + unusual
        self.assertEqual(sonar_lcov.rewrite(text), (text, 0, 0))
        no_final_newline = OTHER.rstrip('\n')
        self.assertEqual(sonar_lcov.rewrite(no_final_newline), (no_final_newline, 0, 0))

    def test_malformed_report_is_an_error(self):
        for text in ('SF:/w/a.rs\nDA:1,x\nend_of_record\n',
                     'SF:/w/a.rs\nDA:1,-1\nend_of_record\n',
                     'SF:/w/a.rs\nDA:1\nend_of_record\n',
                     'SF:/w/a.rs\nDA:1,-\nend_of_record\n',
                     'SF:/w/a.rs\nBRDA:1,0,5\nend_of_record\n',
                     'SF:/w/a.rs\nDA:1,1\n',
                     'SF:/w/a.rs\nSF:/w/b.rs\nend_of_record\n'):
            with self.subTest(text=text), self.assertRaises(sonar_lcov.LcovError):
                sonar_lcov.rewrite(text)


class MainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'lcov.info'

    def tearDown(self):
        self.tmp.cleanup()

    def run_main(self, path='lcov.info'):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err, \
                contextlib.chdir(self.tmp.name):
            status = sonar_lcov.main(['sonar_lcov.py', path])
        return status, out.getvalue(), err.getvalue()

    def test_rewrites_the_file_in_place(self):
        self.path.write_text(CLI_COPY + APP_COPY + single(U64_MAX))
        status, out, _ = self.run_main()
        self.assertEqual(status, 0)
        self.assertIn('merged 1 duplicate record(s) into others; clamped counts in 1 record(s)', out)
        text = self.path.read_text()
        self.assertEqual(text.count('SF:'), 2)
        self.assertIn(f'DA:1,{MAX}\n', text)
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), ['lcov.info'])

    def test_error_leaves_the_file_unchanged(self):
        broken = CLI_COPY + APP_COPY + 'SF:/w/a.rs\nDA:1,x\nend_of_record\n'
        self.path.write_text(broken)
        status, _, err = self.run_main()
        self.assertEqual(status, 1)
        self.assertIn('::error::', err)
        self.assertIn("count 'x' is not a whole number", err)
        self.assertEqual(self.path.read_text(), broken)
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), ['lcov.info'])

    def test_a_path_outside_the_working_directory_is_refused(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        report = Path(outside.name) / 'lcov.info'
        report.write_text(single(U64_MAX))
        for path in (str(report), os.path.relpath(report, self.tmp.name)):
            with self.subTest(path=path):
                status, _, err = self.run_main(path)
                self.assertEqual(status, 1)
                self.assertIn('not in the working directory', err)
        self.assertEqual(report.read_text(), single(U64_MAX))

    def test_missing_file_is_an_error(self):
        status, _, err = self.run_main()
        self.assertEqual(status, 1)
        self.assertIn('::error::', err)


class WorkflowTests(unittest.TestCase):
    def test_scan_prepares_lcov_after_both_rust_coverage_paths(self):
        workflow = yaml.load((ROOT / '.github/workflows/sonarcloud.yml').read_text(), Loader=yaml.BaseLoader)
        steps = workflow['jobs']['sonarcloud']['steps']
        names = [step.get('name') or step.get('uses', '') for step in steps]
        prepare = names.index('Prepare Rust LCOV for the sensor')
        self.assertLess(names.index('Generate Rust coverage'), prepare)
        self.assertLess(names.index('Combine shard coverage'), prepare)
        self.assertLess(prepare, names.index('SonarCloud Scan'))
        step = steps[prepare]
        self.assertEqual(step['uses'], 'storytold/craft-common-actions/actions/sonar-lcov@main')
        self.assertEqual(step['with']['path'], 'lcov.info')
        self.assertIn("hashFiles('lcov.info') != ''", step['if'])
        self.assertIn("steps.token.outputs.available == 'true'", step['if'])
        action = yaml.load((ROOT / 'actions/sonar-lcov/action.yml').read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(action['inputs']['path']['default'], 'lcov.info')
        run = action['runs']['steps'][0]
        self.assertEqual(run['env']['SCRIPT'], '${{ github.action_path }}/sonar_lcov.py')
        self.assertIn('"$SCRIPT" "$LCOV_PATH"', run['run'])


if __name__ == '__main__':
    unittest.main()
