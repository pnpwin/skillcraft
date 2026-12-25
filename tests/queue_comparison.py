"""Plan five queue conditions and summarize paired measurements without model access."""
import argparse
from collections import Counter
import json
from math import comb, isfinite
from pathlib import Path
from statistics import median


CASES = ('short', 'long', 'tool')
# Number active, number still pending at foreground dispatch.
LOAD = {'empty': (0, 0), 'pending': (0, 3), 'reflect': (1, 0), 'improve': (1, 0), 'reflect_queue': (1, 3)}


def fixtures():
    """Keep the request and its private check separate. Only send the prompt."""
    records = [f'Sample {i}, count {i*3}, group {chr(65+i%4)}' for i in range(1, 33)]
    template = ('N. Sample N has C waiting entries. The next group is G. '
                'Keep this entry in numerical order for comparison.')
    return {
        'short': dict(prompt='Return only a Markdown table with columns Item and Count. '
                            'Put Orion first and Lyra second. Lyra 27, Orion 15.',
                      reference='| Item | Count |\n|---|---:|\n| Orion | 15 |\n| Lyra | 27 |'),
        'long': dict(prompt='Format these synthetic records in ascending order by sample number. '
                           'Use exactly one line per record, numbered 1 through 32. Follow this format '
                           'exactly, substituting the supplied values. ' + template + '\n' + '\n'.join(reversed(records)),
                     reference='\n'.join(f'{i}. Sample {i} has {i*3} waiting entries. The next group is {chr(65+i%4)}. '
                                         'Keep this entry in numerical order for comparison.' for i in range(1, 33))),
        'tool': dict(prompt='Read the sample count once using only fixture_lookup.read_count. '
                           "Report the exact proof and count as 'PROOF. Total COUNT.' with no other text.",
                     reference='QF82. Total 12.'),
    }


def plan(blocks):
    """Rotate a Williams row. Mirroring the second cycle also balances directed neighbors."""
    if blocks not in (1, 5, 10):
        raise ValueError('Choose a pilot, one rotation or a mirrored rotation')
    modes = list(LOAD)
    for block in range(blocks):
        order = [0, 1, 4, 2, 3]
        if block >= 5:
            order.reverse()
        for i in range(len(CASES)):
            case = CASES[(block + i) % len(CASES)]
            for position, offset in enumerate(order):
                mode = modes[(offset + block + CASES.index(case)) % len(modes)]
                yield dict(block=block, case=case, mode=mode, position=position)


def describe(values):
    data = sorted(v for v in values if v is not None)
    n = len(data)
    if not n:
        return {'n': 0}
    result = dict(n=n, min=data[0], median=median(data), max=data[-1])
    # Distribution-free interval for the median under independent blocks.
    for i in range(n // 2, -1, -1):
        coverage = 1 - 2 * sum(comb(n, k) for k in range(i + 1)) / 2**n
        if coverage >= 0.90:
            result.update(interval=[data[i], data[-1 - i]], coverage=coverage)
            break
    return result


def total(values):
    values = list(values)
    return sum(values) if all(x is not None for x in values) else None


def measure(row):
    fg, jobs = row['foreground'], row['jobs']
    if not isinstance(jobs, list) or not isinstance(fg, dict):
        raise ValueError('Expected a foreground observation and job list')
    for item in [fg, *jobs]:
        for key in ('tokens', 'output_tokens', 'retries', 'tools', 'elapsed_ms', 'wait_ms', 'first_ms'):
            x = item.get(key)
            if x is None:
                continue
            number = type(x) in (int, float) and isfinite(x) and x >= 0
            if not number or (not key.endswith('_ms') and type(x) is not int):
                raise ValueError('Expected a finite nonnegative duration or integer count')
        wait, elapsed = item.get('wait_ms'), item.get('elapsed_ms')
        if wait is not None and elapsed is not None and wait > elapsed:
            raise ValueError('Queue wait cannot exceed time to completion')
    if any(type(j['id']) is not int for j in jobs) or len({j['id'] for j in jobs}) != len(jobs):
        raise ValueError('Expected distinct integer job identifiers')
    mode = row['mode']
    active, pending = LOAD[mode]
    if len(jobs) > active + pending:
        raise ValueError('More job identities than planned. Count retries on the original job.')
    observed = Counter(j['state'] for j in jobs)
    operation = 'improve' if mode == 'improve' else 'reflect'
    correct = (observed == Counter(running=active, pending=pending)
               and all(j['operation'] == operation for j in jobs))
    done = sum(j['done'] is True and j['operation'] == operation for j in jobs)
    counted = len(jobs) == active + pending
    drained = correct and bool(jobs) and done == len(jobs)
    verified = (correct and fg.get('overlap') is bool(active)
                and fg['completed'] is True and fg.get('verified') is True
                and fg.get('tools') == int(row['case'] == 'tool'))
    elapsed, first = fg.get('elapsed_ms'), fg.get('first_ms')
    if elapsed is not None and first is not None and first > elapsed:
        raise ValueError('First text cannot follow completion')
    output = fg.get('output_tokens')
    if output is not None and fg.get('tokens') is not None and fg['tokens'] < output:
        raise ValueError('Inconsistent foreground token counts')
    times = [j.get('elapsed_ms') for j in jobs]
    waits = [j.get('wait_ms') for j in jobs]
    receipts = dict(foreground_tokens=[fg.get('tokens')], foreground_retries=[fg.get('retries')],
                    total_tokens=[fg.get('tokens'), *(j.get('tokens') for j in jobs)],
                    background_retries=[j.get('retries') for j in jobs])
    rate = 1000 * output / elapsed if elapsed and output is not None else None
    return dict(verified=verified, incomplete=int(fg['completed'] is not True), done=done, drained=drained,
                elapsed_ms=elapsed, first_ms=first, output_per_s=rate,
                receipts=receipts, foreground_tokens=fg.get('tokens'),
                total_tokens=total(receipts['total_tokens']) if counted else None,
                foreground_retries=fg.get('retries'),
                background_retries=total(receipts['background_retries']) if counted else None,
                queue_wait_ms=median(waits) if waits and None not in waits and correct else None,
                queue_end_ms=max(times) if drained and None not in times else None)


def summarize(rows, blocks):
    expected = list(plan(blocks))
    positions = {(p['block'], p['case'], p['mode']): i for i, p in enumerate(expected)}
    seen = {}
    identity = None
    previous = -1
    for row in rows:
        key = (row['block'], row['case'], row['mode'])
        index = positions.get(key, -1)
        if (type(key[0]) is not int or type(row['position']) is not int or index <= previous
                or row['position'] != expected[index]['position']):
            raise ValueError('Unexpected, duplicate or out-of-order observation')
        current = (row['source'], row['provider'], row['model'])
        if (current[0] not in ('local', 'provider') or not all(isinstance(s, str) and s.strip() for s in current)
                or identity and identity != current):
            raise ValueError('Separate controls, providers and models')
        identity, previous = current, index
        seen[key] = measure(row)
    report = dict(source=identity[0] if identity else None, blocks=blocks, status='measured',
                  turns_planned=sum(1 + sum(LOAD[p['mode']]) for p in expected), cases={})
    paired = ('first_ms', 'elapsed_ms', 'output_per_s', 'foreground_tokens', 'total_tokens', 'foreground_retries')
    for case in CASES:
        groups = report['cases'][case] = {}
        for mode, load in LOAD.items():
            present = {b: seen[b, case, mode] for b in range(blocks) if (b, case, mode) in seen}
            missing = blocks - len(present)
            good = {b: t for b, t in present.items() if t['verified']}
            stats = dict(missing=missing, verified=len(good), jobs_planned=blocks * sum(load), partial={})
            for key in ('done', 'drained', 'incomplete'):
                stats[key] = sum(t[key] for t in present.values())
            for key in ('foreground_tokens', 'total_tokens', 'foreground_retries', 'background_retries'):
                stats[key] = None if missing else total(t[key] for t in present.values())
                if stats[key] is None:
                    amounts = [v for t in present.values() for v in t['receipts'][key] if v is not None]
                    if amounts:
                        stats['partial'][key] = dict(n=len(amounts), known=sum(amounts))
            stats['values'] = {key: describe(t[key] for t in good.values()) for key in paired}
            for key in ('queue_wait_ms', 'queue_end_ms', 'background_retries', 'done', 'incomplete'):
                stats['values'][key] = describe(t[key] for t in present.values())
            stats['paired'] = {}
            if mode != 'empty':
                pairs = [(r, base) for b, r in good.items()
                         if (base := seen.get((b, case, 'empty'))) and base['verified']]
                for key in paired:
                    stats['paired'][key] = describe(r[key] - base[key] for r, base in pairs
                                                    if r[key] is not None and base[key] is not None)
            if (blocks == 1 or len(good) != blocks or any(stats[k] is None for k in
                    ('total_tokens', 'foreground_retries', 'background_retries'))
                    or any(stats['values'][k]['n'] < blocks for k in paired)
                    or sum(load) and any(stats['values'][k]['n'] < blocks for k in ('queue_wait_ms', 'queue_end_ms'))):
                report['status'] = 'inconclusive'
            groups[mode] = stats
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--blocks', type=int, choices=(1, 5, 10), default=5)
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--fixtures', action='store_true', help='Print synthetic inputs and references.')
    action.add_argument('--observations', type=Path, help='Private JSONL in planned order. Omit to print the schedule.')
    args = parser.parse_args()
    if args.fixtures:
        print(json.dumps(fixtures(), indent=2))
    elif args.observations:
        with args.observations.open(encoding='utf-8') as stream:
            print(json.dumps(summarize(map(json.loads, stream), args.blocks), indent=2, allow_nan=False))
    else:
        for slot in plan(args.blocks):
            print(json.dumps(slot))
