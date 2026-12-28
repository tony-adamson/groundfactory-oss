"""Bounded reads from regular files, including untrusted artifact paths."""

import os
import stat
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def regular_file(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('Expected regular file')
        yield stream


def read_bounded(path: Path, limit: int) -> bytes:
    with regular_file(path) as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f'File exceeds size limit ({limit} bytes)')
    return data
