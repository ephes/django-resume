"""Child processes and rendezvous for tests, independent of machine load.

A slow machine must not fail a test. Tests therefore wait for something that
happens, or for the other side to end without it, and never for a length of time
that is "surely enough". ``HANG_GUARD`` only ends a real deadlock.
"""

import multiprocessing
import subprocess
import sys
import time

HANG_GUARD = 120


def process_context():
    """Start children from a clean helper process that has Django loaded.

    As with ``spawn``, a child shares no state, threads or database connections
    with the test process. It only skips importing Django again.
    """
    if "forkserver" not in multiprocessing.get_all_start_methods():
        return multiprocessing.get_context("spawn")
    context = multiprocessing.get_context("forkserver")
    context.set_forkserver_preload(["tests.forkserver_preload"])
    return context


def wait_for(event, ended):
    """Wait for ``event``; fail as soon as ``ended()`` says it cannot come."""
    for _ in range(HANG_GUARD * 10):
        if event.wait(0.1):
            return
        if ended():
            assert event.is_set(), "the other side ended before the expected event"
            return
    raise AssertionError("deadlock: the expected event never came")


def ended(process):
    return lambda: not process.is_alive()


def join(process):
    process.join(HANG_GUARD)
    assert not process.is_alive(), "deadlock: the child process never ended"


def observed_lock(lock_class, blocked):
    """A ``FileLock`` class that reports when another holder makes it wait."""
    from filelock import Timeout

    class ObservedLock(lock_class):
        def acquire(self, timeout=None, **kwargs):
            try:
                return super().acquire(timeout=0, **kwargs)
            except Timeout:
                blocked.set()
                return super().acquire(timeout=timeout, **kwargs)

    return ObservedLock


def hold_lock_code(lock, ready):
    """Code of a process that holds ``lock`` until somebody kills it.

    ``ready`` exists while it holds the lock, and still does after a kill.
    """
    return (
        "import fcntl, pathlib, time; "
        f"f = open({str(lock)!r}, 'w'); fcntl.flock(f, fcntl.LOCK_EX); "
        f"ready = pathlib.Path({str(ready)!r}); ready.touch(); "
        f"time.sleep({HANG_GUARD}); ready.unlink()"
    )


def assert_lock_holder_was_killed(lock, ready):
    """The kernel frees the lock when the holder is gone, a moment after SIGKILL."""
    import fcntl

    deadline = time.monotonic() + HANG_GUARD
    with open(lock) as stream:
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                assert time.monotonic() < deadline, "the lock holder is still alive"
                time.sleep(0.01)
    assert ready.exists(), "the lock holder ended by itself"


def run_python_with_cpu_limit(code, seconds):
    """Run ``code`` in a child that may use ``seconds`` of CPU time.

    Unlike a wall-clock limit this measures the work done, not how long the
    child waited for a processor.
    """
    limit = (
        "try:\n"
        "    import resource\n"
        "except ImportError:\n"  # Windows; the hang guard remains.
        "    pass\n"
        "else:\n"
        f"    resource.setrlimit(resource.RLIMIT_CPU, ({seconds}, {seconds}))\n"
    )
    subprocess.run(
        [sys.executable, "-c", limit + code],
        timeout=HANG_GUARD,
        check=True,
        capture_output=True,
    )
