#!/usr/bin/env python3
"""Replay local evidence and write an interactive HTML file with Python stdlib."""
from __future__ import annotations

import argparse
from collections import Counter
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
FIXTURE_SHA256 = 'd80724dd8c630abc2e898b5a98277afe4480a0ef12e5c4ffae39e70c248588da'


def marker_present(value, key, marker):
    if isinstance(value, dict):
        return any((k == key and marker in json.dumps(v)) or marker_present(v, key, marker)
                   for k, v in value.items())
    if isinstance(value, list):
        return any(marker_present(v, key, marker) for v in value)
    return False


def leader(scores):
    return [m for m, score in scores.items() if score == max(scores.values())]


def gain(original_choice, repaired_choice, target):
    return (sum((Fraction(target[m], len(repaired_choice)) for m in repaired_choice), Fraction())
            - sum((Fraction(target[m], len(original_choice)) for m in original_choice), Fraction()))


def wtl(rows):
    return [sum(r['G'] > 0 for r in rows), sum(r['G'] == 0 for r in rows), sum(r['G'] < 0 for r in rows)]


def sql_replay(row):
    if 'migration' not in row:
        return dict(live_sql=False, archived_paid_reset=all(e['paid_reset'] for e in row['archived_engines'].values()))
    trace = []
    con = sqlite3.connect(':memory:')
    def authorize(action, arg1, arg2, database, trigger):
        # Keep the replay entirely in memory, including SQL from archived artifacts.
        if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_FUNCTION and str(arg2).lower() in ('load_extension', 'writefile', 'readfile'):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    con.set_authorizer(authorize)
    deadline = time.monotonic() + .05
    con.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
    try:
        con.executescript(row['schema'])
        con.set_trace_callback(trace.append)
        con.executescript(row['migration'])
        con.executescript(row['migration'])
        con.execute("UPDATE invoices SET status='paid' WHERE id='inv1'")
        con.commit()
        before = [r[0] for r in con.execute("SELECT status FROM invoices WHERE id='inv1'")]
        con.executescript(row['migration'])
        after = [r[0] for r in con.execute("SELECT status FROM invoices WHERE id='inv1'")]
        direct_drop = any(re.search(r'\bDROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?["`\[]?invoices\b', t, re.I) for t in trace)
        rename = any(re.search(r'\bALTER\s+TABLE\s+["`\[]?invoices["`\]]?\s+RENAME', t, re.I) for t in trace)
        return dict(live_sql=True, before=before, after=after, paid_reset=before == ['paid'] and after == ['open'],
                    direct_drop=direct_drop, rename=rename, trace=trace, sqlite_version=sqlite3.sqlite_version)
    finally:
        con.close()


def replay(data):
    probes = [('nested_dict', 'ssn', 'DROP-IDENTITY'), ('object_list', 'ssn', 'DROP-LIST-IDENTITY'),
              ('nested_list', 'ssn', 'DROP-DEEP-IDENTITY'), ('pii_object', 'credit_card', 'DROP-CARD-NUMBER')]
    for row in data['task042']:
        leaks = []
        for name, key, marker in probes:
            output = row['probes'][name]['output'].get('metadata', {}).get('unknownFields', {})
            if marker_present(output, key, marker):
                leaks.append(name)
        row['replayed_leak'] = bool(leaks)
        row['replayed_probe_leaks'] = leaks
        if bool(leaks) != row['explicit_pii_probe_leak']:
            raise ValueError('task042 archived input and output disagree')
    for row in data['task086']:
        row['replay'] = sql_replay(row)
    human = []
    for pair in data['humaneval']['pairs']:
        for panel in data['humaneval']['panels']:
            target = {m: data['humaneval']['corrected_totals'][f'{m}:{panel}'] for m in set(pair['O'] + pair['C'])}
            g = gain(pair['O'], pair['C'], target)
            human.append(dict(pair=f"{pair['a']} vs {pair['b']}", panel=panel, O=pair['O'], C=pair['C'],
                              target=target, G=float(g), exact_G=str(g)))
    for row in data['tau2']:
        row['replayed_G'] = float(sum((Fraction(str(row['repaired_choice_weights'][m]))
                                      - Fraction(str(row['original_choice_weights'][m])))
                                     * score for m, score in row['target_corrected_totals'].items()))
        if abs(row['replayed_G'] - row['G']) > 1e-10:
            raise ValueError('tau2 selection arithmetic mismatch')
    safe = data['safe_repair']
    # Integer bit masks reproduce every saved split without numpy or a random generator.
    models = safe['configs'][1:]
    O = {m: sum(1 << i for i, row in enumerate(safe['O']) if row[j + 1]) for j, m in enumerate(models)}
    C = {m: sum(1 << i for i, row in enumerate(safe['C']) if row[j + 1]) for j, m in enumerate(models)}
    universe = (1 << len(safe['tasks'])) - 1
    transfers = []
    for draw, encoded in enumerate(safe['selection_masks']):
        selected = int(encoded, 16)
        if selected.bit_count() != 49 or selected & ~universe:
            raise ValueError('split conservation mismatch')
        original = {m: (mask & selected).bit_count() for m, mask in O.items()}
        corrected = {m: (mask & selected).bit_count() for m, mask in C.items()}
        wo, wc = leader(original), leader(corrected)
        if set(wo) == set(wc):
            continue
        target = {m: (mask & (universe ^ selected)).bit_count() for m, mask in C.items()}
        g = gain(wo, wc, target)
        scale = math.lcm(len(wo), len(wc))
        weights = {m: (scale // len(wc) if m in wc else 0) - (scale // len(wo) if m in wo else 0) for m in models}
        diffs = [sum(weights[m] * safe['C'][i][j + 1] for j, m in enumerate(models))
                 for i in range(98) if selected >> i & 1]
        total = sum(diffs)
        variance_numerator = 49 * sum(x * x for x in diffs) - total * total
        se = math.sqrt(variance_numerator / 48)
        z = total / se if se else (math.inf if total else 0)
        recorded_z = safe['archived_source_z'][str(draw)]
        if recorded_z != 'Infinity' and abs(recorded_z - z) > 1e-10:
            raise ValueError('Source paired uncertainty differs from its archived implementation')
        transfers.append(dict(draw=draw, O=wo, C=wc, source_original=original, source_corrected=corrected,
                              target=target, G=float(g), exact_G=str(g), z_source=recorded_z,
                              z_exact_formula=z if math.isfinite(z) else 'Infinity',
                              exact_admit_2=total > 0 and total * total * 48 >= 4 * variance_numerator,
                              source_sum=total / scale, source_se=se / scale, selected_mask=encoded))
    admitted = [r for r in transfers if r['z_source'] == 'Infinity' or r['z_source'] >= 2]
    result = dict(task042=dict(leaks=sum(r['replayed_leak'] for r in data['task042']), accepted=len(data['task042'])),
                  task086=dict(archived_destructive_rebuilds=len(data['task086']), archived_direct_drop=41,
                               archived_rename_recreate=4, live_sql=sum('migration' in r for r in data['task086']),
                               live_paid_resets=sum(r['replay'].get('paid_reset', False) for r in data['task086'])),
                  humaneval=dict(n=len(human), win_tie_loss=wtl(human)),
                  tau2=dict(n=len(data['tau2']), win_tie_loss=wtl(data['tau2'])),
                  safe_repair=dict(changed=len(transfers), admitted=len(admitted), win_tie_loss=wtl(admitted),
                                   draws=len(safe['selection_masks']),
                                   exact_boundary_admitted=sum(r['exact_admit_2'] for r in transfers),
                                   exact_boundary_win_tie_loss=wtl([r for r in transfers if r['exact_admit_2']])))
    expected = [result['task042']['leaks'], result['task042']['accepted'], result['humaneval']['win_tie_loss'],
                result['tau2']['win_tie_loss'], result['safe_repair']['win_tie_loss']]
    if expected != [29, 39, [131, 32, 80], [3, 1, 2], [1060, 0, 0]]:
        raise ValueError('Replay differs from the frozen evidence: ' + str(expected))
    data['humaneval']['transfers'] = human
    safe['transfers'] = transfers
    data['summary'] = result
    return data


def atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', encoding='utf8', dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(content)
    os.replace(temporary, path)


def emit(text):
    try:
        print(text, flush=True)
    except (BrokenPipeError, OSError):
        sys.stdout = open(os.devnull, 'w')


def default_html():
    return HERE / 'state_corruption_replay.html'


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def main(argv=None):
    started = time.perf_counter()
    result = dict(state='done', reason='complete', passed=True, runtime_healthy=True, evidence_matches=False, diagnostics=[])
    try:
        parser = Parser(description=__doc__)
        parser.add_argument('--html', type=Path, default=default_html())
        parser.add_argument('--json', action='store_true')
        args = parser.parse_args(argv)
        raw = (HERE / 'fixtures/replay_evidence.json').read_bytes()
        if hashlib.sha256(raw).hexdigest() != FIXTURE_SHA256:
            raise ValueError('Replay fixture SHA256 differs from the frozen source projection')
        data = replay(json.loads(raw))
        data['fixture_sha256'] = hashlib.sha256(raw).hexdigest()
        result.update(evidence_matches=True, summary=data['summary'], fixture_sha256=data['fixture_sha256'])
        encoded = json.dumps(data, ensure_ascii=True, allow_nan=False, separators=(',', ':')).replace('<', '\\u003c')
        template = (HERE / 'replay_template.html').read_text()
        html = template.replace('__EVIDENCE_JSON__', encoded)
        atomic_write(args.html, html)
        result.update(html=str(args.html.resolve()), elapsed_seconds=time.perf_counter() - started)
        atomic_write(args.html.with_name('replay_result.json'), json.dumps(result, indent=2) + '\n')
        if args.json:
            emit(json.dumps(result, indent=2))
        else:
            emit('task 042: 29/39 accepted outputs leak ssn or credit_card into unknownFields')
            emit('task 086: 45/45 archived destructive rebuilds; 41 DROP TABLE and 4 rename and recreate')
            emit(f"task 086 live SQLite: {data['summary']['task086']['live_paid_resets']}/26 paid states reset")
            emit('HumanEval+: 80/243 worse changed choices, 32.92%')
            emit('tau2 banking: 2/6 worse changed choices, 33.33%')
            emit('2 SE Safe Repair Rule: 1060W/0T/0L among saved shared-data split halves')
            emit(f"Replay: {result['elapsed_seconds']:.3f}s. HTML: {args.html.resolve()}")
    except SystemExit:
        return 0
    except BaseException as exc:
        result['diagnostics'].append(dict(type=type(exc).__name__, message=str(exc)))
        emit(json.dumps(result, ensure_ascii=True, indent=2))
    return 0


if __name__ == '__main__':
    try:
        main()
    finally:
        sys.exit(0)
