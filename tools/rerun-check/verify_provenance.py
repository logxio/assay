#!/usr/bin/env python3
"""Compare a local tau2 result file with a leaderboard submission using stdlib only.

Scores use the exact mean of C(successes,k)/C(trials,k), in percent.
The process always returns zero. Read consistent and diagnostics for the audit result.
Dates without an offset are interpreted as UTC and explicitly labelled in the result.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
from fractions import Fraction
import gzip
import hashlib
import json
from math import comb, isfinite
import os
from pathlib import Path
import sys


def envelope():
    return dict(schema='provenance.v1', state='done', reason='complete', passed=True, runtime_healthy=True,
                consistent=False, diagnostics=[],
                status_semantics='passed describes command completion; consistent describes source agreement')


def load_json(path):
    raw = Path(path).read_bytes()
    payload = gzip.decompress(raw) if raw[:2] == b'\x1f\x8b' else raw
    return json.loads(payload), dict(path=str(path), bytes=len(raw),
                                   sha256=hashlib.sha256(raw).hexdigest())


def parse_date(value):
    parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def exact_pass(groups, k):
    """All k trials must succeed. This is pass^k, rather than pass@k."""
    if not groups or any(len(v) < k for v in groups.values()):
        return None
    return sum((Fraction(comb(sum(v), k), comb(len(v), k)) for v in groups.values()),
               Fraction()) * 100 / len(groups)


def verify(trajectory, submission, domain='airline', trials=None, expected_tasks=None,
           tolerance_pp='0.005', expected_task_ids=None):
    result = envelope()
    issues = result['diagnostics']

    def issue(code, **details):
        issues.append(dict(code=code, **details))

    tolerance = Fraction(str(tolerance_pp))
    if tolerance < 0:
        raise ValueError('tolerance_pp must be nonnegative')
    info = trajectory.get('info', {})
    agent = info.get('agent_info', {})
    methodology = submission.get('methodology', {})
    dates = {}
    for name, value in [('trajectory_timestamp', trajectory.get('timestamp')),
                        ('evaluation_date', methodology.get('evaluation_date')),
                        ('submission_date', submission.get('submission_date'))]:
        if not value:
            issue('missing_metadata', field=name)
            continue
        try:
            dates[name] = parse_date(value)
        except (ValueError, TypeError):
            issue('invalid_timestamp', field=name, value=value)
    result['dates'] = {k: v.isoformat() for k, v in dates.items()}
    result['naive_timestamp_timezone'] = 'UTC'
    stamp, evaluation, submitted = (dates.get(k) for k in
                                  ('trajectory_timestamp', 'evaluation_date', 'submission_date'))
    if stamp and evaluation:
        if stamp.date() != evaluation.date():
            issue('trajectory_evaluation_date_mismatch',
                  days=(evaluation.date() - stamp.date()).days,
                  explanation='Distinct generation and regrading dates require explicit run linkage')
        if stamp.date() > evaluation.date():
            issue('trajectory_after_evaluation')
    if evaluation and submitted and evaluation.date() > submitted.date():
        issue('evaluation_after_submission',
              explanation='A later rerun needs an updated submission or an explicit rerun record')

    configs = [('model_name', agent.get('llm'), submission.get('model_name')),
               ('user_simulator', info.get('user_info', {}).get('llm'), methodology.get('user_simulator'))]
    declared_args = dict(methodology.get('agent_llm_args', {}))
    declared_args.update(submission.get('agent_llm_args', {}))
    if 'reasoning_effort' in submission:
        declared_args['reasoning_effort'] = submission['reasoning_effort']
    for key, value in declared_args.items():
        configs.append(('agent_llm_args.' + key, agent.get('llm_args', {}).get(key), value))
    actual_domain = info.get('environment_info', {}).get('domain_name')
    if actual_domain is not None:
        configs.append(('domain', actual_domain, domain))
    result['configuration'] = []
    for field, actual, claimed in configs:
        if claimed is None and field == 'user_simulator':
            continue
        same = (str(actual).casefold() == str(claimed).casefold()
                if field in ('model_name', 'user_simulator') and actual is not None and claimed is not None
                else actual == claimed and actual is not None)
        result['configuration'].append(dict(field=field, trajectory=actual, submission=claimed, equal=same))
        if not same:
            issue('configuration_mismatch', field=field, trajectory=actual, submission=claimed)

    n_trials = trials if trials is not None else info.get('num_trials')
    if not isinstance(n_trials, int) or isinstance(n_trials, bool) or n_trials < 1:
        issue('invalid_trial_count', value=n_trials)
        n_trials = None
    if trials is not None and info.get('num_trials') not in (None, trials):
        issue('trial_count_metadata_mismatch', requested=trials, metadata=info.get('num_trials'))
    declared_trials = methodology.get('num_trials')
    if declared_trials is not None and declared_trials != n_trials:
        issue('trial_count_metadata_mismatch', submission=declared_trials, trajectory=n_trials)

    rows = trajectory.get('simulation_index', trajectory.get('simulations'))
    if not isinstance(rows, list) or not rows:
        issue('missing_episodes')
        return result
    groups = defaultdict(list)
    identities = Counter()
    episode_ids = Counter()
    valid_rows = 0
    for pos, row in enumerate(rows):
        task = row.get('task_id')
        trial = row.get('trial')
        reward = row.get('reward', row.get('reward_info', {}).get('reward'))
        if (task is None or not isinstance(trial, int) or isinstance(trial, bool)
                or not isinstance(reward, (int, float)) or not isfinite(reward) or not 0 <= reward <= 1):
            issue('invalid_episode', position=pos)
            continue
        task = str(task)
        identities[task, trial] += 1
        if row.get('id') is not None:
            episode_ids[str(row['id'])] += 1
        groups[task].append(reward == 1)
        valid_rows += 1
    duplicates = [[t, r, count] for (t, r), count in identities.items() if count > 1]
    if duplicates:
        issue('duplicate_task_trial', cells=duplicates)
    duplicate_ids = [key for key, count in episode_ids.items() if count > 1]
    if duplicate_ids:
        issue('duplicate_episode_id', ids=duplicate_ids)
    tasks = trajectory.get('tasks')
    task_ids = None
    if isinstance(tasks, list):
        task_ids = [str(t['id'] if isinstance(t, dict) else t) for t in tasks]
        if len(task_ids) != len(set(task_ids)):
            issue('duplicate_declared_task_id')
    if expected_task_ids is not None:
        task_ids = [str(t) for t in expected_task_ids]
    if task_ids is None and expected_tasks is None:
        issue('missing_task_universe', explanation='Provide declared tasks or expected_tasks to detect missing whole tasks')
    if task_ids is not None and set(task_ids) != set(groups):
        issue('task_universe_mismatch', missing=sorted(set(task_ids) - set(groups)),
              unexpected=sorted(set(groups) - set(task_ids)))
    n_tasks = expected_tasks if expected_tasks is not None else len(task_ids) if task_ids is not None else len(groups)
    if len(groups) != n_tasks:
        issue('task_count_mismatch', expected=n_tasks, observed=len(groups))
    if n_trials is not None:
        holes = {task: sorted(set(range(n_trials)) - {r for t, r in identities if t == task})
                 for task in groups}
        extras = [[t, r] for t, r in identities if r not in range(n_trials)]
        if any(holes.values()) or extras:
            issue('trial_grid_mismatch', missing={t: v for t, v in holes.items() if v}, unexpected=extras)
        if len(rows) != n_tasks * n_trials:
            issue('episode_count_mismatch', expected=n_tasks * n_trials, observed=len(rows))
    result['conservation'] = dict(tasks=len(groups), expected_tasks=n_tasks, episodes=len(rows),
                                  valid_episodes=valid_rows, trials=n_trials,
                                  per_task_trials=dict(Counter(map(len, groups.values()))))
    if 'simulation_index' in trajectory and 'simulations' in trajectory:
        full = trajectory['simulations']
        full_rows = list(full.values()) if isinstance(full, dict) else full
        def signature(row):
            return (str(row.get('task_id')), row.get('trial'),
                    row.get('reward', row.get('reward_info', {}).get('reward')))
        if Counter(map(signature, full_rows)) != Counter(map(signature, rows)):
            issue('index_full_trajectory_mismatch')
    scores = submission.get('results', {}).get(domain, {})
    result['metrics'] = []
    conservation_codes = {'invalid_episode', 'duplicate_task_trial', 'duplicate_episode_id',
                          'task_universe_mismatch', 'task_count_mismatch', 'trial_grid_mismatch',
                          'episode_count_mismatch', 'missing_task_universe', 'invalid_trial_count',
                          'duplicate_declared_task_id', 'index_full_trajectory_mismatch'}
    result['scores_complete'] = not any(d['code'] in conservation_codes for d in issues)
    for k in range(1, 5):
        value = exact_pass(groups, k)
        claimed = scores.get(f'pass_{k}')
        if value is None:
            issue('insufficient_trials', k=k)
            continue
        metric = dict(k=k, recomputed_percent=float(value), exact_percent=str(value), reported_percent=claimed)
        try:
            reported = Fraction(str(claimed))
            if not 0 <= reported <= 100:
                raise ValueError('score outside percent range')
            delta = value - reported
            metric.update(error_pp=float(delta), exact_error_pp=str(delta),
                          within_tolerance=abs(delta) <= tolerance)
            if abs(delta) > tolerance:
                issue('pass_metric_mismatch', k=k, error_pp=float(delta))
        except (ValueError, ZeroDivisionError):
            issue('invalid_reported_metric', k=k, value=claimed)
        result['metrics'].append(metric)
    result['tolerance_pp'] = float(tolerance)
    result['consistent'] = not issues
    return result


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def main(argv=None):
    result = envelope()
    try:
        parser = Parser(description=__doc__)
        parser.add_argument('trajectory')
        parser.add_argument('submission')
        parser.add_argument('--domain', default='airline')
        parser.add_argument('--trials', type=int)
        parser.add_argument('--expected-tasks', type=int)
        parser.add_argument('--tolerance-pp', default='0.005')
        args = parser.parse_args(argv)
        trajectory, t_source = load_json(args.trajectory)
        submission, s_source = load_json(args.submission)
        result = verify(trajectory, submission, args.domain, args.trials,
                        args.expected_tasks, args.tolerance_pp)
        result['sources'] = dict(trajectory=t_source, submission=s_source)
    except SystemExit as exc:
        if exc.code:
            result['diagnostics'].append(dict(code='argument_error', message=str(exc)))
        else:
            return 0
    except BaseException as exc:
        result['diagnostics'].append(dict(code='input_error', type=type(exc).__name__, message=str(exc)))
    try:
        print(json.dumps(result, ensure_ascii=True, allow_nan=False, indent=2), flush=True)
    except (BrokenPipeError, OSError):
        sys.stdout = open(os.devnull, 'w')
    return 0


if __name__ == '__main__':
    try:
        main()
    finally:
        sys.exit(0)
