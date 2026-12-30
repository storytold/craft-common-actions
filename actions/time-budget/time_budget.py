#!/usr/bin/env python3
"""Warns, or fails, when the running job has used more than a share of its time limit.

The job's start comes from GitHub's jobs API, and the time now from the `Date` header of the same
answer, so a self-hosted runner's clock does not matter. When GitHub cannot be read the script
warns and passes: the job itself has not done anything wrong.
"""
import datetime as dt
import email.utils
import http.client
import json
import os
import re
import sys
import time
import urllib.request

ATTEMPTS = 3
RETRY_SECONDS = 2
REQUEST_SECONDS = 5


def number(name, text):
    """`text` as a number above 0: up to 6 digits, with an optional fraction."""
    text = text.strip()
    if not re.fullmatch(r'[0-9]{1,6}(\.[0-9]+)?', text) or float(text) <= 0:
        raise ValueError(f'{name} must be a number above 0 and below 1000000, not {text[:40]!r}')
    return float(text)


def read_inputs(env):
    """(limit in minutes, share in percent, whether to fail)"""
    limit = number('limit-minutes', env.get('LIMIT_MINUTES', ''))
    percent = number('percent', env.get('PERCENT', ''))
    if percent >= 100:
        raise ValueError(f'percent must be below 100, not {percent:g}: a job never passes its whole limit')
    fail = env.get('FAIL', '').strip()
    if fail not in ('true', 'false'):
        raise ValueError(f"fail must be 'true' or 'false', not {fail!r}")
    return limit, percent, fail == 'true'


def elapsed_minutes(env):
    """Minutes since GitHub started this job."""
    request = urllib.request.Request(
        f"{env['GITHUB_API_URL']}/repos/{env['GITHUB_REPOSITORY']}/actions/jobs/{env['JOB_ID']}",
        headers={'Accept': 'application/vnd.github+json', 'Authorization': f"Bearer {env['TOKEN']}",
                 'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'time-budget'})
    with urllib.request.urlopen(request, timeout=REQUEST_SECONDS) as response:
        now = email.utils.parsedate_to_datetime(response.headers['Date'])
        started = json.load(response)['started_at']
    return (now - dt.datetime.fromisoformat(started.replace('Z', '+00:00'))).total_seconds() / 60


def read_elapsed(env):
    """The job's minutes, or None after a warning when they cannot be read."""
    if not env.get('JOB_ID'):
        print("::warning title=Time budget::The job's time was not checked, because the runner does not "
              'give job.check_run_id')
        return None
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return elapsed_minutes(env)
        # HTTP and connection errors are OSErrors; the others are an answer without the fields.
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError) as error:
            if attempt == ATTEMPTS:
                print('::warning title=Time budget::The job\'s time was not checked, because its start '
                      f'could not be read from GitHub ({type(error).__name__}: {" ".join(str(error).split())})')
                return None
        time.sleep(RETRY_SECONDS)


def main(env):
    """The exit code: 1 for an invalid input, or for a job over its share when `fail` is set. 0 for
    every other result, also when the job's time could not be read."""
    try:
        limit, percent, fail = read_inputs(env)
    except ValueError as error:
        print(f'::error title=Time budget::{error}')
        return 1
    elapsed = read_elapsed(env)
    if elapsed is None:
        return 0
    with open(env['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
        output.write(f'minutes={elapsed:.1f}\n')
    used =f'This job has run for {elapsed:.1f} of its {limit:g} minutes ({100 * elapsed / limit:.0f}%)'
    if elapsed <= limit * percent / 100:
        print(f'{used}, within {percent:g}% of the limit')
        return 0
    print(f"::{'error' if fail else 'warning'} title=Time budget::{used}, which is over {percent:g}% of the limit. "
          'Split the job or make it faster before it reaches the limit')
    return 1 if fail else 0


if __name__ == '__main__':
    sys.exit(main(os.environ))
