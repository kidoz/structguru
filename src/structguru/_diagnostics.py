"""Best-effort bounded diagnostics, independent of the logging pipeline."""

from __future__ import annotations

import importlib
import os
import select
import sys
import threading
import warnings
from collections.abc import Callable

# Identity of the default display hook, captured before tests install catchers.
_SHOWWARNMSG_IMPL = getattr(warnings, "_showwarnmsg_impl", None)


def _warn(message: str, *, stacklevel: int) -> None:
    """Issue a diagnostic ``UserWarning`` that never interrupts or stalls the caller.

    Diagnostics must not make logging fail. When a warnings filter turns the
    warning into an exception (``-W error``), the exception is reported through
    ``sys.unraisablehook`` instead, as CPython reports errors it cannot raise.
    ``stacklevel`` counts from the caller of this function.

    The warning cannot stall the caller on stderr either. A catcher on this
    thread, or a replaced ``showwarning``, receives it as usual. Otherwise the
    text is written when stderr can accept it; a write that does not finish
    quickly is left to a daemon. A full stderr drops the diagnostic instead:
    ``warnings.warn`` holds the process-wide warnings lock while it waits
    there, and every later diagnostic, including the one reporting a stalled
    sink, would wait for that lock.
    """
    if _warning_is_intercepted():
        try:
            warnings.warn(message, stacklevel=stacklevel + 1)
        except Exception as exc:  # noqa: BLE001 - diagnostics must never break logging
            importlib.import_module("structguru._rust").report_unraisable(exc)
        return
    if _stderr_is_writable() is False:
        return
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.warn(message, stacklevel=stacklevel + 1)
    except Exception as exc:  # noqa: BLE001 - diagnostics must never break logging
        importlib.import_module("structguru._rust").report_unraisable(exc)
        return
    for item in caught:
        _write_warning_nonblocking(item)


def _warn_from_native(message: str, stacklevel: int) -> None:
    """Issue a diagnostic raised by the native dispatcher (a drop or a sink error).

    ``stacklevel`` counts from the Python frame that called into the native
    dispatcher; this function and [`_warn`] add one frame each.
    """
    _warn(message, stacklevel=stacklevel + 1)


def _warnings_are_recorded() -> bool:
    """Return whether the active catcher stores warnings instead of displaying them."""
    get_context = getattr(warnings, "_get_context", None)
    if get_context is not None and getattr(get_context(), "log", None) is not None:
        # Context-aware catch_warnings (free-threaded builds, and 3.14+ with
        # -X context_aware_warnings) records into a context variable.
        return True
    impl = getattr(warnings, "_showwarnmsg_impl", None)
    return _SHOWWARNMSG_IMPL is not None and impl is not _SHOWWARNMSG_IMPL


def _warning_is_intercepted() -> bool:
    """Return whether a catcher or a replaced ``showwarning`` receives the warning."""
    if _warnings_are_recorded():
        return True
    original_show = getattr(warnings, "_showwarning_orig", None)
    return original_show is not None and warnings.showwarning is not original_show


# A full stderr must not add another stall on top of the sink timeout. A healthy
# stderr accepts a short diagnostic well inside this bound; anything slower is
# left to a daemon so the caller can return.
_WARNING_WRITE_TIMEOUT = 0.05


def _stderr_is_writable() -> bool | None:
    """Return whether stderr can accept a write now.

    ``None`` means the stream has no pollable descriptor, or this platform
    cannot poll it. A duplicate is not used: ``dup`` shares the open-file
    description, so changing its blocking flag would change stderr itself and
    any stdout aliased onto the same pipe.
    """
    stream = sys.stderr
    if stream is None:
        return None
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        return None
    try:
        _readable, writable, _errors = select.select([], [fd], [], 0)
    except (OSError, ValueError):
        return None
    return fd in writable


def _write_bounded(action: Callable[[], object]) -> None:
    """Write a diagnostic without letting a stuck stream hold the caller.

    The write runs on a daemon. The caller waits only
    ``_WARNING_WRITE_TIMEOUT``. A stream that is still blocked after that keeps
    the daemon; this call returns.
    """
    finished = threading.Event()

    def write() -> None:
        try:
            action()
        except Exception:  # noqa: BLE001 - a diagnostic write must not surface later
            return
        finally:
            finished.set()

    try:
        threading.Thread(target=write, daemon=True).start()
    except RuntimeError:
        return
    finished.wait(_WARNING_WRITE_TIMEOUT)


def _write_warning_nonblocking(item: warnings.WarningMessage) -> None:
    """Display one warning without waiting on a full stderr pipe."""
    text = warnings.formatwarning(
        item.message, item.category, item.filename, item.lineno, item.line
    )
    stream = sys.stderr
    if stream is None:
        return
    # A pipe with no free space would block until a reader resumes. Drop the
    # diagnostic instead. ``None`` (no pollable fd) still attempts a bounded write.
    if _stderr_is_writable() is False:
        return

    def display() -> None:
        stream.write(text)
        flush = getattr(stream, "flush", None)
        if flush is not None:
            flush()

    _write_bounded(display)


def write_diagnostic(data: bytes) -> None:
    """Write sanitized bytes to fd 2 without waiting on a full pipe or Python stderr."""
    try:
        if not select.select([], [2], [], 0)[1]:
            return
    except (OSError, ValueError):
        # Windows select() supports sockets only. Bound the write below.
        pass
    # Another writer can fill the pipe between polling and writing. Avoid
    # changing O_NONBLOCK on a descriptor shared with the host application.
    _write_bounded(lambda: os.write(2, data))
