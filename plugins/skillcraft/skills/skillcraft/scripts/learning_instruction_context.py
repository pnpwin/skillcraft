"""Bounded instruction reads and lossless text-only review inputs."""

import os
import re
import stat

from scripts.utils import FRONTMATTER


SHORT_SKILL_BYTES = 48_000
TASK_SKILL_BYTES = 160_000
TASK_CATALOG_BODY_BYTES = 192_000
TASK_REVIEW_BYTES = 256_000
_HEADER_BYTES = 8192
_HEADER = re.compile(FRONTMATTER.pattern.encode('ascii'), FRONTMATTER.flags & ~re.UNICODE)


def long_skill_header(path):
    """Read only a bounded prefix, accepting a closed frontmatter block."""
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f'Learning file must be a regular file: {path}')
        prefix = stream.read(_HEADER_BYTES)
    match = _HEADER.match(prefix)
    if not match or not match[0].endswith(b'\n'):
        return None
    return match[0]


def exact_replacement(before, after):
    """Represent the candidate as one splice using Unicode character offsets."""
    start = 0
    for left, right in zip(before, after):
        if left != right:
            break
        start += 1
    before_end, after_end = len(before), len(after)
    while before_end > start and after_end > start and before[before_end - 1] == after[after_end - 1]:
        before_end -= 1
        after_end -= 1
    return {'start': start, 'end': before_end, 'text': after[start:after_end]}


def replace_normalized_text(raw, start, end, replacement):
    """Apply LF-normalized offsets without changing line endings outside the edit."""
    for newline in re.finditer(r'\r\n', raw):
        if newline.start() >= end:
            break
        if newline.start() < start:
            start += 1
        end += 1
    newline = re.search(r'\r\n?|\n', raw[start:end]) or re.search(r'\r\n?|\n', raw)
    if newline:
        replacement = replacement.replace('\n', newline[0])
    return raw[:start] + replacement + raw[end:]
