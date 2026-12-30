"""actions/time-budget: a job over its share of the time limit warns, or fails when asked to."""
from pathlib import Path
import contextlib
import datetime as dt
import email.utils
import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / 'actions/time-budget'
sys.path.insert(0, str(ACTION))
import time_budget  # noqa: E402

# A date far from the real one: the script has to take the time from GitHub's answer.
NOW = dt.datetime(2020, 1, 2, 3, 4, 5, tzinfo=dt.timezone.utc)


def started(minutes_ago):
    at = NOW - dt.timedelta(minutes=minutes_ago)
    return 200, json.dumps({'started_at': at.isoformat().replace('+00:00', 'Z')})


class GitHub(http.server.BaseHTTPRequestHandler):
    """Gives the server's answers in turn, and its last one again after that. An answer is a status, a
    body and, for a connection that breaks early, the number of bytes missing from the body."""

    def do_GET(self):
        self.server.requests.append((self.path, self.headers['Authorization']))
        answers = self.server.answers
        status, body, *missing = answers.pop(0) if len(answers) > 1 else answers[0]
        self.send_response(status)
        self.send_header('Content-Length', str(len(body) + sum(missing)))
        self.end_headers()
        self.wfile.write(body.encode())

    def date_time_string(self, timestamp=None):
        return email.utils.format_datetime(NOW, usegmt=True)

    def log_message(self, *args):
        pass


class TimeBudgetTests(unittest.TestCase):
    def run_budget(self, *answers, **env):
        """(exit code, output, requests) of one run against a server that gives `answers`."""
        with (http.server.HTTPServer(('127.0.0.1', 0), GitHub) as server,
              tempfile.TemporaryDirectory() as folder):
            step_output = Path(folder, 'output')
            step_output.touch()
            server.answers, server.requests = list(answers), []
            thread = threading.Thread(target=server.serve_forever, args=(0.01,))
            thread.start()
            try:
                env = {'GITHUB_API_URL': f'http://127.0.0.1:{server.server_port}', 'GITHUB_REPOSITORY': 'o/r',
                       'TOKEN': 't', 'JOB_ID': '7', 'LIMIT_MINUTES': '120', 'PERCENT': '50', 'FAIL': 'false',
                       'GITHUB_OUTPUT': str(step_output), **env}
                out = io.StringIO()
                with mock.patch.object(time_budget.time, 'sleep') as self.sleep, contextlib.redirect_stdout(out):
                    code = time_budget.main(env)
            finally:
                server.shutdown()
                thread.join()
            self.step_output = step_output.read_text()
            return code, out.getvalue(), server.requests

    def test_over_the_share_warns_and_fails_only_when_asked(self):
        code, out, requests = self.run_budget(started(61))
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith('::warning '), out)
        self.assertIn('61.0 of its 120 minutes (51%)', out)
        self.assertEqual(requests, [('/repos/o/r/actions/jobs/7', 'Bearer t')])

        code, out, _ = self.run_budget(started(61), FAIL='true')
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith('::error '), out)
        self.assertEqual(self.step_output, 'minutes=61.0\n')

    def test_at_or_below_the_share_passes_without_an_annotation(self):
        for minutes, percent in ((60, '50'), (0, '50'), (100, '90')):
            with self.subTest(minutes=minutes, percent=percent):
                code, out, _ = self.run_budget(started(minutes), PERCENT=percent, FAIL='true')
                self.assertEqual(code, 0)
                self.assertNotIn('::', out)

    def test_a_failed_read_is_tried_again(self):
        code, out, requests = self.run_budget((502, 'bad\ngateway'), (*started(61), 10), started(61), FAIL='true')
        self.assertEqual(code, 1)
        self.assertEqual(len(requests), 3)
        self.assertEqual(self.sleep.call_count, 2)

    def test_an_unreadable_start_warns_and_passes(self):
        for answer in ((404, '{}'), (200, '{}'), (200, '[]'), (200, '{"started_at": null}'), (200, 'no\nJSON')):
            with self.subTest(answer=answer):
                code, out, requests = self.run_budget(answer, FAIL='true')
                self.assertEqual(code, 0)
                self.assertTrue(out.startswith('::warning '), out)
                self.assertIn('not checked', out)
                self.assertEqual(self.step_output, '')
                self.assertEqual(out.count('\n'), 1)
                self.assertEqual(len(requests), time_budget.ATTEMPTS)
        code, out, requests = self.run_budget(started(61), JOB_ID='', FAIL='true')
        self.assertEqual((code, requests, self.sleep.call_count), (0, [], 0))
        self.assertTrue(out.startswith('::warning '), out)
        self.assertIn('check_run_id', out)

    def test_invalid_inputs_fail_before_any_request(self):
        for env in ({'LIMIT_MINUTES': ''}, {'LIMIT_MINUTES': '0'}, {'LIMIT_MINUTES': '-5'}, {'LIMIT_MINUTES': 'nan'},
                    {'LIMIT_MINUTES': '9' * 400},
                    {'PERCENT': '0'}, {'PERCENT': '100'}, {'PERCENT': '50%'}, {'FAIL': ''}, {'FAIL': 'yes'}):
            with self.subTest(env=env):
                code, out, requests = self.run_budget(started(1), **env)
                self.assertEqual((code, requests), (1, []))
                self.assertTrue(out.startswith('::error '), out)


class ActionTests(unittest.TestCase):
    STEP = yaml.safe_load((ACTION / 'action.yml').read_text())['runs']['steps'][0]

    def run_step(self, path, **env):
        return subprocess.run([shutil.which('bash'), '--noprofile', '--norc', '-eo', 'pipefail', '-c', self.STEP['run']],
                              env={'PATH': path, 'GITHUB_ACTION_PATH': str(ACTION), **env},
                              capture_output=True, text=True)

    def test_the_step_passes_on_the_script_result(self):
        result = self.run_step(os.environ['PATH'], LIMIT_MINUTES='x')
        self.assertEqual(result.returncode, 1)
        self.assertIn('limit-minutes', result.stdout)

    def test_an_old_python3_leaves_the_check_to_python(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, 'python3').write_text('#!/bin/sh\nexit 1\n')
            Path(folder, 'python3').chmod(0o755)
            Path(folder, 'python').symlink_to(sys.executable)
            result = self.run_step(folder, LIMIT_MINUTES='x')
        self.assertEqual(result.returncode, 1)
        self.assertIn('limit-minutes', result.stdout)

    def test_a_job_without_python_warns_and_passes(self):
        with tempfile.TemporaryDirectory() as empty:
            result = self.run_step(empty)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith('::warning '), result.stdout)


if __name__ == '__main__':
    unittest.main()
