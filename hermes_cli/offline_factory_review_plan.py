"""Plan reviews and tests for changed files and their transitive consumers.

Run python3 -ISB scripts/offline_factory_review_plan.py < fixtures/factory-change-impact/example.json
Dependency pairs are [consumer, dependency]. Ownership is last row wins, with
null for unassigned. Acknowledgements in approved are owner names or exact
[file, owner] pairs. They affect the preview only. Missing coverage selects
all known tests and requests the full suite. Nothing is executed or approved.
"""

import json
import sys


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def _affected_files(rows, changed):
    """Compute the least fixed point on the bounded, synthetic edge set."""
    affected = set(changed)
    while True:
        if len(affected) > 128:
            raise ValueError('oversized expanded change plan')
        expanded = affected | {consumer for consumer, dependency in rows if dependency in affected}
        if expanded == affected:
            return sorted(affected)
        affected = expanded


def _tests(rows, changed):
    files = {name for name, _ in rows}
    changes = set(changed)
    unmapped = sorted(changes - files)
    selected = sorted({test for name, test in rows if unmapped or name in changes})
    return dict(selected=selected, unmapped=unmapped, full_suite=bool(unmapped))


def _name(value):
    return type(value) is str and 0 < len(value) <= 128 and value.isprintable()


def _pair(row):
    return type(row) is list and len(row) == 2 and _name(row[0])


def _validate(data):
    limits = dict(dependencies=512, ownership=512, coverage=512, changed=512, approved=128)
    if type(data) is not dict or data.keys() != limits.keys():
        raise ValueError('invalid change plan fields')
    for key, limit in limits.items():
        rows = data[key]
        if type(rows) is not list or len(rows) > limit:
            raise ValueError(f'invalid {key} list')
    for key in ('dependencies', 'coverage', 'ownership'):
        for row in data[key]:
            if not _pair(row) or not (_name(row[1]) or (key == 'ownership' and row[1] is None)):
                raise ValueError(f'invalid {key} row')
    if not all(_name(name) for name in data['changed']):
        raise ValueError('invalid changed file')
    for entry in data['approved']:
        if not (_name(entry) or (_pair(entry) and _name(entry[1]))):
            raise ValueError('invalid acknowledgement')


def review_plan(raw):
    if len(raw) > 65536:
        raise ValueError('invalid input size')
    data = json.loads(raw.decode('utf-8'), object_pairs_hook=_object)
    _validate(data)
    affected = _affected_files(data['dependencies'], data['changed'])
    expanded = dict(ownership=data['ownership'], coverage=data['coverage'],
                    approved=data['approved'], changed=affected)
    if len(json.dumps(expanded, ensure_ascii=False, separators=(',', ':')).encode()) > 65536:
        raise ValueError('oversized expanded change plan')
    index = dict(data['ownership'])
    approved = data['approved']
    pending = {owner for name, owner in index.items()
               if name in affected and owner is not None
               and owner not in approved and [name, owner] not in approved}
    review = dict(pending=sorted(pending), unmapped=sorted(set(affected) - index.keys()),
                  unassigned=[name for name in affected if name in index and index[name] is None])
    return dict(affected=affected, review=review, tests=_tests(data['coverage'], affected))


if __name__ == '__main__':
    if len(sys.argv) != 1:
        sys.exit('expected one JSON object on stdin, no arguments')
    try:
        result = review_plan(sys.stdin.buffer.read(65537))
    except (ValueError, RecursionError):
        sys.exit('invalid or oversized review plan input')
    print(json.dumps(dict(
        task='factory-change-impact', result=result, state='review_required',
        implementations=dict(impact='local-reference', review='local-reference', tests='local-reference'),
        candidate_executed=False, impact_candidate_executed=False,
        tests_executed=False, live_dispatch_authorized=False,
    ), sort_keys=True))
