"""Conservative capacity advice from the current boot's local timing receipts."""
from bisect import bisect_left, bisect_right
from collections import defaultdict, deque
from dataclasses import dataclass
from math import ceil
import sqlite3
from statistics import median
from threading import Lock

from scripts import learning_priority as priority, learning_timing as clock, learning_timing_store as store


# A bounded view of recent observations, refreshed with every scheduler pass.
_SAMPLE_LIMIT = 256
_RECENT_MS = 30 * 60 * 1000
_BASELINE_COUNT = 3


@dataclass(frozen=True)
class Advice:
    limit: int = 1
    basis: str = 'unmeasured'
    delay_ms: int = 0


@dataclass(frozen=True)
class _Reading:
    kind: str
    resource: str | None
    group: tuple | None
    start: int | None
    end: int | None
    first: int | None
    uncertainty: int
    healthy: bool
    pressure: str | None

    @property
    def interval(self):
        return self.start is not None and self.end is not None and self.start + self.uncertainty < self.end


def _reading(sample, boot):
    if not boot or sample is None:
        return None
    outcome = sample['outcome']
    throttled = sample.get('throttled') is True
    if not throttled and (outcome == 'not_sent' or sample.get('no_dispatch')):
        return None
    domain, uncertainty = None, 0
    if sample.get('clock') == 'monotonic':
        if sample.get('boot') != boot:
            return None
        window, domain = sample, 'native'
    elif sample['kind'] == 'foreground' and sample.get('capture_boot') == boot:
        delivery = sample.get('delivery') if sample.get('clock') == 'wall' else None
        if delivery:
            window, domain, uncertainty = delivery, 'delivery', delivery['uncertainty_ms']
            if sample['client'] in ('codex_cli', 'codex_desktop') and 'end_ms' not in sample:
                domain = 'answer'
        else:
            # A local terminal receipt can date a failure or show a more
            # recent foreground request. Its span is an observation window.
            window = {'end_ms': sample.get('capture_end_ms')}
    else:
        return None

    start, end = clock.interval(window)
    first = clock.stream(window)[0]
    model = sample.get('model')
    input_tokens = clock.number(sample.get('input_tokens'))
    output_tokens = clock.number(sample.get('output_tokens'))
    tool_calls = clock.number(sample.get('tool_calls'))
    group = None
    if domain and model and None not in (input_tokens, output_tokens, tool_calls):
        # Compare separate orders of magnitude for input, output and tool work.
        # Unknown work is insufficient evidence, while zero is a known workload.
        group = (domain, sample['client'], model, input_tokens.bit_length(), output_tokens.bit_length(),
                 tool_calls.bit_length())
    pressure = None
    if throttled:
        pressure = 'provider_throttled'
    elif outcome in ('error', 'timeout') and (start is not None or sample['kind'] == 'foreground'):
        pressure = 'provider_failure'
    return _Reading(sample['kind'], sample.get('resource'), group, start, end, first, uncertainty,
                    outcome == 'completed' and not pressure and not sample.get('retries'), pressure)


def _isolated(rows):
    """Find uncontended observations in one sweep over possible time spans."""
    intervals = sorted((row for row in rows if row.interval), key=lambda row: row.start)
    previous_end = 0
    for i, row in enumerate(intervals):
        end = row.end + row.uncertainty
        if previous_end <= row.start and (i + 1 == len(intervals) or end <= intervals[i + 1].start):
            yield row
        # A long request may surround several shorter ones.
        previous_end = max(previous_end, end)


def _excess(observed, baseline):
    typical = median(baseline)
    # Use the observed dispersion with two milliseconds for endpoint rounding.
    noise = max(2, 3 * median(abs(value - typical) for value in baseline))
    return ceil(observed - typical) if observed > typical + noise else 0


@dataclass
class _Recovery:
    after: int
    needs_first: bool = False
    measured: bool = True
    count: int = 0


def _foreground_advice(resource, rows, waited_ms, max_delay, now):
    peers = [row for row in rows if row.resource in (resource, None)]
    foreground = [row for row in peers if row.resource == resource and row.kind == 'foreground']
    if not foreground:
        return Advice()
    background = [row for row in peers if row.kind == 'background' and row.resource == resource
                  and row.healthy and row.interval]
    if not background:
        return Advice()
    starts = sorted(row.start for row in background)
    ends = sorted(row.end for row in background)

    def overlaps(probe, end):
        # A dispatch must intersect the part common to every valid clock offset.
        begin = probe.start + probe.uncertainty
        return begin < end and bisect_left(starts, end) > bisect_right(ends, begin)

    controls = defaultdict(list)
    for row in _isolated(peers):
        if row.resource == resource and row.kind == 'foreground' and row.healthy and row.group:
            controls[row.group].append(row)

    latest = max(foreground, key=lambda row: row.end)
    latest_healthy = False
    delay = 0
    recovery = {}
    # Inspect every slowdown. Only recovery turns must be independent.
    # Earliest possible reuse is the end plus the clock uncertainty.
    for probe in sorted(foreground, key=lambda row: row.end + row.uncertainty):
        if not (probe.healthy and probe.interval and probe.group and overlaps(probe, probe.end)):
            continue
        baseline = [row for row in controls[probe.group] if row.end + row.uncertainty <= probe.start]
        if len(baseline) < _BASELINE_COUNT:
            continue
        end = probe.end + probe.uncertainty
        state = recovery.get(probe.group)
        excess = _excess(probe.end - probe.start, [row.end - row.start for row in baseline])
        first_excess = None
        if probe.first is not None and overlaps(probe, probe.first):
            first = [row.first - row.start for row in baseline if row.first is not None]
            if len(first) >= _BASELINE_COUNT:
                first_excess = _excess(probe.first - probe.start, first)
                excess = max(excess, first_excess)
            elif not excess:
                # Preserve the conservative fallback for incomplete first-text comparisons.
                if probe.group == latest.group and (not state or not state.measured):
                    recovery[probe.group] = _Recovery(end, measured=False)
                continue
        if excess:
            needs_first = bool(first_excess or (state and state.needs_first))
            recovery[probe.group] = _Recovery(end, needs_first=needs_first)
            elapsed = max(waited_ms, now - end)
            delay = max(delay, min(max_delay, excess) - elapsed)
            continue
        if probe is latest:
            latest_healthy = True
        if state and probe.start >= state.after and (not state.needs_first or first_excess is not None):
            state.after = end
            state.count += 1
            if state.count == _BASELINE_COUNT:
                del recovery[probe.group]

    if delay or any(state.measured and not state.count for state in recovery.values()):
        return Advice(basis='foreground_slowdown', delay_ms=delay)
    if any(state.measured for state in recovery.values()):
        return Advice(basis='recovering')
    if (recovery or not latest_healthy
            or any(row.kind == 'foreground' and row is not latest and row.end + row.uncertainty >= latest.end
                   for row in peers)
            or any(row.pressure and row.end + row.uncertainty >= latest.start for row in peers)):
        return Advice()
    return Advice(2, 'healthy_overlap')


class Signals:
    def __init__(self):
        self._boot = clock.boot_id()
        self._persisted = set()
        self._observed = deque(maxlen=_SAMPLE_LIMIT)
        self._trustworthy = True
        self._lock = Lock()

    def observe(self, db):
        """Add a bounded, read-only snapshot from a checked journal to this pass."""
        readings = []
        trustworthy = False
        try:
            if self._boot and store._supported(db):
                trustworthy = True
                for data, tools in db.execute("""
                        SELECT CAST(t.sample AS BLOB), a.tool_calls FROM request_timings t
                        LEFT JOIN outcome_attempts a ON a.id=t.attempt
                        ORDER BY t.rowid DESC LIMIT ?""", (_SAMPLE_LIMIT,)):
                    sample = store._decode(data)
                    if sample is None:
                        trustworthy = False
                    elif row := _reading({**sample, 'tool_calls': tools}, self._boot):
                        readings.append(row)
        except sqlite3.Error:
            readings, trustworthy = [], False
        with self._lock:
            self._persisted.update(readings)
            self._trustworthy = self._trustworthy and trustworthy

    def add(self, sample):
        """Accept a decoded timing receipt, retaining only policy inputs."""
        if row := _reading(sample, self._boot):
            with self._lock:
                self._observed.append(row)

    def advice(self, routes, *, waited_ms=0):
        # Keep scheduler policy constants at their existing owner.
        from scripts.learning_scheduler import RETRY_DELAYS, WATCH_INTERVAL_SECONDS

        with self._lock:
            # Mirrored receipts and observations just flushed by this worker
            # cannot count again toward the baseline. No identity is retained.
            rows = self._persisted.union(self._observed)
            trustworthy = self._trustworthy
        now = clock.now_ms()
        oldest = now - _RECENT_MS
        recent = [row for row in rows if row.end is not None and oldest <= row.end <= now - row.uncertainty]
        incomplete = {row.resource for row in rows
                      if (row.end is None and (row.start is None or row.start >= oldest))
                      or (row.end is not None and row.end + row.uncertainty > now)}
        incomplete.update(row.resource for row in recent
                          if row.kind == 'background' and not row.interval and not row.pressure)
        max_delay = WATCH_INTERVAL_SECONDS * 1000
        holds = {'provider_throttled': 0, 'provider_failure': 0}
        for row in recent:
            if row.pressure and priority.conflicts(routes, {row.resource}):
                period = RETRY_DELAYS[0] * 1000 if row.pressure == 'provider_throttled' else max_delay
                holds[row.pressure] = max(holds[row.pressure], row.end + row.uncertainty + period - now)
        for basis, remaining in holds.items():
            if remaining:
                return Advice(basis=basis, delay_ms=max(holds.values()))

        wanted = {route for route in routes if route is not None}
        if not wanted or not trustworthy:
            return Advice()
        advice = [_foreground_advice(route, recent, clock.number(waited_ms) or 0, max_delay, now) for route in wanted]
        slow = [item for item in advice if item.basis == 'foreground_slowdown']
        if slow:
            return max(slow, key=lambda item: item.delay_ms)
        if any(item.basis == 'recovering' for item in advice):
            return Advice(basis='recovering')
        if (None not in routes and None not in incomplete and wanted.isdisjoint(incomplete)
                and all(item.limit == 2 for item in advice)):
            return Advice(2, 'healthy_overlap')
        return Advice()
