"""Caller-thread hooks and submission to the configured logging destinations."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from structguru import _runtime
from structguru._generation import _RuntimeState
from structguru._levels import METHOD_LEVELS
from structguru.settings import _MAX_LEVELNO

_hook_depth = threading.local()


def _in_hook() -> bool:
    """Return whether this thread is running a metric, Sentry, or stream hook."""
    return getattr(_hook_depth, "count", 0) > 0


@contextmanager
def _hook_scope() -> Iterator[None]:
    """Run a logging hook that may itself log.

    A metric, Sentry, or stream hook that logs would re-enter the slow path
    for its own record, and so on up to the recursion limit, writing a record
    each time with no diagnostic. A record logged inside a hook skips the
    hooks, as one logged inside a callable sink skips callable delivery.
    """
    _hook_depth.count = getattr(_hook_depth, "count", 0) + 1
    try:
        yield
    finally:
        _hook_depth.count -= 1


def has_exception(exc_info: Any) -> bool:
    """Recognize logging controls without asking an exception for its truth value."""
    return (
        exc_info is True
        or isinstance(exc_info, BaseException)
        or (isinstance(exc_info, tuple) and len(exc_info) == 3)
    )


def notify_metrics(
    method: str,
    message: str,
    fields: dict[str, Any],
    runtime: _RuntimeState | None = None,
) -> None:
    """Invoke the configured metric processor for a kept record.

    Called on the caller's thread (never the writer thread) with a
    pre-``EventRenamer``-shaped event dict, matching what ``MetricProcessor``
    sees on the standard path. The message always occupies ``"event"``, as in
    ``notify_sentry``: a user field by that name renders natively but must
    not change which metrics fire. No-op when no processor is configured, or
    for a record logged inside a hook; hook errors are swallowed — metrics
    must never break logging.
    """
    state = runtime or _runtime.current_runtime()
    if state is None or state.metric_processor is None or _in_hook():
        return
    event_dict = {"event": message, **fields}
    if "event" in fields:
        event_dict["event"] = message
    try:
        with _hook_scope():
            state.metric_processor(None, method, event_dict)
    except Exception:  # noqa: BLE001 - hooks must never break logging
        pass


def notify_sentry(
    method: str,
    redacted_line: str,
    exc_info: Any = None,
    runtime: _RuntimeState | None = None,
) -> None:
    """Invoke the configured Sentry processor with the redacted rendered event.

    Mirrors ``notify_metrics``. By default ``exc_info`` is only a boolean
    presence marker; hooks receive the original exception only when their
    ``capture_raw_exceptions`` attribute is explicitly true. Field values and
    the message are reconstructed from the JSON produced by the Rust renderer,
    guaranteeing that key and pattern redaction runs before third-party export.
    No-op for a record logged inside a hook. Hook errors are swallowed —
    Sentry must never break logging.
    """
    state = runtime or _runtime.current_runtime()
    if state is None or state.sentry_processor is None or _in_hook():
        return
    try:
        rendered = json.loads(redacted_line)
    except (json.JSONDecodeError, TypeError):
        return
    # Reuse the sanitized record, including renderer-added and renamed keys.
    # Only the exception control below may supply exc_info to a processor.
    event_dict: dict[str, Any] = rendered
    event_dict["event"] = event_dict.pop("message", "")
    event_dict.pop("exc_info", None)
    from structguru.redaction import REDACTED_MARKER_KEY

    event_dict[REDACTED_MARKER_KEY] = True
    try:
        if exc_info is not None:
            event_dict["exc_info"] = (
                exc_info
                if getattr(state.sentry_processor, "capture_raw_exceptions", False) is True
                else has_exception(exc_info)
            )
        with _hook_scope():
            state.sentry_processor(None, method, event_dict)
    except Exception:  # noqa: BLE001 - hooks must never break logging
        pass


def render_and_enqueue(
    runtime: _RuntimeState,
    logger: str,
    level: str,
    message: str,
    bound: dict[str, Any],
    kwargs: dict[str, Any],
    contextvars: dict[str, Any],
    exception: Any,
    stack: str | None,
    created: float | None = None,
    levelno: int | None = None,
    exc_info: Any = None,
) -> None:
    """Merge, render, and submit one record to every configured destination.

    The writer merges ``bound``, ``kwargs`` (minus ``exc_info``/``stack_info``),
    and ``contextvars`` with the facade's semantics, adds ``exception`` as a
    field, redacts, timestamps (``created`` Unix seconds when given, otherwise
    the current time, cached per second), renders in the configured format,
    and pushes the line, all in one native call using the snapshot's
    compiled ``config``. The common production shape never builds a Python
    string; the line comes back only when a stream sink, callable sinks, or the
    Sentry hook need it.

    Callable sinks select and receive the record by ``levelno`` (a bridged
    stdlib record's own number) when given, otherwise by ``level``'s number.
    """
    writer = runtime.writer
    lease_id = _runtime._begin_submission()
    try:
        if runtime.fused and _runtime._callable_dispatcher.idle():
            outcome = writer.log(
                runtime.config,
                logger,
                level,
                message,
                bound,
                kwargs,
                contextvars,
                exception,
                stack,
                created,
            )
            if outcome:
                _runtime._note_enqueue_outcome(outcome)
            return None
        outcome, line, sentry_line = writer.log_capture(
            runtime.config,
            logger,
            level,
            message,
            bound,
            kwargs,
            contextvars,
            exception,
            stack,
            # A record logged inside a hook never reaches the Sentry hook, so
            # it needs no JSON copy.
            runtime.sentry_processor is not None and not _in_hook(),
            created,
        )
        if outcome:
            _runtime._note_enqueue_outcome(outcome)
            # A writer retired by configure/update/shutdown rejected the record: a
            # lifecycle boundary, counted by lifecycle_metrics(), not queue
            # overflow. No other destination receives it either.
            if outcome == _runtime._CLOSED:
                return
        # Dispatch before the stream hook. A stream can log recursively,
        # reconfigure, or change registrations. Its nested record must not
        # overtake this one in the callable queue.
        _runtime._callable_dispatcher.enqueue(
            line,
            # A stdlib level may be any int; the dispatcher takes a 64-bit one.
            METHOD_LEVELS.get(level, 20) if levelno is None else min(levelno, _MAX_LEVELNO),
            overflow=runtime.overflow,
            configured=runtime.settings.callable_sinks or (),
        )
        if runtime.stream_sink is not None and not _in_hook():
            try:
                with _hook_scope():
                    runtime.stream_sink.write(line)
            except Exception as exc:  # noqa: BLE001 - stream errors must never break logging
                _runtime._note_stream_error(exc)
        # Shutdown may have disabled logging inside the stream hook.
        if sentry_line is not None and _runtime.current_runtime() is not None:
            notify_sentry(
                level,
                sentry_line,
                exc_info=exc_info,
                runtime=runtime,
            )
    finally:
        _runtime._end_submission(lease_id)
