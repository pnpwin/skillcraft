"""Runner-side admission for automatically scheduled Learning model requests."""
import argparse
from contextlib import contextmanager, nullcontext
import os
from pathlib import Path
import re
import socket
import sys
import time


class DispatchDenied(ValueError):
    """The scheduler did not admit a native request."""


def _channel(arguments):
    if not arguments:
        return None
    match = re.fullmatch(r'--learning-dispatch-fd=([0-9]{1,10})', arguments[0])
    if len(arguments) != 1 or match is None:
        raise ValueError('Expected one --learning-dispatch-fd=N after the request path')
    fd = int(match[1])
    if not 3 <= fd <= 2**31 - 1:
        raise ValueError('Invalid Learning dispatch descriptor')
    try:
        os.set_inheritable(fd, False)
        channel = socket.socket(fileno=fd)
        try:
            if channel.family != socket.AF_UNIX or channel.type != socket.SOCK_STREAM:
                raise OSError('Expected a local stream socket')
            channel.getpeername()
            channel.setblocking(True)
        except BaseException:
            channel.close()
            raise
    except OSError as error:
        raise ValueError('Invalid Learning dispatch channel') from error
    return channel


@contextmanager
def runner_cli(description, argv=None):
    arguments = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(description=description,
                                     usage='%(prog)s request [--learning-dispatch-fd=N]')
    parser.add_argument('request', type=Path)
    parsed = parser.parse_args(arguments[:1])
    try:
        channel = _channel(arguments[1:])
    except ValueError as error:
        parser.error(str(error))
    with channel if channel is not None else nullcontext():
        yield parsed.request, channel


def wait_for_dispatch(channel, provider_digest=None):
    """Wait for one grant and return the time to exclude from the run budget."""
    if channel is None:
        return 0
    digest = provider_digest or ''
    if digest and re.fullmatch(r'[0-9a-f]{64}', digest) is None:
        raise DispatchDenied('Invalid Learning dispatch provider digest')
    started = time.monotonic()
    try:
        channel.sendall(f'?{digest}\n'.encode('ascii'))
        if channel.recv(1) == b'+':
            return time.monotonic() - started
    except OSError as error:
        raise DispatchDenied('Learning dispatch was not granted') from error
    raise DispatchDenied('Learning dispatch was not granted')
