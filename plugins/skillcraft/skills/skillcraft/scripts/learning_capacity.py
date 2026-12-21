"""Short-lived admission slots shared by this user's automatic Learning runners."""
import fcntl
import os
import re
import time
import uuid

from scripts import learning_priority as priority, learning_scheduler_registry as registry


# A live file is locked by the parent and inherited by the prepared runner.
# A dead parent's file is reclaimable only after the runner has exited too.
_NAME = re.compile(r'capacity\.[a-f0-9]{32}')
_WIDTH = 128
_SIZE = 1 + 2 * _WIDTH
_ENTRY = re.compile(rb'(waiting|running|provider_throttled|provider_failure) ([-]|[a-f0-9]{64}) ([0-9]{1,24})')


def available(routes, occupied, limit):
    """Count conflicting calls, even if an earlier decision allowed more of them."""
    competing = [other for other in occupied if priority.conflicts(routes, other)]
    return not competing or (None not in routes and all(None not in other for other in competing)
                             and len(competing) < limit)


def _entry(path):
    with registry.private_file(path, os.O_RDONLY) as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            live = False
        except BlockingIOError:
            live = True
        data = stream.read(_SIZE + 1)
        if len(data) == _SIZE and data[0] in (0, 1):
            start = 1 + data[0] * _WIDTH
            raw = data[start:start + _WIDTH].rstrip(b' ')
            match = _ENTRY.fullmatch(raw)
            if raw == b'idle' or match:
                if not live and os.path.samestat(path.lstat(), os.fstat(stream.fileno())):
                    path.unlink()
                if live and match:
                    phase, route, stamp = match.groups()
                    return phase.decode(), None if route == b'-' else route.decode(), int(stamp)
                return None
        # Leave unrelated files untouched. An unreadable live slot cannot
        # safely be treated as free.
        if live:
            raise ValueError('Invalid Learning capacity slot')
    return None


class Ticket:
    """Serialize only local slot transitions, never policy reads, waits or model calls."""

    def __init__(self):
        self.path = registry.directory() / ('capacity.' + uuid.uuid4().hex)
        self.arrival = None
        self.running = False
        self.granted = False
        self.route = None
        self.pressure = None
        self.page = 0
        with registry.lock('capacity.lock', create=True, blocking=True):
            # Only the read-only lock crosses exec. The parent opens the
            # writer for an individual transition under the directory lock.
            self.file = registry.private_file(self.path, os.O_RDONLY | os.O_CREAT | os.O_EXCL)
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._write('idle')
            except BaseException:
                self.file.close()
                raise

    @property
    def fd(self):
        return self.file.fileno()

    @property
    def waited_ms(self):
        return 0 if self.arrival is None else max(0, (time.monotonic_ns() - self.arrival) // 1_000_000)

    def _write(self, phase, stamp=None):
        if not os.path.samestat(self.path.lstat(), os.fstat(self.fd)):
            raise ValueError('Learning capacity slot changed')
        data = b'idle' if phase == 'idle' else f'{phase} {self.route or "-"} {stamp}'.encode()
        # A partial write or a parent exit must not damage the last complete
        # record while the client still holds its descriptor. Write the other
        # half first, then select it with a single byte under capacity.lock.
        page = 1 - self.page
        with registry.private_file(self.path, os.O_RDWR) as writer:
            if not os.path.samestat(os.fstat(writer.fileno()), os.fstat(self.fd)):
                raise ValueError('Learning capacity slot changed')
            if (len(data) > _WIDTH or os.pwrite(writer.fileno(), data.ljust(_WIDTH), 1 + page * _WIDTH) != _WIDTH
                    or os.pwrite(writer.fileno(), bytes([page]), 0) != 1):
                raise OSError('Incomplete Learning capacity slot')
            self.page = page
        self.running = phase == 'running'

    def yield_slot(self):
        # A waiter yielding to a user or provider hold must not block peers.
        if self.arrival is not None:
            with registry.lock('capacity.lock', blocking=True):
                self._write('idle')

    def check(self, route, advice):
        with registry.lock('capacity.lock', blocking=True):
            now = time.monotonic_ns()
            if self.arrival is None:
                self.arrival = now
            self.route = route
            if advice.delay_ms:
                self._write('idle')
                return advice.basis
            occupied = []
            for path in self.path.parent.iterdir():
                if path == self.path or not _NAME.fullmatch(path.name):
                    continue
                entry = _entry(path)
                if entry is None:
                    continue
                phase, other, stamp = entry
                if phase.startswith('provider_'):
                    if now < stamp and priority.conflicts({route}, {other}):
                        self._write('idle')
                        return phase
                elif phase == 'running' or (not self.running and (stamp, path.name) < (self.arrival, self.path.name)):
                    occupied.append({other})
            if not available({route}, occupied, advice.limit):
                self._write('waiting', self.arrival)
                return 'provider_capacity'
            self._write('running', self.arrival)
            return None

    def backoff(self, basis):
        """Bridge the period before this job can commit its timing receipts."""
        from scripts.learning_scheduler import RETRY_DELAYS, WATCH_INTERVAL_SECONDS

        duration = RETRY_DELAYS[0] if basis == 'provider_throttled' else WATCH_INTERVAL_SECONDS
        with registry.lock('capacity.lock', blocking=True):
            self._write(basis, time.monotonic_ns() + duration * 1_000_000_000)

    def close(self):
        # Never turn a delivered result into a retry if cleanup fails.
        try:
            info = os.fstat(self.fd)
            self.file.close()
            with registry.lock('capacity.lock', blocking=True):
                if os.path.samestat(info, self.path.lstat()):
                    _entry(self.path)
        except (OSError, ValueError):
            pass
