# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: CC0-1.0

"""Tests for bin/rerun_starved_jobs.py, using a fake GitHub API."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).parent.parent / "bin" / "rerun_starved_jobs.py"

if not SCRIPT_PATH.exists():
    pytest.skip("bin/rerun_starved_jobs.py not available", allow_module_level=True)


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "rerun_starved_jobs_under_test", SCRIPT_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


script = _load_script()

STARVED = (
    'The job was not acquired by Runner of type hosted even after multiple attempts'
)
CANCELED = 'The run was canceled by @someone.'
SUPERSEDED = 'Canceling since a higher priority waiting request exists'


class FakeGitHub:
    """One run with a macOS job and a Linux job."""

    def __init__(self, *, message=STARVED, linux='success', event='push', **run):
        self.run = {
            'id': 1,
            'event': event,
            'head_branch': 'main',
            'head_sha': 'abc',
            'head_repository': {
                'full_name': 'someone/pikepdf',
                'owner': {'login': 'someone'},
            },
            'run_attempt': 1,
            'status': 'completed',
            'conclusion': 'failure',
            'html_url': 'https://example.com/1',
        } | run
        self.jobs = [
            {'id': 10, 'name': 'macos-15', 'conclusion': 'cancelled'},
            {'id': 11, 'name': 'linux', 'conclusion': linux},
            {'id': 12, 'name': 'stage', 'conclusion': 'skipped'},
        ]
        self.message = message
        self.branch_head = 'abc'
        self.pulls = [{'head': {'sha': 'abc'}}]
        self.posts = []

    def get(self, path, **params):
        if path == 'actions/workflows/build.yml/runs':
            return {'workflow_runs': [self.run]}
        if path == 'actions/runs/1/jobs':
            return {'jobs': self.jobs}
        if path == 'check-runs/10/annotations':
            return [
                {'annotation_level': 'notice', 'message': 'Due to capacity...'},
                {'annotation_level': 'failure', 'message': self.message},
            ]
        if path == 'check-runs/11/annotations':
            return [{'annotation_level': 'failure', 'message': 'exit code 1'}]
        if path == 'commits':
            assert params['sha'] == self.run['head_branch']
            return [{'sha': self.branch_head}]
        if path == 'pulls':
            assert params['head'] == f"someone:{self.run['head_branch']}"
            return self.pulls
        raise AssertionError(path)

    def post(self, path):
        self.posts.append(path)


RERUN = ['actions/runs/1/rerun-failed-jobs']


@pytest.mark.parametrize('event', ['push', 'pull_request'])
def test_starved_run_is_rerun(event):
    github = FakeGitHub(event=event)
    script.rerun_starved(github, 'build.yml')
    assert github.posts == RERUN


@pytest.mark.parametrize('message', [CANCELED, SUPERSEDED])
def test_deliberately_cancelled_run_is_left_alone(message):
    github = FakeGitHub(message=message)
    script.rerun_starved(github, 'build.yml')
    assert github.posts == []


def test_real_failure_is_left_alone():
    github = FakeGitHub(linux='failure')
    script.rerun_starved(github, 'build.yml')
    assert github.posts == []


@pytest.mark.parametrize(
    'run',
    [
        {'status': 'in_progress', 'conclusion': None},
        {'conclusion': 'success'},
        {'run_attempt': script.MAX_ATTEMPTS},
    ],
    ids=['running', 'passed', 'too many attempts'],
)
def test_run_not_eligible(run):
    github = FakeGitHub(**run)
    script.rerun_starved(github, 'build.yml')
    assert github.posts == []


def test_outdated_push_is_left_alone():
    github = FakeGitHub()
    github.branch_head = 'def'
    script.rerun_starved(github, 'build.yml')
    assert github.posts == []


@pytest.mark.parametrize('pulls', [[], [{'head': {'sha': 'def'}}]])
def test_closed_or_outdated_pull_request_is_left_alone(pulls):
    github = FakeGitHub(event='pull_request')
    github.pulls = pulls
    script.rerun_starved(github, 'build.yml')
    assert github.posts == []


def test_dry_run_changes_nothing(capsys):
    github = FakeGitHub()
    script.rerun_starved(github, 'build.yml', dry_run=True)
    assert github.posts == []
    assert 'https://example.com/1' in capsys.readouterr().out


def test_delay_waits_before_rerun(monkeypatch):
    github = FakeGitHub()
    slept = []

    def sleep(seconds):
        assert github.posts == []
        slept.append(seconds)

    monkeypatch.setattr(script.time, 'sleep', sleep)
    script.rerun_starved(github, 'build.yml', delay=1800)
    assert slept == [1800]
    assert github.posts == RERUN


def test_no_delay_when_nothing_to_rerun(monkeypatch):
    def sleep(seconds):
        raise AssertionError('should not wait')

    monkeypatch.setattr(script.time, 'sleep', sleep)
    github = FakeGitHub(linux='failure')
    script.rerun_starved(github, 'build.yml', delay=1800)
    assert github.posts == []


def test_run_restarted_during_delay_is_left_alone(monkeypatch):
    github = FakeGitHub()

    def sleep(seconds):
        github.run |= {'status': 'in_progress', 'conclusion': None}

    monkeypatch.setattr(script.time, 'sleep', sleep)
    script.rerun_starved(github, 'build.yml', delay=1800)
    assert github.posts == []
