"""Relay a planning terminal without exposing Rex's descriptors to the child."""

import codecs
import errno
import fcntl
import os
import pty
import select
import signal
import subprocess
import sys
import termios
import time
import tty
from contextlib import ExitStack

from groundfactory.drivers import redact_secrets, secret_values
from groundfactory.rex import terminate_group


class _Filter:
    def __init__(self):
        self.decoder = codecs.getincrementaldecoder('utf-8')('replace')
        self.tail = ''
        self.secrets = secret_values(os.environ)

    def feed(self, raw):
        text = self.tail + self.decoder.decode(raw, final=not raw)
        # Never forward a prefix that could become a credential on the next read.
        text = redact_secrets(text)
        cut = len(text)
        if raw:
            for value in self.secrets:
                start = text.find(value[0], max(0, len(text) - len(value) + 1))
                while start >= 0:
                    if value.startswith(text[start:]):
                        cut = min(cut, start)
                        break
                    start = text.find(value[0], start + 1)
        self.tail = text[cut:]
        return text[:cut].encode()


def _hide_echo(stack, fd):
    if os.isatty(fd):
        original = termios.tcgetattr(fd)
        tty.setraw(fd, termios.TCSANOW)
        stack.callback(termios.tcsetattr, fd, termios.TCSANOW, original)


def _pty_read(master):
    try:
        return os.read(master, 8192)
    except OSError as exc:
        if exc.errno != errno.EIO:
            raise
        return b''  # last slave closed


def _write_output(data, deadline):
    fd = sys.stdout.fileno()
    while data:
        if not select.select([], [fd], [], max(0, deadline - time.monotonic()))[1]:
            raise TimeoutError('Terminal write timed out')
        data = data[os.write(fd, data):]


def _forward_output(master, outgoing, budget, deadline):
    data = _pty_read(master)
    if len(data) > budget:
        raise ValueError('Interactive output exceeded size limit')
    _write_output(outgoing.feed(data), deadline)
    return len(data)


def _relay(master, deadline):
    stdin = sys.stdin.fileno()
    incoming, outgoing = _Filter(), _Filter()
    pending = b''
    eof = False
    budget = 16 << 20
    while (left := deadline - time.monotonic()) > 0:
        inputs = [master] if eof or pending else [master, stdin]
        reads, writes, _ = select.select(inputs, [master] if pending else [], [], left)
        if master in reads:
            size = _forward_output(master, outgoing, budget, deadline)
            budget -= size
            if not size:
                return
        if stdin in reads:
            data = os.read(stdin, 8192)
            eof = not data
            pending = incoming.feed(data) + (b'\x04' if eof else b'')
        if writes:
            pending = pending[os.write(master, pending):]
    raise TimeoutError('Interactive turn timed out')


def _stop(signum, _frame):
    raise SystemExit(128 + signum)


def run_terminal(cmd, timeout):
    deadline = time.monotonic() + timeout
    with ExitStack() as stack:
        master, slave = pty.openpty()
        stack.callback(os.close, master)
        with os.fdopen(slave, 'rb') as terminal:
            termios.tcsetwinsize(slave, termios.tcgetwinsize(0) if os.isatty(0) else (24, 80))
            _hide_echo(stack, 0)
            launcher = [sys.executable, '-m', 'groundfactory.terminal', *cmd]
            proc = subprocess.Popen(launcher, stdin=terminal, stdout=terminal, stderr=terminal, start_new_session=True)
        stack.callback(terminate_group, proc)
        for sig in (signal.SIGHUP, signal.SIGTERM):
            stack.callback(signal.signal, sig, signal.signal(sig, _stop))
        fd = sys.stdout.fileno()
        stack.callback(os.set_blocking, fd, os.get_blocking(fd))
        os.set_blocking(fd, False)
        os.set_blocking(master, False)
        try:
            _relay(master, deadline)
            return proc.wait(timeout=max(0, deadline - time.monotonic()))
        except (TimeoutError, subprocess.TimeoutExpired):
            return 124


if __name__ == '__main__':
    # Become the controlling process of the *private* terminal, so that even
    # a TUI opening /dev/tty goes through the relay. No Python fork callback.
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    os.execv(sys.argv[1], sys.argv[1:])
