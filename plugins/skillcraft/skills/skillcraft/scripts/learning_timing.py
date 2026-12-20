"""Local timing arithmetic. No timestamps from one boot are ordered against another."""
from collections import Counter, defaultdict
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from statistics import median
import heapq
import math
import re
import sys
import time


COUNTERS = ('input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens')
OUTCOMES = ('completed', 'error', 'cancelled', 'timeout', 'not_sent', 'unknown')
CLOCKS = ('monotonic', 'wall', 'relative')
DISTRIBUTIONS = ('first_text_latency_ms', 'duration_ms', 'output_tokens_per_second', 'queue_wait_ms',
                 'capture_duration_ms', 'dispatch_wait_ms')


@lru_cache(maxsize=1)
def boot_id():
    """An opaque, short-lived clock domain. Never substitute wall time or a machine ID."""
    try:
        if sys.platform == 'darwin':
            import ctypes

            name = b'kern.bootsessionuuid'
            buf = ctypes.create_string_buffer(64)
            size = ctypes.c_size_t(len(buf))
            if ctypes.CDLL(None).sysctlbyname(name, buf, ctypes.byref(size), None, 0) != 0:
                return None
            raw = buf.value
        elif sys.platform.startswith('linux'):
            raw = Path('/proc/sys/kernel/random/boot_id').read_bytes().strip()
        else:
            return None
        if re.fullmatch(rb'[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}', raw):
            return sha256(b'local-boot:' + raw.lower()).hexdigest()
    except (AttributeError, ImportError, OSError, ValueError):
        pass
    return None


def now_ms():
    return time.monotonic_ns() // 1_000_000


def number(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def _span(start, end):
    return end - start if start is not None and end is not None and end >= start else None


def interval(row):
    start, end = number(row.get('start_ms')), number(row.get('end_ms'))
    return (None, None) if start is not None and end is not None and start > end else (start, end)


def stream(row):
    """Keep strictly ordered evidence. Equal millisecond timestamps carry no order."""
    start, end = interval(row)
    first, last = number(row.get('first_text_ms')), number(row.get('last_text_ms'))
    marks = row.get('fragments_ms')
    unknown = None, None, None
    if number(row.get('start_ms')) is not None and number(row.get('end_ms')) is not None and start is None:
        return unknown
    if marks is not None:
        if not isinstance(marks, list) or not marks or any(number(value) is None for value in marks):
            return unknown
        if any(a > b for a, b in zip(marks, marks[1:])):
            return unknown
        if first not in (None, marks[0]) or last not in (None, marks[-1]):
            return unknown
        first, last = marks[0], marks[-1]
    if (first is not None and last is not None and first > last
            or any(t is not None and (start is not None and t < start or end is not None and t > end)
                   for t in (first, last))):
        return unknown
    return first, last, marks


def measure(row):
    """Token throughput is a proxy over the text interval, never a provider-side rate."""
    start, end = interval(row)
    first, last, _ = stream(row)
    span = _span(first, last)
    tokens = number(row.get('output_tokens'))
    rate = (round(tokens * 1000 / span, 6)
            if tokens is not None and span and row.get('outcome') == 'completed' else None)
    return {
        'first_text_latency_ms': _span(start, first),
        'duration_ms': _span(start, end),
        'output_tokens_per_second': rate,
        'queue_wait_ms': _span(number(row.get('queued_ms')), start),
        'dispatch_wait_ms': _span(number(row.get('launch_ms')), start),
        'capture_duration_ms': _span(number(row.get('capture_start_ms')), number(row.get('capture_end_ms'))),
    }


def _domain(row):
    boot = row.get('boot')
    if row.get('clock') == 'monotonic' and isinstance(boot, str) and boot.strip():
        return boot
    return None


def _interleaved(a, b, uncertainty=0):
    """The first stream may shift by any offset from zero through uncertainty."""
    x, y = stream(a)[2], stream(b)[2]
    if x and y:
        if (any(x[0] + uncertainty < t < x[-1] for t in y)
                or any(y[0] < t and t + uncertainty < y[-1] for t in x)):
            return True
        if x[-1] + uncertainty < y[0] or y[-1] < x[0]:
            return False
    return None


def _delivery_pair(foreground, background):
    """Only call overlap definite when it holds at both limits of the clock offset."""
    a, b = interval(foreground)
    c, d = interval(background)
    width = foreground['uncertainty_ms']
    # Even within one process, converting two rounded endpoints to a
    # different clock origin can change their separation by one tick.
    slack = 1 if width else 0
    lower = min(b - a - slack, d - c, b - c, d - a - width)
    upper = min(b - a + slack, d - c, b + width - c, d - a)
    if upper <= 0:
        return False, None, None
    if lower <= 0:
        return None, None, None
    # Rounding individual process timestamps can change a translated
    # duration by a tick. Only a wholly covered system interval stays exact.
    exact = not width or (a + width <= c and b >= d)
    return True, lower if exact else None, _interleaved(foreground, background, width)


def compare(a, b):
    """Require A-B-A or B-A-B for interleaving. Touching intervals do not overlap."""
    left, right = interval(a), interval(b)
    if not _domain(a) or _domain(a) != _domain(b) or None in left or None in right:
        return {'overlap_ms': None, 'interleaved': None}
    overlap = max(0, min(left[1], right[1]) - max(left[0], right[0]))
    return {'overlap_ms': overlap, 'interleaved': _interleaved(a, b)}


def distribution(values):
    values = list(values)
    known = sorted(v for v in values if v is not None)
    n = len(known)
    return {'known': n, 'missing': len(values) - n, 'p50': median(known) if n else None,
            'p95': known[math.ceil(0.95 * n) - 1] if n else None}


def total(values):
    values = list(values)
    known = [v for v in values if v is not None]
    return {'known': len(known), 'missing': len(values) - len(known), 'sum': sum(known) if known else None}


def _not_sent(row):
    return row.get('outcome') == 'not_sent' or row.get('no_dispatch') is True


def _overlap(rows, *, capture=False, delivery=False):
    """Sweep only concurrent pairs in a shared domain. Never materialize the Cartesian product."""
    active = {'foreground': {}, 'background': {}}
    heaps = {key: [] for key in active}
    counts = defaultdict(Counter)
    intervals = []
    eligible = Counter()
    ambiguous = 0
    for row in rows:
        kind = row['kind']
        if kind == 'background' and _not_sent(row):
            continue
        eligible[kind] += 1
        if capture and kind == 'foreground':
            row = {**row, 'clock': 'monotonic', 'boot': row.get('capture_boot'),
                   'start_ms': row.get('capture_start_ms'), 'end_ms': row.get('capture_end_ms')}
        if delivery and kind == 'foreground':
            row = {'kind': kind, 'clock': 'monotonic', 'boot': row.get('capture_boot'),
                   'resource': row.get('resource'), **row.get('delivery', {})}
        begin, end = interval(row)
        domain = _domain(row)
        if not domain or begin is None or end is None:
            continue
        counts[domain][kind] += 1
        if delivery and kind == 'foreground':
            end += row['uncertainty_ms']
        if end > begin:
            intervals.append((domain, begin, end, len(intervals), row))
    overlaps, interleaved, providers = [], Counter(), Counter()
    previous = None
    for domain, begin, end, index, row in sorted(intervals):
        if domain != previous:
            for side in active:
                active[side].clear()
                heaps[side].clear()
            previous = domain
        side = row['kind']
        other = 'foreground' if side == 'background' else 'background'
        while heaps[other] and heaps[other][0][0] <= begin:
            _, old = heapq.heappop(heaps[other])
            del active[other][old]
        for peer in active[other].values():
            if delivery:
                fg, bg = (row, peer) if side == 'foreground' else (peer, row)
                positive, duration, switched = _delivery_pair(fg, bg)
                if not positive:
                    ambiguous += positive is None
                    continue
                overlaps.append(duration)
                interleaved[switched] += 1
            else:
                overlaps.append(min(end, peer['end_ms']) - begin)
                if not capture:
                    interleaved[compare(row, peer)['interleaved']] += 1
            lhs, rhs = row.get('resource'), peer.get('resource')
            providers['unknown' if not lhs or not rhs else 'same' if lhs == rhs else 'different'] += 1
        active[side][index] = row
        heapq.heappush(heaps[side], (end, index))
    comparable = sum(group['foreground'] * group['background'] for group in counts.values()) - ambiguous
    result = {'comparable_pairs': comparable,
              'unknown_pairs': eligible['foreground'] * eligible['background'] - comparable,
              'overlapping_pairs': len(overlaps), 'overlap_ms_when_positive': distribution(overlaps),
              'resource_pairs': dict(providers)}
    if not capture:
        result['streams_when_overlapping'] = {'interleaved': interleaved[True],
                                               'separate': interleaved[False], 'unknown': interleaved[None]}
    return result


def summarize(rows, kind=None):
    measures = [measure(row) for row in rows]
    attempts = {}
    if kind == 'background':
        dispatched = [r for r in rows if r.get('start_ms') is not None]
        attempts['sent'] = len(dispatched)
        attempts['dispatch_unknown'] = sum(r.get('start_ms') is None and not _not_sent(r) for r in rows)
        attempts['admitted'] = sum(r.get('admitted') is True for r in dispatched)
        attempts['admission_unknown'] = len(dispatched) - attempts['admitted']
        attempts['runner_retries'] = sum(r.get('retry_number', 0) > 0 for r in rows)
    return {
        'count': len(rows), **attempts,
        'outcomes': dict(Counter(row['outcome'] for row in rows)),
        'clocks': dict(Counter(row.get('clock') or 'unknown' for row in rows)),
        'metrics': {k: distribution(v[k] for v in measures) for k in DISTRIBUTIONS},
        'usage': {k: total(r.get(k) for r in rows) for k in (*COUNTERS, 'cost_usd')},
        'retries': total(r.get('retries') for r in rows),
        'throttled': total(r.get('throttled') for r in rows),
    }


def report(rows):
    rows = list(rows)
    groups = defaultdict(list)
    for row in rows:
        key = tuple(row.get(k) for k in ('kind', 'client', 'operation', 'resource', 'model'))
        groups[key].append(row)
    return {'status': 'ok', 'schema_version': 1,
            **{kind: summarize([r for r in rows if r['kind'] == kind], kind)
               for kind in ('foreground', 'background')},
            'native_overlap': _overlap(rows), 'capture_overlap': _overlap(rows, capture=True),
            'delivery_overlap': _overlap(rows, delivery=True),
            'groups': [{'kind': kind, 'client': client, 'operation': operation, 'resource': resource,
                        'model': model, **summarize(values, kind)}
                       for (kind, client, operation, resource, model), values in groups.items()]}
