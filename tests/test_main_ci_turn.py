"""actions/main-ci-turn: one main CI run works at a time, then the newest tip goes, spaced by the interval."""
from pathlib import Path
import contextlib
import datetime as dt
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'actions/main-ci-turn'))
import main_ci_turn as turn  # noqa: E402

NOW = dt.datetime(2026, 12, 4, 12, 0, tzinfo=dt.timezone.utc)


def at(minutes_ago):
    return (NOW - dt.timedelta(minutes=minutes_ago)).isoformat().replace('+00:00', 'Z')


def turn_job(status='completed', started=True, conclusion='success', minutes_ago=0, prefix='gate / '):
    return {'name': prefix + turn.TURN_JOB, 'status': status, 'conclusion': conclusion if status == 'completed' else None,
            'completed_at': at(minutes_ago) if status == 'completed' else None,
            'steps': [{'name': turn.START_STEP, 'conclusion': 'success' if started else 'skipped'}]}


def leg(name='gate (ubuntu-24.04)', status='in_progress', minutes_ago=0, conclusion='success', prefix='gate / '):
    return {'name': prefix + name, 'status': status, 'conclusion': conclusion if status == 'completed' else None,
            'completed_at': at(minutes_ago) if status == 'completed' else None, 'steps': []}


def run(id_, sha, status='in_progress', minutes_ago=0, conclusion=None):
    return {'id': id_, 'head_sha': sha, 'status': status, 'conclusion': conclusion, 'updated_at': at(minutes_ago)}


class Decide:
    def __init__(self, own=(100, 'c'), tip='c', interval=30, rerun=False):
        self.own, self.tip, self.interval, self.rerun = {'id': own[0], 'head_sha': own[1]}, tip, interval, rerun

    def __call__(self, *runs_and_jobs):
        runs = [r for r, _ in runs_and_jobs]
        jobs = {r['id']: j for r, j in runs_and_jobs}
        return turn.decide(self.own, self.tip, runs, lambda r: jobs[r['id']], NOW, self.interval, self.rerun, 'main')[0]


class DecideTests(unittest.TestCase):
    def test_a_commit_that_is_no_longer_the_tip_is_superseded_only_by_a_newer_run_that_started(self):
        self.assertEqual(Decide(tip='d')((run(101, 'd'), [turn_job(minutes_ago=1)])), 'superseded')

    def test_a_newer_queued_or_waiting_run_never_ends_a_started_turn(self):
        # The nightly builds the tip of the moment; a push right after it must not leave that commit untested.
        for newer in ([turn_job(status='in_progress')], [turn_job(status='queued')], []):
            with self.subTest(newer=newer):
                self.assertEqual(Decide(tip='d')((run(101, 'd'), newer)), 'run')

    def test_a_newer_run_whose_turn_job_is_not_listed_yet_never_ends_a_started_turn(self):
        # The jobs API can list a run's other jobs before its turn job; queued or preliminary work is not a start.
        self.assertEqual(Decide(tip='d')((run(101, 'd'), [leg('build', status='queued', prefix='')])), 'run')
        # A preliminary job, running or finished, is not the start of the newer run's work.
        for status in ('in_progress', 'completed'):
            with self.subTest(preliminary=status):
                preliminary = [leg('cold cache clear', status=status, prefix=''), leg('build', status='queued', prefix='')]
                self.assertEqual(Decide(tip='d')((run(101, 'd'), preliminary)), 'run')
        # Work with a result in a newer run without a turn job did start: the older run yields.
        started = [leg('build', status='completed', prefix=''), leg('test', prefix='')]
        self.assertEqual(Decide(tip='d')((run(101, 'd'), started)), 'superseded')

    def test_an_old_commit_is_still_tested_when_no_newer_run_will_test_anything(self):
        # The tip's turn was cancelled (an older turn joined the group after it), or the tip did
        # not start this workflow at all.
        cancelled = (run(101, 'd', status='completed', conclusion='cancelled'), [turn_job(conclusion='cancelled', started=False)])
        self.assertEqual(Decide(tip='d')(cancelled), 'run')
        self.assertEqual(Decide(tip='d')(), 'run')

    def test_the_tip_waits_while_another_run_works_and_never_cancels_it(self):
        self.assertEqual(Decide()((run(90, 'a'), [turn_job(minutes_ago=40), leg()])), 'wait')

    def test_a_run_gives_up_the_turn_once_its_gate_has_a_result(self):
        # Only cache warm legs are left: the next run starts while they save the cache.
        warming = [turn_job(minutes_ago=40), leg(status='completed', minutes_ago=1), leg('cache warm (ubuntu-24.04)'),
                   leg('cache warm 2/3 (ubuntu-24.04)')]
        self.assertEqual(Decide()((run(90, 'a'), warming)), 'run')
        # The gate still runs, or another job besides the cache warm legs does.
        testing = [turn_job(minutes_ago=40), leg(), leg('cache warm (ubuntu-24.04)')]
        self.assertEqual(Decide()((run(90, 'a'), testing)), 'wait')
        linting = warming + [leg('lint (ubuntu-24.04)')]
        self.assertEqual(Decide()((run(90, 'a'), linting)), 'wait')
        # A run without a gate job, such as an app's own jobs behind main-ci-turn.yml, works until it ends.
        own_jobs = [turn_job(minutes_ago=40, prefix='turn / '), leg('cache warm corpus', prefix='')]
        self.assertEqual(Decide()((run(90, 'a'), own_jobs)), 'wait')

    def test_a_run_whose_jobs_all_ended_long_ago_does_not_block(self):
        # GitHub can leave a run in progress after its only job was canceled.
        stale_minutes = turn.STALE_MINUTES * 2
        cancelled = [leg('corpus', status='completed', conclusion='cancelled', minutes_ago=stale_minutes, prefix='')]
        self.assertEqual(Decide()((run(90, 'a', minutes_ago=stale_minutes), cancelled)), 'run')
        turned = [turn_job(minutes_ago=stale_minutes), leg('corpus', status='completed', minutes_ago=stale_minutes, prefix='turn / ')]
        self.assertEqual(Decide(interval=15)((run(90, 'a', minutes_ago=stale_minutes), turned)), 'run')
        # A run without a turn job that tested its commit still counts as testing it after it stops blocking.
        tested = (run(101, 'd', minutes_ago=stale_minutes),
                  [leg('build', status='completed', minutes_ago=stale_minutes, prefix='')])
        self.assertEqual(Decide(tip='d')(tested), 'superseded')
        same = (run(99, 'c', minutes_ago=stale_minutes), [leg('build', status='completed', minutes_ago=stale_minutes, prefix='')])
        self.assertEqual(Decide()(same), 'superseded')
        canceled = (run(101, 'd', minutes_ago=stale_minutes), cancelled)
        self.assertEqual(Decide(tip='d')(canceled), 'run')
        # Between two jobs of a working run, every listed job can be complete for a moment.
        between = [turn_job(minutes_ago=40), leg('corpus', status='completed', minutes_ago=1, prefix='turn / ')]
        self.assertEqual(Decide()((run(90, 'a'), between)), 'wait')

    def test_waiting_runs_do_not_block_each_other(self):
        # An older run still in its turn would see a newer tip and end; it is not working.
        older = (run(95, 'b'), [turn_job(status='in_progress')])
        self.assertEqual(Decide()(older), 'run')

    def test_the_interval_spaces_starts_even_after_the_previous_run_ended(self):
        ended = (run(90, 'a', status='completed', conclusion='success', minutes_ago=5), [turn_job(minutes_ago=20)])
        self.assertEqual(Decide()(ended), 'wait')
        self.assertEqual(Decide(interval=15)(ended), 'run')

    def test_fractional_minute_interval_is_enforced(self):
        ended = (run(90, 'a', status='completed'), [turn_job(minutes_ago=1 / 3)])
        with mock.patch.dict(os.environ, {'INTERVAL_MINUTES': '0.5'}):
            self.assertEqual(Decide(interval=turn.number('INTERVAL_MINUTES', 30))(ended), 'wait')

    def test_a_superseded_run_sets_no_start(self):
        skipped = (run(90, 'a', status='completed', conclusion='success', minutes_ago=5), [turn_job(started=False, minutes_ago=5)])
        self.assertEqual(Decide()(skipped), 'run')

    def test_a_failed_turn_counts_as_started_since_its_jobs_then_run(self):
        failed = (run(90, 'a'), [turn_job(conclusion='failure', started=False, minutes_ago=50), leg()])
        self.assertEqual(Decide()(failed), 'wait')

    def test_a_run_without_a_turn_job_is_working_once_it_has_jobs(self):
        self.assertEqual(Decide()((run(90, 'a'), [{'name': 'build', 'status': 'in_progress'}])), 'wait')
        self.assertEqual(Decide()((run(90, 'a', status='queued'), [])), 'run')

    def test_a_second_run_of_the_same_commit_leaves_it_to_the_first(self):
        first = (run(99, 'c'), [turn_job(status='in_progress')])
        self.assertEqual(Decide()(first), 'superseded')
        self.assertEqual(Decide(own=(98, 'c'))(first), 'run')

    def test_a_rerun_tests_its_commit_after_the_working_run_without_the_interval(self):
        working = (run(90, 'a'), [turn_job(minutes_ago=10)])
        ended = (run(90, 'a', status='completed', conclusion='failure', minutes_ago=1), [turn_job(minutes_ago=10)])
        self.assertEqual(Decide(tip='d', rerun=True)(working), 'wait')
        self.assertEqual(Decide(tip='d', rerun=True)(ended), 'run')


class GitHubTests(unittest.TestCase):
    def setUp(self):
        self.github = turn.GitHub('https://api.github.com', 'https://github.com', 'o/r', '')

    def test_active_runs_outside_the_recent_page_are_seen(self):
        recent = [run(id_, str(id_), 'completed') for id_ in range(101, 201)]
        first_active = [run(id_, str(id_), 'in_progress') for id_ in range(300, 400)]
        older = run(90, 'a', 'in_progress')

        def page(_path, page, status=None, **_filters):
            if status == 'in_progress':
                return {'total_count': 101, 'workflow_runs': first_active if page == 1 else [older]}
            if status is None:
                return {'total_count': 1001, 'workflow_runs': recent}
            return {'total_count': 0, 'workflow_runs': []}

        with mock.patch.object(self.github, 'page', side_effect=page):
            runs, more = self.github.runs(1, 'main')
        self.assertTrue(more)
        self.assertIn(older, runs)
        runs_and_jobs = [(item, [turn_job()] if item is older else []) for item in runs]
        self.assertEqual(Decide()(*runs_and_jobs), 'wait')

    def test_attempt_jobs_are_refreshed_until_the_attempt_finishes(self):
        first = dict(run(90, 'a', 'completed'), run_attempt=1)
        second = dict(run(90, 'a'), run_attempt=2)
        original_jobs = [turn_job()]
        rerun_jobs = [turn_job(status='in_progress')]
        finished_jobs = [turn_job(minutes_ago=1)]
        with mock.patch.object(self.github, 'pages', side_effect=[original_jobs, rerun_jobs, finished_jobs]) as pages:
            self.assertEqual(self.github.jobs(first), original_jobs)
            self.assertEqual(self.github.jobs(first), original_jobs)
            self.assertEqual(self.github.jobs(second), rerun_jobs)
            self.assertEqual(self.github.jobs(dict(second, status='completed')), finished_jobs)
            self.assertEqual(self.github.jobs(dict(second, status='completed')), finished_jobs)
        self.assertEqual(pages.call_args_list, [
            mock.call('actions/runs/90/attempts/1/jobs', 'jobs'),
            mock.call('actions/runs/90/attempts/2/jobs', 'jobs'),
            mock.call('actions/runs/90/attempts/2/jobs', 'jobs'),
        ])


class FailOpenTests(unittest.TestCase):
    SHA = 'c' * 40

    def main(self, **methods):
        with tempfile.TemporaryDirectory() as temp:
            output, summary = Path(temp, 'output'), Path(temp, 'summary')
            env = {'GITHUB_SHA': self.SHA, 'GITHUB_EVENT_NAME': 'push', 'GITHUB_REF_NAME': 'main', 'DEFAULT_BRANCH': 'main',
                   'GITHUB_RUN_ID': '100', 'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_REPOSITORY': 'o/r', 'INTERVAL_MINUTES': '30',
                   'GITHUB_OUTPUT': str(output), 'GITHUB_STEP_SUMMARY': str(summary)}
            with mock.patch.dict(os.environ, env), mock.patch.object(turn.time, 'sleep'), \
                    mock.patch.multiple(turn.GitHub, **methods), contextlib.redirect_stdout(io.StringIO()):
                turn.main()
            return dict(line.split('=', 1) for line in output.read_text().splitlines()), summary.read_text()

    @staticmethod
    def fails(status):
        def read(*_):
            raise turn.ApiError(status, 'unavailable')
        return read

    def test_unreadable_runs_run_the_ci_and_say_why(self):
        outputs, summary = self.main(tip=lambda *_: self.SHA, workflow_id=self.fails(403))
        self.assertEqual(outputs['run'], 'true')
        self.assertIn('actions: read', summary)

    def test_repeated_read_failures_run_the_ci(self):
        outputs, summary = self.main(tip=self.fails(0))
        self.assertEqual(outputs['run'], 'true')
        self.assertIn('failed', summary)


if __name__ == '__main__':
    unittest.main()
