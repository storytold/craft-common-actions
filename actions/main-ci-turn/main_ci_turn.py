#!/usr/bin/env python3
"""Decides when a push's main CI run does its work: now, after waiting, or not at all (superseded).

One run per workflow does real work at a time. When it ends, the run whose turn job holds the
concurrency group starts, at least INTERVAL_MINUTES after the previous start. A turn job that has
started is never cancelled; a newer push only replaces an older turn job that is still queued. This
script ends, as superseded, only an older run whose turn job starts after a newer run's work started.

A run's state is read from its jobs: a `main CI turn` job still running means the run is waiting
(so waiting runs never block each other), and one whose `Start main CI` step ran means the run's
work started at that job's end. A failed or timed-out turn job counts as started, since its
callers then run (they fail open). A run gives up the turn once its `gate (<os>)` jobs have
concluded and only `cache warm` legs still run, and a run whose jobs all ended more than
STALE_MINUTES ago counts as ended even while GitHub still reports it as in progress.
"""
import datetime as dt
import json
import math
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

TURN_JOB = 'main CI turn'
START_STEP = 'Start main CI'
GATE_JOB = 'gate'
WARM_JOB = 'cache warm'
# Jobs whose start or result shows a run's CI work began; preliminary jobs (cache clears, leg
# selection, cache warm) do not.
WORK_JOBS = ('build', 'lint', 'test', GATE_JOB)
# GitHub can leave a run `in_progress` after its last job ended (one job that concluded `cancelled` is enough). Once
# every listed job has been complete for this many minutes, the run no longer holds the turn.
STALE_MINUTES = 15
# A run or superseded decision is confirmed once after this many seconds, so a push that lands while
# two runs decide is seen before either starts, and a turn job the concurrency group just cancelled
# shows as cancelled.
SETTLE_SECONDS = 20
RETRIES = 3
PAGE_SIZE = 100
RUN_SEARCH_LIMIT = 1000  # GitHub caps filtered workflow-run searches.
ACTIVE_STATUSES = ('in_progress', 'queued', 'waiting', 'pending', 'requested')


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(f'HTTP {status}: {message}' if status else message)
        self.status = status


def parse_time(text):
    return dt.datetime.fromisoformat(text.replace('Z', '+00:00')) if text else None


def short(sha):
    return (sha or '')[:7]


def hhmm(when):
    return when.strftime('%H:%M UTC')


def is_turn_job(name):
    return name == TURN_JOB or name.endswith(' / ' + TURN_JOB)


def attempt_key(run):
    return run['id'], run.get('run_attempt', 1)


def own_name(name):
    return name.rsplit(' / ', 1)[-1]


def is_gate_job(name):
    return own_name(name).startswith(GATE_JOB + ' (')


def is_work_job(name):
    return own_name(name).split(' ', 1)[0] in WORK_JOBS


def is_warm_job(name):
    return own_name(name).startswith(WARM_JOB + ' ')


def gate_concluded(jobs):
    """True when the run has `gate (<os>)` jobs, every one of them has completed, and every job
    that has not completed is a `cache warm` leg."""
    gates = [j for j in jobs if is_gate_job(j.get('name', ''))]
    return bool(gates) and all(
        j.get('status') == 'completed' or is_warm_job(j.get('name', '')) for j in jobs)


def stale(jobs, now):
    """True when the run lists jobs, all of them have completed, and the last one ended more than
    STALE_MINUTES before `now`."""
    if not jobs or any(j.get('status') != 'completed' for j in jobs):
        return False
    ends = [parse_time(j.get('completed_at')) for j in jobs]
    return all(ends) and now - max(ends) > dt.timedelta(minutes=STALE_MINUTES)


def tested_without_turn(jobs):
    """True when the run has no turn job and one of its build, lint, test or gate jobs ended with a
    result other than `cancelled` or `skipped`: the run tested its commit, although no turn job
    records when. A finished preliminary job is not evidence."""
    if any(is_turn_job(j.get('name', '')) and j.get('conclusion') != 'skipped' for j in jobs):
        return False
    return any(j.get('status') == 'completed' and j.get('conclusion') not in (None, 'cancelled', 'skipped')
               and is_work_job(j.get('name', '')) for j in jobs)


def classify(run, jobs, now=None):
    """(state, start): state is `running` (its work started and the run has not ended), `waiting`
    (a turn job is still deciding), `idle` (no job yet), `ended` (every turn ended without starting
    the work: superseded or cancelled) or `done`; start is when its work started, or None. A run
    whose gate has concluded, with only `cache warm` legs left, is `done`, and so is a run that is
    not completed although every job in it ended more than STALE_MINUTES before `now`."""
    turns = [j for j in jobs if is_turn_job(j.get('name', '')) and j.get('conclusion') != 'skipped']
    pending, start = False, None
    for job in turns:
        if job.get('status') != 'completed':
            pending = True
            continue
        conclusion = job.get('conclusion')
        started = conclusion in ('failure', 'timed_out') or (
            conclusion == 'success'
            and any(s.get('name') == START_STEP and s.get('conclusion') == 'success' for s in job.get('steps') or []))
        when = parse_time(job.get('completed_at'))
        if started and when and (start is None or when > start):
            start = when
    if run.get('status') == 'completed' or (now is not None and stale(jobs, now)):
        return 'done', start
    if start and gate_concluded(jobs):
        return 'done', start
    if start:
        return 'running', start
    if pending:
        return 'waiting', None
    if turns:
        return 'ended', None
    # No turn job: a run from before the turn existed, or with a turn of interval 0, is working once a
    # build, lint, test or gate job has started. A run with no jobs yet, only queued ones, or only
    # preliminary ones has not reached its turn (the jobs API can list those before the turn job).
    return ('running' if any(is_work_job(j.get('name', '')) and j.get('status') not in ('queued', 'waiting', 'pending', 'requested')
                             for j in jobs) else 'idle'), None


def decide(own, tip, runs, jobs_of, now, interval, rerun, branch):
    """('run' | 'wait' | 'superseded', reason). `own` is this run (id, head_sha), `runs` the
    workflow's push runs on the default branch, newest first, `jobs_of(run)` a run's latest jobs.
    A re-run (`rerun`) tests its commit even if it is no longer the tip, and keeps no interval. A run
    whose commit is no longer the tip is superseded only by a newer run whose work has started; a
    newer run that is still queued or waiting for its turn never ends it."""
    others = [r for r in runs if r['id'] != own['id']]
    behind = ''
    if not rerun and tip != own['head_sha']:
        for run in sorted((r for r in others if r['id'] > own['id']), key=lambda r: -r['id']):
            jobs = jobs_of(run)
            _, start = classify(run, jobs, now)
            # Only evidence that the newer run's work started ends this one: its turn ran `Start main CI`,
            # or (no turn job) one of its jobs has a result. Queued or preliminary jobs never do.
            if start or tested_without_turn(jobs):
                return 'superseded', (f'{short(own["head_sha"])} is no longer the tip of {branch} (the tip is '
                                      f'{short(tip)}), and run {run["id"]} tests a newer commit')
        behind = f'; the tip {short(tip)} has no run of this workflow that will test it, so this run tests {short(own["head_sha"])}'
    if not rerun:
        for run in sorted(others, key=lambda r: r['id']):
            if run['id'] > own['id'] or run['head_sha'] != own['head_sha']:
                continue
            jobs = jobs_of(run)
            state, start = classify(run, jobs, now)
            if state in ('running', 'waiting') or ((start or tested_without_turn(jobs)) and run.get('conclusion') != 'cancelled'):
                return 'superseded', f'run {run["id"]} already tests {short(own["head_sha"])}'
    for run in sorted((r for r in others if r.get('status') != 'completed'), key=lambda r: r['id']):
        state, _ = classify(run, jobs_of(run), now)
        if state == 'running':
            return 'wait', f'waiting for run {run["id"]} ({short(run["head_sha"])}) to finish'
    if rerun or interval <= 0:
        return 'run', 'no other main CI run is running' + behind
    since = now - dt.timedelta(minutes=interval)
    last = None
    for run in others:
        updated = parse_time(run.get('updated_at'))
        if updated and updated < since:
            continue
        _, start = classify(run, jobs_of(run), now)
        if start and (last is None or start > last):
            last = start
    if last and now < last + dt.timedelta(minutes=interval):
        return 'wait', (f'the last main CI run started at {hhmm(last)}; the next may start at '
                        f'{hhmm(last + dt.timedelta(minutes=interval))} ({interval:g} min apart)')
    return 'run', 'no other main CI run is running' + (f'; the last started at {hhmm(last)}' if last else '') + behind


class GitHub:
    def __init__(self, api, server, repo, token):
        self.api, self.server, self.repo, self.token = api.rstrip('/'), server.rstrip('/'), repo, token
        self.final = {}

    def get(self, path, accept='application/vnd.github+json'):
        request = urllib.request.Request(f'{self.api}/repos/{self.repo}/{path}', headers={
            'Accept': accept, 'Authorization': f'Bearer {self.token}', 'X-GitHub-Api-Version': '2022-11-28',
            'User-Agent': 'main-ci-turn'})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                body = response.read().decode()
        except urllib.error.HTTPError as error:
            try:
                message = json.loads(error.read().decode()).get('message', '')
            except (ValueError, OSError):
                message = error.reason
            raise ApiError(error.code, message) from None
        except (urllib.error.URLError, OSError) as error:
            raise ApiError(0, str(error)) from None
        return body if accept != 'application/vnd.github+json' else json.loads(body)

    def tip(self, branch):
        # A public repository's tip reads over git without touching the API rate limit.
        try:
            out = subprocess.run(['git', 'ls-remote', '--exit-code', f'{self.server}/{self.repo}.git', f'refs/heads/{branch}'],
                                 capture_output=True, text=True, timeout=60,
                                 env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})
            if out.returncode == 0 and out.stdout.split():
                return out.stdout.split()[0]
        except (OSError, subprocess.TimeoutExpired):
            pass
        return self.get(f'commits/{urllib.parse.quote(branch, safe="")}', accept='application/vnd.github.sha').strip()

    def workflow_id(self, run_id):
        return self.get(f'actions/runs/{run_id}')['workflow_id']

    def page(self, path, page, **filters):
        query = urllib.parse.urlencode(dict(filters, per_page=PAGE_SIZE, page=page))
        return self.get(f'{path}?{query}')

    def pages(self, path, key, page=1, limit=None, **filters):
        while True:
            data = self.page(path, page, **filters)
            items = data[key]
            yield from items
            total = min(limit, data['total_count']) if limit is not None else data['total_count']
            if len(items) < PAGE_SIZE or page * PAGE_SIZE >= total:
                return
            page += 1

    def runs(self, workflow_id, branch, *, history=False):
        path = f'actions/workflows/{workflow_id}/runs'
        filters = {'branch': branch, 'event': 'push', 'exclude_pull_requests': 'true'}
        data = self.page(path, 1, **filters)
        runs = {run['id']: run for run in data['workflow_runs']}
        if data['total_count'] > PAGE_SIZE:
            if history:
                for run in self.pages(path, 'workflow_runs', page=2, limit=RUN_SEARCH_LIMIT, **filters):
                    runs.setdefault(run['id'], run)
            # Filter separately so even a long-running job beyond the search window is visible.
            for status in ACTIVE_STATUSES:
                for run in self.pages(path, 'workflow_runs', limit=RUN_SEARCH_LIMIT, status=status, **filters):
                    runs[run['id']] = run
        return list(runs.values()), data['total_count'] > PAGE_SIZE

    def jobs(self, run):
        """Read the specified attempt and cache its jobs once it completes."""
        run_id, attempt = key = attempt_key(run)
        if key in self.final:
            return self.final[key]
        jobs = list(self.pages(f'actions/runs/{run_id}/attempts/{attempt}/jobs', 'jobs'))
        if run.get('status') == 'completed':
            self.final[key] = jobs
        return jobs


def write(name, text):
    path = os.environ.get(name)
    if path:
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write(text + '\n')


def finish(decision, reason, sha):
    run = decision != 'superseded'
    reason = ' '.join(reason.split())
    write('GITHUB_OUTPUT', f'run={"true" if run else "false"}')
    write('GITHUB_OUTPUT', f'decision={"run" if run else "superseded"}')
    write('GITHUB_OUTPUT', f'reason={reason}')
    if run:
        line = f'Main CI runs for {short(sha)}: {reason}.'
        print(line)
    else:
        line = f'Superseded: this run tests nothing; the jobs that wait for this turn are skipped. {reason}.'
        print('::notice title=Main CI superseded::' + line.replace('%', '%25'))
    write('GITHUB_STEP_SUMMARY', line)
    return 0


def number(name, default, lowest=0):
    try:
        value = float(os.environ.get(name) or default)
        if not math.isfinite(value):
            raise ValueError
        return max(lowest, value)
    except ValueError:
        print(f'::warning::{name}={os.environ.get(name)!r} is not a number; using {default}')
        return max(lowest, default)


def main():
    env = os.environ
    sha = env['GITHUB_SHA']
    branch = env.get('DEFAULT_BRANCH') or env.get('GITHUB_REF_NAME', '')
    interval = number('INTERVAL_MINUTES', 30)
    if env.get('GITHUB_EVENT_NAME') != 'push' or env.get('GITHUB_REF_NAME') != branch or interval <= 0:
        return finish('run', 'the turn applies only to pushes to the default branch with an interval above 0', sha)
    wait = dt.timedelta(minutes=number('WAIT_MINUTES', 300))
    poll = number('POLL_SECONDS', 60, lowest=60)
    rerun = number('GITHUB_RUN_ATTEMPT', 1) > 1
    own = {'id': int(env['GITHUB_RUN_ID']), 'head_sha': sha}
    github = GitHub(env.get('GITHUB_API_URL', 'https://api.github.com'), env.get('GITHUB_SERVER_URL', 'https://github.com'),
                    env['GITHUB_REPOSITORY'], env.get('TOKEN', ''))
    began = dt.datetime.now(dt.timezone.utc)
    workflow, confirming, failures, said = None, None, 0, None
    while True:
        now = dt.datetime.now(dt.timezone.utc)
        read = {}

        def jobs_of(run):
            key = attempt_key(run)
            if key not in read:
                read[key] = github.jobs(run)
            return read[key]

        try:
            tip = github.tip(branch)
            workflow = workflow or github.workflow_id(own['id'])
            runs, more = github.runs(workflow, branch)
            decision, reason = decide(own, tip, runs, jobs_of, now, interval, rerun, branch)
            if decision == 'run' and more and not rerun:
                runs, _ = github.runs(workflow, branch, history=True)
                decision, reason = decide(own, tip, runs, jobs_of, now, interval, rerun, branch)
            failures = 0
        except ApiError as error:
            if error.status in (403, 404):
                return finish('run', f'could not read this workflow\'s runs ({error}), so it runs without waiting; '
                                     'a private repository\'s caller must grant `actions: read`', sha)
            failures += 1
            if failures >= RETRIES:
                return finish('run', f'GitHub API reads failed {failures} times ({error}), so it runs without waiting', sha)
            print(f'::warning::GitHub API read failed ({error}); trying again')
            time.sleep(SETTLE_SECONDS)
            continue
        if decision in ('run', 'superseded'):
            if confirming == decision:
                waited = int((now - began).total_seconds() // 60)
                return finish(decision, reason + (f' (waited {waited} min)' if waited and decision == 'run' else ''), sha)
            confirming = decision
            time.sleep(SETTLE_SECONDS)
            continue
        confirming = None
        if now - began >= wait:
            return finish('run', f'waited {int(wait.total_seconds() // 60)} min ({reason}), so it runs anyway', sha)
        if reason != said:
            print(reason)
            said = reason
        time.sleep(poll)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as error:  # noqa: BLE001 - any failure runs the CI rather than skip it
        sys.exit(finish('run', f'the turn check failed ({type(error).__name__}: {error}), so it runs without waiting',
                        os.environ.get('GITHUB_SHA', '')))
