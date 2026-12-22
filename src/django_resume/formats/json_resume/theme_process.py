"""Run npm and the theme renderer with limits on time and captured output.

A command runs in its own process group with a minimal environment, in a
directory pinned by its descriptor. The group is killed when the command ends.
Rendering also limits the size of written files; npm keeps inherited limits.
"""

import math
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from django.conf import settings

from . import theme_files
from .theme_errors import JsonResumeThemeError

_READER_JOIN_TIMEOUT = 1.0


class _OutputLimitExceeded(RuntimeError):
    def __init__(self, stream_name: str):
        super().__init__(stream_name)
        self.stream_name = stream_name


class _CapturedProcess:
    def __init__(self, returncode: int, stdout: str, stderr: str):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def byte_limit(name: str, default: int) -> int:
    value = getattr(settings, name, default)
    if type(value) is not int or not 1 <= value <= sys.maxsize:
        raise JsonResumeThemeError(f"{name} must be a positive bounded integer")
    return value


def _trampoline_python() -> str:
    """Interpreter that starts theme processes in the pinned working directory.

    Embedded WSGI hosts (uWSGI, mod_wsgi) may report their own binary or an
    empty string as ``sys.executable``; such deployments set
    ``DJANGO_RESUME_JSON_RESUME_PYTHON`` to a real Python interpreter.
    """
    configured = getattr(settings, "DJANGO_RESUME_JSON_RESUME_PYTHON", None)
    candidate = sys.executable if configured is None else configured
    path = os.fspath(candidate) if isinstance(candidate, (str, os.PathLike)) else None
    if (
        not isinstance(path, str)
        or not path
        or not os.path.isabs(path)
        or not os.path.isfile(path)
        or not os.access(path, os.X_OK)
    ):
        raise JsonResumeThemeError(
            "DJANGO_RESUME_JSON_RESUME_PYTHON must name an absolute, executable "
            "Python interpreter (sys.executable is not usable here)"
        )
    # An explicit setting is trusted (e.g. /usr/libexec/platform-python); only
    # the implicit sys.executable fallback is checked for a Python-like name.
    name = os.path.basename(path).lower()
    if configured is None and not name.startswith(("python", "pypy")):
        raise JsonResumeThemeError(
            "sys.executable is not a Python interpreter "
            f"({name!r}); set DJANGO_RESUME_JSON_RESUME_PYTHON"
        )
    return path


def process_limits(timeout: float) -> tuple[float, int]:
    try:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ValueError("invalid timeout")
        admitted = float(timeout)
        if not math.isfinite(admitted) or not 0 < admitted <= threading.TIMEOUT_MAX:
            raise ValueError("invalid timeout")
    except (ValueError, TypeError, OverflowError) as exc:
        raise JsonResumeThemeError(
            "Command timeout must be positive, finite and bounded"
        ) from exc
    # Fail before cache locks, staging copies or any child process.
    _trampoline_python()
    return admitted, byte_limit(
        "DJANGO_RESUME_JSON_RESUME_PROCESS_OUTPUT_MAX_BYTES", 200_000
    )


def run_process(
    command: list[str],
    *,
    cwd: Path,
    timeout: float,
    file_size_limit: int | None = None,
):
    theme_files.check_cache_authority()
    env = _minimal_env()
    timeout, max_output_bytes = process_limits(timeout)
    try:
        directory = theme_files.open_directory(cwd.absolute())
        try:
            theme_files.check_cache_authority()
            pinned_command = [
                "." + arg[len(str(cwd)) :]
                if arg == str(cwd) or arg.startswith(str(cwd) + os.sep)
                else arg
                for arg in command
            ]
            # A tiny exec trampoline uses public fchdir/pass_fds APIs. macOS
            # cannot chdir through /dev/fd; preexec_fn is unsafe with threads.
            launch = [
                _trampoline_python(),
                "-c",
                "import os, sys\n"
                "fd = int(sys.argv[1])\n"
                "if sys.argv[2]:\n"
                "    import resource\n"
                "    limit = int(sys.argv[2])\n"
                "    inherited, _ = resource.getrlimit(resource.RLIMIT_FSIZE)\n"
                "    if inherited != resource.RLIM_INFINITY:\n"
                "        limit = min(limit, inherited)\n"
                "    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))\n"
                "os.fchdir(fd)\n"
                "os.close(fd)\n"
                "os.execvpe(sys.argv[3], sys.argv[3:], os.environ)",
                str(directory),
                "" if file_size_limit is None else str(file_size_limit),
                *pinned_command,
            ]
            process = subprocess.Popen(
                launch,
                pass_fds=(directory,),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **_process_group_kwargs(),
            )
        finally:
            os.close(directory)
        started_threads: list[threading.Thread] = []
        reaped = False
        stop = threading.Event()
        try:
            assert process.stdout is not None
            assert process.stderr is not None
            stdout = bytearray()
            stderr = bytearray()
            output_error: list[_OutputLimitExceeded] = []
            reader_errors: list[str] = []

            def read_stream(stream, buffer: bytearray, stream_name: str) -> None:
                try:
                    while True:
                        chunk = stream.read(8192)
                        if not chunk:
                            return
                        buffer.extend(chunk)
                        if len(buffer) > max_output_bytes:
                            output_error.append(_OutputLimitExceeded(stream_name))
                            stop.set()
                            return
                except Exception:
                    # Never expose stream content or accept truncated evidence.
                    reader_errors.append(stream_name)
                    stop.set()

            threads = [
                threading.Thread(
                    target=read_stream,
                    args=(process.stdout, stdout, "stdout"),
                    daemon=True,
                ),
                threading.Thread(
                    target=read_stream,
                    args=(process.stderr, stderr, "stderr"),
                    daemon=True,
                ),
            ]
            for thread in threads:
                thread.start()
                started_threads.append(thread)
            _wait_process_exit(process, timeout, stop)
            # Reserve the leader PID/group identity until all owned work is killed.
            _terminate_process_tree(process)
            returncode = process.wait(timeout=_READER_JOIN_TIMEOUT)
            reaped = True
            if not _join_reader_threads(threads):
                raise JsonResumeThemeError(
                    "Command output streams did not close after child process exited"
                )
            if reader_errors:
                raise JsonResumeThemeError("Command output could not be read")
            if output_error:
                stream_name = output_error[0].stream_name
                raise JsonResumeThemeError(
                    f"Command {stream_name} exceeded maximum size of "
                    f"{max_output_bytes} bytes"
                )
            _close_process_streams(process)
            return _CapturedProcess(
                returncode=returncode,
                stdout=stdout.decode("utf-8", errors="replace"),
                stderr=stderr.decode("utf-8", errors="replace"),
            )
        except BaseException:
            # Ownership starts at Popen, including partial reader startup and
            # interruptions. Attempt every cleanup step, preserving the cause.
            for cleanup in (
                lambda: None if reaped else _terminate_process_tree(process),
                lambda: None if reaped else _wait_after_terminate(process),
                lambda: _close_process_streams(process),
                lambda: _join_reader_threads(started_threads),
            ):
                try:
                    cleanup()
                except BaseException:
                    pass
            raise
    except subprocess.TimeoutExpired as exc:
        raise JsonResumeThemeError(
            f"Command timed out after {timeout:g} seconds"
        ) from exc
    except OSError as exc:
        raise JsonResumeThemeError(f"Could not run command: {exc}") from exc


def _wait_process_exit(process, timeout: float, stop: threading.Event) -> None:
    if os.name == "nt":
        process.wait(timeout=timeout)
        return
    deadline = time.monotonic() + timeout
    while not stop.is_set():
        if _leader_exited(process):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(process.args, timeout)
        time.sleep(min(0.01, remaining))


def _process_group_kwargs() -> dict:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def _terminate_process_tree(process) -> None:
    if os.name == "nt":
        if process.poll() is None:
            process.kill()
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except PermissionError:
        # Darwin killpg1 excludes zombies, returning EPERM when no signalable
        # live member remains. Only accept it after observing our leader's exit
        # (unreaped via waitid; poll() reaps it on macOS without os.waitid), and
        # never hide a live leader's failure.
        # https://github.com/apple-oss-distributions/xnu/blob/main/bsd/kern/kern_sig.c
        if sys.platform == "darwin" and _leader_exited(process):
            return
        raise


def _leader_exited(process) -> bool:
    waitid = getattr(os, "waitid", None)
    if waitid is None:
        # CPython before 3.13 on macOS lacks os.waitid. Fall back to poll(),
        # which reaps the leader; the group ID stays reserved while any member
        # remains, so the following group SIGKILL still targets owned work.
        return process.poll() is not None
    # WNOWAIT observes exit without releasing the process-group identity.
    return (
        waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None
    )


def _wait_after_terminate(process) -> None:
    try:
        process.wait(timeout=_READER_JOIN_TIMEOUT)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=_READER_JOIN_TIMEOUT)


def _close_process_streams(process) -> None:
    for stream in (process.stdout, process.stderr):
        if stream is None:
            continue
        try:
            stream.close()
        except OSError:
            pass


def _join_reader_threads(threads: list[threading.Thread]) -> bool:
    for thread in threads:
        thread.join(timeout=_READER_JOIN_TIMEOUT)
    return not any(thread.is_alive() for thread in threads)


def _minimal_env() -> dict[str, str]:
    env = {"PATH": os.environ.get("PATH", "")}
    for key in ("SYSTEMROOT", "SystemRoot", "WINDIR"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def bounded_error(prefix: str, completed) -> str:
    stderr = (completed.stderr or "").strip()
    stdout = (completed.stdout or "").strip()
    detail = stderr or stdout or f"exit status {completed.returncode}"
    if len(detail) > 2000:
        detail = f"{detail[:2000]}..."
    return f"{prefix}: {detail}"
