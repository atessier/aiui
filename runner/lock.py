"""One runner at a time: a lock file that says whose it is and since when.

The system lets go of the lock when its process ends, however it ends. What is left then in the file is cleared by the next
start, and so is a lock that is older than any run may take: the runner's own watchdog (__main__.py) has ended that one before.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import time

import runner.log as log

AFTER_S = 5 * 60                    # over the time limit of a run, when a lock is cleared


class Held(Exception):
    """Another process has it: `pid` and `since` (a time stamp), None if its file does not say."""

    def __init__(self, pid=None, since=None):
        super().__init__("locked")
        self.pid, self.since = pid, since


def _try(f) -> bool:
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _said(f):
    """(pid, since) in the file, (None, None) if there is nothing."""
    f.seek(0)
    try:
        said = json.loads(f.read())
        return int(said["pid"]), float(said["at"])
    except (ValueError, KeyError, TypeError):
        return None, None


def _alive(pid) -> bool:
    try:
        os.kill(pid, 0)             # asks only
    except ProcessLookupError:
        return False
    except OSError:                 # it is there, and somebody else's
        return True
    return True


@contextlib.contextmanager
def hold(folder, limit_s, clock=time.time):
    """Have the lock meanwhile. `limit_s`: the most that a run may take. Raises Held."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    f = _take(folder, limit_s, clock)
    try:
        yield
    finally:
        f.truncate(0)
        f.close()


def _take(folder, limit_s, clock):
    path = folder / "lock"
    with open(folder / "lock.guard", "a") as guard:         # of two starts at once, one looks at a time
        fcntl.flock(guard, fcntl.LOCK_EX)
        f = open(path, "a+")        # noqa: SIM115  open as long as it is held
        free, (pid, since) = _try(f), _said(f)
        age = clock() - since if pid else 0
        old = bool(pid) and age > limit_s + AFTER_S
        if not free and not old and (not pid or _alive(pid)):
            f.close()
            raise Held(pid, since)
        if pid:
            log.say("lock cleared", pid=pid, held_s=round(age), reason="older than the time limit" if not free and old
                    else "its process is gone")
        if not free:                # another file: whoever has the old one keeps that, and nobody asks for it
            f.close()
            path.unlink()
            f = open(path, "a+")    # noqa: SIM115
            if not _try(f):
                f.close()
                raise Held()
        f.truncate(0)
        f.write(json.dumps({"pid": os.getpid(), "at": clock()}))
        f.flush()
        return f
