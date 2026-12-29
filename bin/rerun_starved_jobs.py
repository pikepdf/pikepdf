#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Rerun CI jobs that GitHub cancelled because no runner was available.

When GitHub is short of macOS runners, it cancels a job that has waited too
long for one, and the run counts as failed. This reruns such jobs, up to a
limit. It leaves alone runs that someone cancelled, runs with a real failure,
and runs for a commit that is no longer the latest of its branch.

Needs the gh command, and a token that may write to Actions.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from datetime import UTC, datetime, timedelta
from typing import Any

MAX_ATTEMPTS = 8
MAX_AGE = timedelta(days=1)
STARVED_MESSAGE = 'was not acquired by Runner'


class GitHub:
    """The parts of the GitHub API that we need, for one repository."""

    def __init__(self, repo: str):
        """Use the repository with this owner/name."""
        self._base = f'repos/{repo}'

    def _call(self, method: str, path: str, params: dict[str, Any]) -> str:
        fields = [arg for k, v in params.items() for arg in ('-f', f'{k}={v}')]
        return subprocess.run(
            ['gh', 'api', '-X', method, f'{self._base}/{path}', *fields],
            check=True,
            stdout=subprocess.PIPE,
            text=True,
        ).stdout

    def get(self, path: str, **params: Any) -> Any:
        """Return the decoded response to a GET request."""
        return json.loads(self._call('GET', path, params))

    def post(self, path: str) -> None:
        """Send a POST request without parameters."""
        self._call('POST', path, {})


def is_starved(github: GitHub, job: dict[str, Any]) -> bool:
    """Whether the job was cancelled because it never got a runner."""
    if job['conclusion'] != 'cancelled':
        return False
    annotations = github.get(f'check-runs/{job["id"]}/annotations')
    return any(STARVED_MESSAGE in a['message'] for a in annotations)


def is_current(github: GitHub, run: dict[str, Any]) -> bool:
    """Whether the run is for the latest commit of its branch or open PR."""
    branch, sha = run['head_branch'], run['head_sha']
    if run['event'] == 'pull_request':
        if run['head_repository'] is None:  # the fork was deleted
            return False
        owner = run['head_repository']['owner']['login']
        pulls = github.get('pulls', state='open', head=f'{owner}:{branch}')
        return any(pull['head']['sha'] == sha for pull in pulls)
    commits = github.get('commits', sha=branch, per_page=1)
    return bool(commits[0]['sha'] == sha)


def should_rerun(github: GitHub, run: dict[str, Any]) -> bool:
    """Whether a lack of runners is all that went wrong with the run."""
    if run['status'] != 'completed' or run['conclusion'] in ('success', 'skipped'):
        return False
    if run['run_attempt'] >= MAX_ATTEMPTS:
        return False
    jobs = github.get(f'actions/runs/{run["id"]}/jobs', per_page=100)['jobs']
    failed = [job for job in jobs if job['conclusion'] not in ('success', 'skipped')]
    return (
        bool(failed)
        and all(is_starved(github, job) for job in failed)
        and is_current(github, run)
    )


def find_starved(github: GitHub, workflow: str) -> list[dict[str, Any]]:
    """Return the workflow's recent runs that should be rerun."""
    since = (datetime.now(UTC) - MAX_AGE).strftime('%Y-%m-%dT%H:%M:%SZ')
    runs = github.get(
        f'actions/workflows/{workflow}/runs', created=f'>={since}', per_page=100
    )['workflow_runs']
    return [run for run in runs if should_rerun(github, run)]


def rerun_starved(
    github: GitHub, workflow: str, *, delay: float = 0, dry_run: bool = False
) -> None:
    """Rerun the starved jobs of the workflow's recent runs.

    If there are any, first wait for delay seconds, then look again, since the
    runs may have been restarted or become outdated in the meantime.
    """
    runs = find_starved(github, workflow)
    if runs and delay:
        print(f'Found {len(runs)} to rerun; waiting {delay:g} seconds', flush=True)
        time.sleep(delay)
        runs = find_starved(github, workflow)
    for run in runs:
        action = 'Would rerun' if dry_run else 'Rerunning'
        print(f'{action} attempt {run["run_attempt"]} of {run["html_url"]}')
        if not dry_run:
            github.post(f'actions/runs/{run["id"]}/rerun-failed-jobs')


def main() -> None:
    """Run the command line interface."""
    parser = argparse.ArgumentParser(description=__doc__.partition('\n')[0])
    parser.add_argument('repo', help='for example pikepdf/pikepdf')
    parser.add_argument('workflow', help='file name, for example build.yml')
    parser.add_argument(
        '--delay', type=float, default=0, help='seconds to wait before rerunning'
    )
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    rerun_starved(
        GitHub(args.repo), args.workflow, delay=args.delay, dry_run=args.dry_run
    )


if __name__ == '__main__':
    main()
