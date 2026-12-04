"""End the process without running Windows' DLL unload step.

A normal Windows exit unloads every DLL, and `Processing.NDI.Lib` can wait
there forever for a thread Windows has already ended. The stuck process
keeps its memory and network sockets and cannot be killed until a reboot
(`docs/NDI_OPEN_BUGS.md` section 2). `os._exit` runs the same unload step,
so it hangs too. `TerminateProcess` on ourselves skips it.

Call this only after the application has finished its own shutdown.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from typing import NoReturn

LOGGER = logging.getLogger(__name__)

DEFAULT_THREAD_JOIN_TIMEOUT_SECONDS = 10.0


def exit_without_dll_unload(
    exit_code: int,
    *,
    join_timeout: float = DEFAULT_THREAD_JOIN_TIMEOUT_SECONDS,
) -> NoReturn:
    """Exit with `exit_code`, skipping DLL unload on Windows.

    Does first what a normal exit would have done for the app's own work:
    waits (up to `join_timeout` in total) for non-daemon threads, then
    flushes logging and the standard streams. `atexit` handlers do not run.
    Elsewhere than Windows this is an ordinary `sys.exit`.
    """
    if sys.platform != "win32":
        sys.exit(exit_code)
    _join_non_daemon_threads(join_timeout)
    logging.shutdown()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (AttributeError, OSError, ValueError):
            pass  # no console (pythonw), or already closed
    try:
        _terminate_current_process(exit_code)
    except (ImportError, OSError) as exc:
        # `ctypes` can be refused by Windows application control. A normal
        # exit may hang, but it is all that is left.
        print(f"could not terminate the process directly: {exc}", file=sys.stderr)
    sys.exit(exit_code)


def _join_non_daemon_threads(timeout: float) -> None:
    deadline = time.monotonic() + timeout
    current = threading.current_thread()
    for thread in threading.enumerate():
        if thread is current or thread.daemon:
            continue
        thread.join(max(0.0, deadline - time.monotonic()))
        if thread.is_alive():
            LOGGER.warning("exiting with thread %s still running", thread.name)


def _terminate_current_process(exit_code: int) -> None:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # The argument types matter: the current-process pseudo-handle is -1, and
    # passed as a plain int it can be truncated, which fails silently and
    # leaves the process to exit normally, into the hang.
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    if not kernel32.TerminateProcess(wintypes.HANDLE(-1), exit_code & 0xFFFFFFFF):
        raise ctypes.WinError(ctypes.get_last_error())
