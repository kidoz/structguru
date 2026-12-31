"""Native extension access and logging runtime configuration.

Use ``configure`` to customize rendering, filtering, and sinks. Structured
fields are redacted and rendered in Rust, then handed to a background writer
thread for off-thread I/O.
"""

from __future__ import annotations

import atexit
import importlib
import io
import os
import sys
import threading
import traceback
from collections.abc import Callable
from dataclasses import replace
from types import TracebackType
from typing import Any, Unpack, cast

from structguru._diagnostics import _warn as _warn
from structguru._diagnostics import _warn_from_native as _warn_from_native
from structguru._diagnostics import write_diagnostic
from structguru._generation import _NativeWriter, _RustModule, build_generation
from structguru._generation import _RuntimeState as _RuntimeState
from structguru._native_dispatch import (
    CallableDispatcherProtocol,
    SubmissionLeaseProtocol,
    in_callback,
    new_dispatcher,
)
from structguru._native_env import autoconfigure_from_env
from structguru.settings import Settings, SettingsChanges, _level_number

# Outcome codes of the writer's fused ``log`` entry points (``Outcome`` in the
# extension): accepted, dropped by a full queue, rejected by a closed writer.
_ACCEPTED, _FULL, _CLOSED = 0, 1, 2


def _load_rust_module() -> _RustModule | None:
    try:
        module = importlib.import_module("structguru._rust")
    except ModuleNotFoundError as exc:
        if exc.name == "structguru._rust":
            return None
        raise
    return cast(_RustModule, module)


_RUST = _load_rust_module()
# Proxied writers keep the existing log/log_capture interception points used
# for lifecycle coordination. Do not bypass them through a forwarded method.
_NATIVE_WRITER_TYPE = _RUST._NativeStringWriter if _RUST is not None else None


def is_available() -> bool:
    """Return whether the native extension is loaded.

    Always ``True`` once the package has imported: a missing extension raises
    ``RuntimeError`` at import time. Kept for callers written against releases
    that could fall back to a pure-Python path.
    """
    return _RUST is not None


# -- native configuration ---------------------------------------------------


_state_lock = threading.Lock()
_runtime: _RuntimeState | None = None
_runtime_pid = os.getpid()
_retiring_writers: list[_NativeWriter] = []
_lifecycle_generation = 0


_callable_dispatcher: CallableDispatcherProtocol = new_dispatcher()
_NATIVE_DISPATCHER_TYPE = type(_callable_dispatcher)
_hooks_registered = False
_drop_count = 0
_stream_error_count = 0
# A callable sink that makes no progress for this long during flush() or
# shutdown() is abandoned with a warning instead of blocking the process.
# The same bound applies to the native writer's drain.
_CALLABLE_STALL_TIMEOUT = 10.0
_drop_lock = threading.Lock()
_lifecycle_rejected = 0


def _ensure_process() -> None:
    if _runtime_pid != os.getpid():
        _after_in_child()


def _flush_writers() -> list[_NativeWriter]:
    with _state_lock:
        candidates = [*_retiring_writers]
        if _runtime is not None:
            candidates.append(_runtime.writer)
    writers: list[_NativeWriter] = []
    for writer in candidates:
        if not any(writer is previous for previous in writers):
            writers.append(writer)
    return writers


def _untrack_writer(writer: _NativeWriter) -> None:
    with _state_lock:
        for index, retiring in enumerate(_retiring_writers):
            if retiring is writer:
                removed = _retiring_writers.pop(index)
                break
        else:
            return
    del removed


def _close_retired_writer(writer: _NativeWriter) -> None:
    try:
        _note_writer_abandoned(writer.close(stall_timeout=_CALLABLE_STALL_TIMEOUT))
    finally:
        _untrack_writer(writer)


def _begin_submission() -> SubmissionLeaseProtocol:
    return _callable_dispatcher._begin_submission()


def _end_submission(lease: SubmissionLeaseProtocol) -> None:
    lease.close()


def _wait_for_submissions(timeout: float) -> int:
    dispatcher = _callable_dispatcher
    target = dispatcher._submission_barrier()
    return dispatcher._wait_submissions(target, timeout)


def current_runtime() -> _RuntimeState | None:
    """Return the current immutable-by-convention runtime snapshot."""
    # Earlier child hooks must not enter inherited Python or native locks.
    # Logging resumes when our child hook publishes the fresh runtime.
    return _runtime if _RUST is not None and _runtime_pid == os.getpid() else None


def is_native_enabled() -> bool:
    """True when native mode is on and the extension is loaded."""
    return current_runtime() is not None


def set_level(level: str | int) -> None:
    """Adjust the native level threshold at runtime (per-process)."""
    global _runtime, _lifecycle_generation
    _ensure_process()
    threshold = _level_number(level)
    with _state_lock:
        if _runtime is not None:
            _runtime = replace(
                _runtime,
                level_threshold=threshold,
                settings=replace(_runtime.settings, level=level),
            )
            _lifecycle_generation += 1


def sensitive_keys() -> list[str] | None:
    """Custom redaction keys for native mode, or None for the defaults."""
    state = current_runtime()
    keys = state.settings.sensitive_keys if state is not None else None
    return list(keys) if keys is not None else None


def add_callable_sink(
    fn: Callable[[str], None],
    min_level: int = 0,
    *,
    level_callback: Callable[[str, int], None] | None = None,
) -> int:
    """Register a runtime callable sink and return its stable token.

    The sink is invoked with each rendered line on the dispatch thread.
    If the dispatch infrastructure is not running, it is started. Registration
    never replaces the active queue generation or waits for its backlog.
    """
    _ensure_process()
    token = _callable_dispatcher.add(
        fn, min_level, enabled=is_native_enabled(), level_callback=level_callback
    )
    _sync_callable_dispatcher(reconfigured=False)
    return token


def remove_callable_sink(token: int, *, finalizer: Callable[[], None] | None = None) -> bool:
    """Drain prior records, then remove exactly one runtime sink token.

    ``finalizer`` runs once no queued delivery references the sink; inside a
    sink callback that is on the worker after the last such delivery. A sink
    that stops returning is abandoned after ``_CALLABLE_STALL_TIMEOUT``, as in
    ``flush``.
    """
    _ensure_process()
    removed, abandoned = _callable_dispatcher.remove(
        token, finalizer=finalizer, stall_timeout=_CALLABLE_STALL_TIMEOUT
    )
    _note_abandoned(abandoned)
    return removed


def merge_fields(
    bound: dict[str, Any], kwargs: dict[str, Any], contextvars: dict[str, Any]
) -> dict[str, Any]:
    """Merge a record's field sources exactly as the fused native path does.

    ``bound`` first, then ``kwargs`` (overriding in place; ``exc_info`` and
    ``stack_info`` are never fields), then contextvars for keys still absent.
    Used only when a Python hook must see the merged mapping before rendering.
    """
    assert _RUST is not None
    return _RUST.merge_fields(bound, kwargs, contextvars)


def submit_plain(*args: Any, **kwargs: Any) -> int | None:
    """Submit an ordinary record natively, or return ``None`` for the slow path."""
    assert _RUST is not None
    return _RUST.submit_plain(*args, **kwargs)


def submit_stdlib(*args: Any, **kwargs: Any) -> Any:
    """Submit a stdlib record natively or return its prepared slow-path data."""
    assert _RUST is not None
    return _RUST.submit_stdlib(*args, **kwargs)


def build_exception_field(
    exc_info: Any,
    runtime: _RuntimeState | None = None,
) -> str | dict[str, Any] | None:
    """Build the ``exception`` field value for a native record.

    Returns the structured dict when ``structured_exceptions`` is enabled
    (matching ``structguru.exceptions.build_exception_dict`` exactly, or
    ``None`` when *exc_info* does not resolve); otherwise the formatted
    traceback string (matching ``format_exc_info``). Frame walking, locals
    capture, and ``repr`` are Python-owned — the native renderer only
    serializes the result.
    """
    state = runtime or current_runtime()
    if state is None:
        return format_exception(exc_info)
    if state.exception_config is None:
        return format_exception(exc_info, carets=state.exception_carets)

    from structguru.exceptions import build_exception_dict

    return build_exception_dict(exc_info, **state.exception_config)


def format_stack() -> str:
    """Format the caller's stack like structlog's ``StackInfoRenderer``.

    Matches ``structlog._frames._format_stack`` (the logging-style header, the
    trailing-newline strip) but skips *structguru* frames the way structlog
    skips its own, so the rendered stack ends at the user's calling frame
    instead of at structguru internals.
    """
    frame: Any = sys._getframe()
    while frame is not None:
        # Only the package itself: ``structguru_ext`` and friends are user code.
        module = frame.f_globals.get("__name__", "")
        if module != "structguru" and not module.startswith("structguru."):
            break
        frame = frame.f_back
    sio = io.StringIO()
    sio.write("Stack (most recent call last):\n")
    traceback.print_stack(frame, file=sio)
    stack = sio.getvalue()
    return stack[:-1] if stack.endswith("\n") else stack


def format_exception(exc_info: Any, *, carets: bool = True) -> str:
    """Format ``exc_info`` to a traceback string matching structlog's output.

    Accepts ``True`` (use the current exception), a ``BaseException`` instance,
    or a ``(type, value, tb)`` tuple. With ``carets=False`` the PEP 657
    position markers under each frame are omitted, which is what CPython
    prints when it runs without debug ranges.
    """
    if exc_info is True:
        exc_info = sys.exc_info()
    elif isinstance(exc_info, BaseException):
        exc_info = (type(exc_info), exc_info, exc_info.__traceback__)
    if not isinstance(exc_info, tuple) or len(exc_info) != 3 or exc_info[0] is None:
        return ""
    _exc_type, exc_value, exc_tb = exc_info
    if not isinstance(exc_value, BaseException):
        return ""
    tb = cast("TracebackType | None", exc_tb)
    if sys.version_info < (3, 13):
        formatted = _traceback_exception(type(exc_value), exc_value, tb)
    elif carets:
        return "".join(traceback.format_exception(type(exc_value), exc_value, tb)).rstrip("\n")
    else:
        formatted = traceback.TracebackException(type(exc_value), exc_value, tb, compact=True)
    if not carets:
        _drop_positions(formatted)
    return "".join(formatted.format()).rstrip("\n")


def _traceback_exception(
    exc_type: type[BaseException],
    exc_value: BaseException,
    exc_tb: TracebackType | None,
) -> traceback.TracebackException:
    """Build the full traceback chain without truth-testing exceptions.

    Before Python 3.13, ``TracebackException`` checks each exception's truth
    value while walking ``__cause__``, ``__context__``, and exception groups,
    so a false or truth-raising instance loses its chain or fails to format.
    Passing a seen set skips that walk; the chain is connected here with
    identity checks instead.
    """
    seen: set[int] = {id(exc_value)}

    def node(
        node_type: type[BaseException],
        value: BaseException,
        node_tb: TracebackType | None,
    ) -> traceback.TracebackException:
        result = traceback.TracebackException(node_type, value, node_tb, compact=True, _seen=seen)
        result.__cause__ = None
        result.__context__ = None
        result.exceptions = None
        return result

    root = node(exc_type, exc_value, exc_tb)
    pending: list[tuple[traceback.TracebackException, BaseException]] = [(root, exc_value)]
    while pending:
        formatted, value = pending.pop()
        cause_value = value.__cause__
        cause = None
        if cause_value is not None and id(cause_value) not in seen:
            cause = node(type(cause_value), cause_value, cause_value.__traceback__)
        context_value = None
        context = None
        if cause is None and not value.__suppress_context__:
            context_value = value.__context__
            if context_value is not None and id(context_value) not in seen:
                context = node(type(context_value), context_value, context_value.__traceback__)
        exceptions = None
        if isinstance(value, BaseExceptionGroup):
            exceptions = [
                node(type(member), member, member.__traceback__) for member in value.exceptions
            ]
            pending.extend(zip(exceptions, value.exceptions))
        formatted.__cause__ = cause
        formatted.__context__ = context
        formatted.exceptions = exceptions
        if cause is not None and cause_value is not None:
            pending.append((cause, cause_value))
        if context is not None and context_value is not None:
            pending.append((context, context_value))
    return root


def _drop_positions(formatted: traceback.TracebackException) -> None:
    """Rebuild every frame summary without column data so no carets render.

    ``TracebackException.format()`` derives the ``~~~^^^`` marker lines from
    each frame's ``colno``/``end_colno``. A ``traceback.FrameSummary``
    built without them, and with ``end_lineno`` collapsed onto ``lineno``, is
    exactly what CPython produces under ``PYTHONNODEBUGRANGES=1``, so the
    output matches that mode line for line. Walks the ``__cause__`` and
    ``__context__`` chain and exception-group members, which ``format()``
    renders through the same frame summaries.
    """
    pending = [formatted]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        current.stack = traceback.StackSummary.from_list(
            [
                traceback.FrameSummary(
                    frame.filename,
                    frame.lineno,
                    frame.name,
                    lookup_line=False,
                    locals=frame.locals,
                    line=frame.line,
                )
                for frame in current.stack
            ]
        )
        pending.extend(
            linked for linked in (current.__cause__, current.__context__) if linked is not None
        )
        pending.extend(current.exceptions or ())


def configure(settings: Settings | None = None, **changes: Unpack[SettingsChanges]) -> None:
    r"""Configure the native renderer and background writer.

    Replace configuration using defaults, environment, then explicit keywords.
    A supplied ``Settings`` object replaces the defaults/environment base. Keyword
    overrides still win, including explicit ``None``. Omitted settings do not carry
    over from a previous call; use ``update`` for incremental changes.
    Invalid settings leave the active runtime untouched. Reconfiguration replaces
    writers and resets sampling/rate-limit state. Sinks added with ``logger.add()``
    survive reconfiguration and are not included in ``get_config``.

    ``target`` selects the background writer's sink: ``"stdout"`` (default,
    12-factor), ``"null"`` (discard), or ``"memory"`` (inspection/tests).

    The output queue is bounded to 8192 records by default. ``overflow`` governs a
    full queue: ``"block"`` (default, no loss — the caller waits with the GIL
    released) or ``"drop"`` (drop the new record, count it, and emit a rate-limited
    warning; see ``writer_metrics``). Pass ``maxsize=0`` only to explicitly opt
    into an unbounded queue.

    ``max_record_nodes`` limits structured field conversion. ``max_record_bytes``
    limits field text and rendered output. A record exceeding either limit
    becomes a ``<record truncated>`` marker. ``max_context_bytes`` limits the
    JSON representation of propagated Celery context in each direction.

    ``sensitive_patterns`` is a list of regex source strings applied (in addition
    to key-based redaction) to the message, the logger, service, and stack text,
    every field key and string value at any depth, and integers by their decimal
    digits (a matching integer is emitted as the redacted string). Rust's ``regex`` engine
    guarantees linear-time matching and rejects backreferences and look-around:
    an unsupported pattern raises ``ValueError`` here, at setup time.
    ``pattern_replacement`` is the substitution text for pattern matches and
    supports capture-group expansion (``$1``, ``${name}``; ``$$`` for a literal
    ``$``), so look-behind-style patterns can be rewritten to preserve their
    prefix — e.g. pattern ``(password=)\S+`` with replacement
    ``$1[REDACTED]``. The group must wrap the prefix you want to keep, never
    the secret: ``password=(\S+)`` with ``$1[REDACTED]`` re-emits the secret.

    ``allow_backtracking_patterns=True`` opts patterns the linear engine
    rejects into a bounded backtracking engine instead, so look-around and
    backreferences work as written. The linear-time (no-ReDoS) guarantee no
    longer applies to those patterns; evaluation is capped by a backtrack
    limit, and a string whose evaluation exceeds it is redacted *entirely*
    (fail-closed) rather than emitted unchecked. Patterns the linear engine
    accepts still use it — only the exotic ones pay the backtracking cost.
    Prefer the capture-group rewrite where possible.

    ``sample_rate`` (0.0–1.0) and ``rate_limit_max``/``rate_limit_period`` add
    pre-render filters: dropped records cost zero rendering. The rate limiter
    keys on the formatted message, so a message that embeds a counter or an ID
    is never limited; its key table holds at most 8192 messages and evicts the
    least recently seen when full. ``sampled`` and
    ``rate_limited`` counters are reported separately from the writer's transport
    ``dropped`` counter (see ``writer_metrics``). ``sample_max_level``
    restricts sampling to records at or below that level (more severe records
    always pass) — the native analog of level-gated sampling.

    ``metric_processor`` is a structlog-style processor (e.g.
    ``structguru.metrics.MetricProcessor``) invoked for every *kept* record
    with ``(None, method, {"event": message, **fields})`` before rendering; the
    message stays in ``"event"`` even when a field has that name.
    Records dropped by level filtering, sampling, or rate limiting never reach
    it. Exceptions raised by the processor are swallowed.

    ``structured_exceptions=True`` renders the ``exception`` field as the
    structured dict produced by
    ``structguru.exceptions.build_exception_dict`` (with the
    ``exception_*`` knobs mirroring the processor's parameters,
    ``sensitive_keys`` reused for locals redaction, and ``sensitive_patterns``
    applied to each local's rendering prefix of up to
    ``exception_max_local_repr + 4096`` characters before display truncation) instead of
    the formatted traceback string.

    ``exception_carets=False`` omits the PEP 657 position markers (the
    ``~~~^^^`` lines under each frame) from formatted tracebacks. CPython
    computes them per frame while formatting, and on 3.11+ they are most of
    the cost of ``logger.exception()``; without them a traceback formats
    about five times faster. The output is what CPython itself prints under
    ``PYTHONNODEBUGRANGES=1``. The default keeps the markers so the field
    matches ``traceback.format_exception``; ``structured_exceptions=True``
    never renders them.

    ``format`` selects the renderer: ``"json"`` (default, production-friendly
    compact JSON) or ``"console"`` (colored, human-readable dev output in
    structguru's own stable format — not a structlog ``ConsoleRenderer`` clone).
    ``colors`` defaults to ``sys.stdout.isatty()`` in console mode; set it
    explicitly to override (ignored in JSON mode).

    ``file_path`` enables a native rotating-file sink (append mode). Defaults
    mirror ``logging.handlers.RotatingFileHandler``: ``file_max_bytes=50MB``,
    ``file_backup_count=5``. Set ``also_stdout=True`` to mirror output to both
    the file and stdout (e.g. container + persistent log).

    ``callable_sinks`` is a list of ``Callable[[str], None]`` invoked with each
    *rendered* line. They run on a dedicated daemon thread, one record at a time
    in callable queue order, including across reconfiguration. The queue
    is bounded by ``callable_queue_maxsize``; ``overflow="block"`` applies backpressure when
    full, while ``overflow="drop"`` drops and counts the callable delivery.
    Exceptions they raise are counted in ``callable_errors`` (see
    ``writer_metrics``) and reported by a rate-limited warning.
    Logs emitted inside these callbacks still reach the native writer but skip
    callable sinks, preventing feedback loops and worker self-deadlocks.

    Registers fork (``os.register_at_fork``) handlers so the background writer is
    respawned in forked children (gunicorn/celery prefork) instead of deadlocking.
    Buffered records are drained at interpreter exit by an ``atexit`` handler
    registered when structguru is imported, so ``atexit`` handlers registered
    later — even before this call — still log before that drain.
    """
    resolved = (
        Settings.from_env(**changes)
        if settings is None
        else Settings.from_mapping({**settings.to_mapping(), **changes})
    )
    _apply_settings(resolved)


def get_config() -> Settings | None:
    """Return the active settings, or ``None`` when logging is shut down.

    Collections are immutable snapshots; streams and callbacks retain their
    identity. Settings describe configured options, not queue contents, filter
    counters, stdlib bridge state, or sinks registered with ``logger.add()``.
    """
    state = current_runtime()
    return state.settings if state is not None else None


def update(**changes: Unpack[SettingsChanges]) -> None:
    """Change active settings without rereading environment variables.

    An empty update does nothing. A level-only update preserves writers, queues,
    and rate-limit state. Other updates replace runtime resources as configure
    does, retaining omitted options. Raise ``RuntimeError`` when unconfigured.
    """
    global _runtime, _lifecycle_generation
    while True:
        state = current_runtime()
        if state is None:
            msg = "logging is not configured; call configure() before update()"
            raise RuntimeError(msg)
        settings = Settings.from_mapping({**state.settings.to_mapping(), **changes})
        if not changes:
            return
        if changes.keys() <= {"level"}:
            with _state_lock:
                if _runtime is not state:
                    continue
                _runtime = replace(
                    state, settings=settings, level_threshold=_level_number(settings.level)
                )
                _lifecycle_generation += 1
                return
        if _apply_settings(settings, expected=state, reuse_path="file_path" not in changes):
            return


def _apply_settings(
    settings: Settings, *, expected: _RuntimeState | None = None, reuse_path: bool = False
) -> bool:
    """Build resources before publishing a snapshot; retry stale incremental updates."""
    global _runtime, _lifecycle_generation
    _ensure_process()
    if _RUST is None:
        msg = "native extension is not available"
        raise RuntimeError(msg)
    new_runtime = build_generation(
        _RUST, settings, _CALLABLE_STALL_TIMEOUT, reuse=expected if reuse_path else None
    )
    new_writer = new_runtime.writer
    with _state_lock:
        stale = expected is not None and _runtime is not expected
        old_runtime = _runtime
        if not stale:
            if old_runtime is not None:
                _retiring_writers.append(old_runtime.writer)
            _runtime = new_runtime
            _lifecycle_generation += 1
    if stale:
        _note_writer_abandoned(new_writer.close(stall_timeout=_CALLABLE_STALL_TIMEOUT))
        return False

    # Keep the previous writer usable until fallible dispatcher preparation
    # succeeds. Roll back only our own publication, never a newer configure().
    try:
        _sync_callable_dispatcher()
    except Exception:
        with _state_lock:
            # A level-only update replaces the snapshot but keeps our writer.
            # Roll it back with us, preserving that newer level; only a new
            # writer or shutdown transfers ownership to a different transition.
            active = _runtime
            restored = active is not None and active.writer is new_writer
            if restored:
                _runtime = old_runtime
                if old_runtime is not None and active is not new_runtime:
                    assert active is not None
                    _runtime = replace(
                        old_runtime,
                        level_threshold=active.level_threshold,
                        settings=replace(old_runtime.settings, level=active.settings.level),
                    )
                if not any(writer is new_writer for writer in _retiring_writers):
                    _retiring_writers.append(new_writer)
                _lifecycle_generation += 1
        _close_retired_writer(new_writer)
        if old_runtime is not None:
            if restored:
                _untrack_writer(old_runtime.writer)
            else:
                _close_retired_writer(old_runtime.writer)
        _sync_callable_dispatcher(reconfigured=False)
        raise
    if old_runtime is not None:
        _close_retired_writer(old_runtime.writer)

    _register_lifecycle_hooks()
    return True


def _sync_callable_dispatcher(*, reconfigured: bool = True) -> None:
    """Converge callable dispatch on the newest runtime generation.

    After configure(), update(), or shutdown() (``reconfigured``), the active
    queue generation is replaced or stopped, and the records queued before are
    drained, bounded by ``_CALLABLE_STALL_TIMEOUT``. After a sink registration
    dispatch only converges: nothing is replaced or waited for when it already
    matches the runtime. Retries after a concurrent transition converge too;
    that transition applies its own change.
    """
    _ensure_process()
    replacing = reconfigured
    while True:
        with _state_lock:
            generation = _lifecycle_generation
            state = _runtime
        if not replacing:
            _callable_dispatcher.sync(
                None if state is None else state.settings.callable_sinks or (),
                maxsize=0 if state is None else state.settings.callable_queue_maxsize,
            )
        elif state is None:
            _note_abandoned(_callable_dispatcher.disable(stall_timeout=_CALLABLE_STALL_TIMEOUT))
        else:
            _note_abandoned(
                _callable_dispatcher.configure(
                    state.settings.callable_sinks or (),
                    maxsize=state.settings.callable_queue_maxsize,
                    stall_timeout=_CALLABLE_STALL_TIMEOUT,
                )
            )
        with _state_lock:
            if generation == _lifecycle_generation:
                return
        replacing = False


def _register_lifecycle_hooks() -> None:
    """Register fork handlers exactly once (the atexit drain registers at import)."""
    global _hooks_registered
    with _state_lock:
        if _hooks_registered:
            return
        # register_at_fork is POSIX-only; on Windows (spawn) there is nothing to do.
        if hasattr(os, "register_at_fork"):
            os.register_at_fork(
                before=_before_fork,
                after_in_child=_after_in_child,
            )
        _hooks_registered = True


def _atexit_close() -> None:
    """Drain native and callable sinks on interpreter shutdown."""
    shutdown()


# Registered at import, before any application handler can be: atexit runs
# handlers last-in first-out, so every handler registered after importing
# structguru can still log before this final drain, even with
# STRUCTGURU_AUTOCONFIGURE=0 and a configure() call that comes later.
atexit.register(_atexit_close)


def _before_fork() -> None:
    """Flush buffered records in the parent before forking."""
    flush()


def _after_in_child() -> None:
    """Respawn the writer in the child: its worker thread did not survive fork."""
    global _runtime, _state_lock, _drop_lock, _lifecycle_rejected, _callable_dispatcher
    global _lifecycle_generation, _runtime_pid, _retiring_writers
    global _drop_count, _stream_error_count
    if _runtime_pid == os.getpid():
        return
    state = _runtime
    # No other Python thread survives fork. Replace inherited synchronization
    # objects before touching state that may have been locked by a vanished thread.
    # The native dispatcher preserves only this thread's surviving leases.
    _state_lock = threading.Lock()
    _drop_lock = threading.Lock()
    _lifecycle_rejected = 0
    _drop_count = _stream_error_count = 0
    for retiring in _retiring_writers:
        retiring.abandon()
    _retiring_writers = []
    if state is None or _RUST is None:
        _callable_dispatcher = _callable_dispatcher.fork_child(
            enabled=False, defer_finalizers=True
        )
        _runtime_pid = os.getpid()
        _callable_dispatcher._finish_fork()
        return
    state.writer.abandon()  # never join the parent's (now absent) worker thread
    respawned = False
    try:
        # Replay the full sink config so file paths and stdout mirroring survive fork.
        child = build_generation(
            _RUST, state.settings, _CALLABLE_STALL_TIMEOUT, reuse=state, colors=state.colors
        )
    except Exception as exc:  # noqa: BLE001 - os.fork() ignores errors raised by fork hooks
        # The abandoned writer has no worker: keeping it would accept records
        # nobody writes and hang flush(). Disable logging as shutdown() does.
        _runtime = None
        _lifecycle_generation += 1
        _report_fork_respawn_failure(exc)
    else:
        _runtime = child
        respawned = True
    finally:
        # The inherited dispatcher's worker thread and locks did not survive; a
        # fresh one takes over the registrations and never touches the old state.
        try:
            child_dispatcher = _callable_dispatcher.fork_child(
                enabled=respawned, defer_finalizers=True
            )
        except Exception as exc:  # noqa: BLE001 - disable safely when a child worker cannot start
            child_dispatcher = _callable_dispatcher.fork_child(
                enabled=False, defer_finalizers=True
            )
            failed = _runtime
            _runtime = None
            if failed is not None and respawned:
                _note_writer_abandoned(failed.writer.close(stall_timeout=_CALLABLE_STALL_TIMEOUT))
            _report_fork_respawn_failure(exc)
        _callable_dispatcher = child_dispatcher
        _runtime_pid = os.getpid()
        child_dispatcher._finish_fork()


def _report_fork_respawn_failure(exc: Exception) -> None:
    """Tell the forked child's operator that its logging is disabled.

    Writes straight to fd 2: ``sys.stderr`` and the warnings machinery take
    locks that a thread which did not survive ``fork()`` may still hold.
    """
    message = (
        "structguru: logging is disabled in this forked process because the log "
        f"writer could not be restarted: {type(exc).__name__}\n"
    )
    write_diagnostic(message.encode("utf-8", "replace"))


def shutdown() -> None:
    """Drain accepted callbacks and native records, then disable logging.

    Calls still formatting or waiting for queue space can be rejected by the
    closing writer; ``lifecycle_metrics`` counts these native deliveries.
    Calls started after shutdown completes are disabled and are not counted.
    """
    global _runtime, _lifecycle_generation
    _ensure_process()
    # Callback-generated logs need a live native writer until callbacks drain.
    _note_abandoned(_callable_dispatcher.stop(drain=True, stall_timeout=_CALLABLE_STALL_TIMEOUT))
    with _state_lock:
        old_runtime = _runtime
        if old_runtime is not None:
            _retiring_writers.append(old_runtime.writer)
        _runtime = None
        _lifecycle_generation += 1
    if old_runtime is not None:
        _close_retired_writer(old_runtime.writer)
    _sync_callable_dispatcher()


def _note_enqueue_outcome(outcome: int) -> None:
    """Account for the reason observed under the native queue lock."""
    global _lifecycle_rejected
    if outcome == _CLOSED:
        with _drop_lock:
            _lifecycle_rejected += 1
    elif outcome == _FULL:
        _note_drop()


def lifecycle_metrics() -> dict[str, int]:
    """Return cumulative native delivery rejections for this process.

    ``rejected`` counts records rejected because their native writer was closed,
    including producers interrupted by shutdown or reconfiguration. It excludes
    queue-full drops, sink errors, filtered records, and calls begun while logging
    is disabled. A rejected record reaches no destination: the stream sink,
    callable sinks, and Sentry follow the native writer's outcome.

    The counter survives configuration changes and shutdown; a forked child starts
    at zero. Unlike ``writer_metrics``, this always returns a snapshot.
    """
    _ensure_process()
    with _drop_lock:
        return {"rejected": _lifecycle_rejected}


def _note_drop() -> None:
    """Emit a rate-limited warning when the queue drops a record (drop mode)."""
    global _drop_count
    with _drop_lock:
        _drop_count += 1
        dropped = _drop_count
    if dropped == 1 or dropped % 1000 == 0:
        _warn(f"structguru native logging dropped {dropped} record(s): queue full", stacklevel=3)


def _note_stream_error(exc: BaseException) -> None:
    """Count a synchronous stream sink failure and warn at a bounded rate."""
    global _stream_error_count
    with _drop_lock:
        _stream_error_count += 1
        errors = _stream_error_count
    if errors == 1 or errors % 1000 == 0:
        _warn(
            f"structguru stream sink write failed {errors} time(s), latest {type(exc).__name__}",
            stacklevel=3,
        )


def _note_abandoned(count: int) -> None:
    """Warn when a stalled callable sink forced deliveries to be abandoned."""
    if count:
        # A replacement generation (configure/update) keeps delivering; a
        # stopped or halted dispatcher waits for the next configure().
        halted = (
            "; callable sinks are disabled until the next configure()"
            if _callable_dispatcher.idle()
            else ""
        )
        _warn(
            f"structguru abandoned {count} callable sink delivery record(s): a sink "
            f"did not return within {_CALLABLE_STALL_TIMEOUT:g}s{halted}",
            stacklevel=3,
        )


def _note_writer_abandoned(count: int) -> None:
    """Warn when a stalled native sink forced the writer to abandon records."""
    if count:
        _warn(
            f"structguru abandoned {count} native record(s): the writer's sink made "
            f"no progress for {_CALLABLE_STALL_TIMEOUT:g}s; the writer is disabled",
            stacklevel=3,
        )


def _reset_drop_count() -> None:
    """Reset the drop and stream error counters (used by tests)."""
    global _drop_count, _stream_error_count
    with _drop_lock:
        _drop_count = 0
        _stream_error_count = 0
    _callable_dispatcher.reset_drop_count()


def flush() -> None:
    """Block until every buffered record has been written out.

    Rendering hands each record to a background writer thread (and, for callable
    sinks, a bounded dispatch queue), so a returning ``logger.info()`` does not
    mean the line has reached its destination yet. Call this when you need that
    guarantee — before asserting on output in a test, or at a checkpoint where
    losing buffered records would matter.

    Inside a callable sink, this drains only the native writers. A hook that
    flushes during submission skips its own submissions and any hooks already
    waiting for submissions to finish.

    A sink that makes no progress for ``_CALLABLE_STALL_TIMEOUT`` is abandoned
    with a warning rather than blocking the caller forever. That warning does
    not wait on stderr, so a full pipe shared by stdout and stderr cannot keep
    this call blocked after the stall limit. Records still queued in an
    abandoned native writer are discarded; the write already in progress may
    finish, and the worker then stops. Not needed for normal shutdown:
    ``shutdown``, reconfiguration, fork, and interpreter exit all drain
    automatically.
    """
    if _runtime_pid != os.getpid():
        return
    writers = _flush_writers()
    # First close the gap between native acceptance and secondary-destination
    # submission. A sink callback cannot wait for producers that may need
    # that very callback to finish before they can enqueue or flush.
    stalled = 0 if in_callback() else _wait_for_submissions(_CALLABLE_STALL_TIMEOUT)
    if stalled:
        _warn(
            f"structguru flush stopped waiting for {stalled} log submission(s) after "
            f"{_CALLABLE_STALL_TIMEOUT:g}s without progress",
            stacklevel=3,
        )
    # Callbacks may log to the native writer or replace it by reconfiguring.
    # Drain them first, then flush the resulting runtime's writer.
    _note_abandoned(_callable_dispatcher.flush(stall_timeout=_CALLABLE_STALL_TIMEOUT))
    for writer in _flush_writers():
        if not any(writer is previous for previous in writers):
            writers.append(writer)
    for writer in writers:
        _note_writer_abandoned(writer.flush(stall_timeout=_CALLABLE_STALL_TIMEOUT))


# Pre-1.0.5 name, kept as an alias: `flush` is the public spelling.
flush_native = flush


def drain_messages() -> list[str]:
    """Return all lines the writer has flushed to its in-memory sink (tests)."""
    state = current_runtime()
    return state.writer.messages() if state is not None else []


def writer_metrics() -> dict[str, Any] | None:
    """Return writer + filter metrics.

    Writer counters: ``enqueued``, ``dropped`` (queue-full), ``written``, ``depth``,
    and the other keys listed in the metrics reference. When a pre-render filter
    is active, ``sampled`` and ``rate_limited`` are added — these are distinct
    from the transport ``dropped`` counter.
    ``written`` counts records delivered to at least one native destination;
    ``sink_errors`` counts failed sink operations, including partial failures
    when another destination succeeds. ``stream_errors`` counts ``write()``
    calls on a synchronous ``stream_sink`` that raised; those lines reached the
    native destinations but not the stream.

    ``records_truncated`` counts records replaced by a size marker.
    ``contexts_dropped`` counts oversized Celery contexts skipped by the producer
    or worker.

    Callable sinks (``callable_sinks`` and ``logger.add()``) add
    ``callable_dropped`` (deliveries dropped by a full callable queue in drop
    mode), ``callable_errors`` (sink calls that raised; the first and every
    1000th emit a warning), ``callable_depth``, ``callable_maxsize``, and
    ``callable_sinks`` (how many are registered). The
    callable counters restart when configure() or a non-level update() replaces
    the configuration; adding or removing a sink keeps them.

    Returns ``None`` while logging is disabled. Use ``lifecycle_metrics``
    for cumulative closed-writer rejections across configuration and shutdown.
    """
    state = current_runtime()
    if state is None:
        return None
    metrics = dict(state.writer.metrics())
    metrics["records_truncated"] = state.config.truncated
    metrics["contexts_dropped"] = state.context_drops.count()
    metrics.update(_callable_dispatcher.metrics())
    with _drop_lock:
        metrics["stream_errors"] = _stream_error_count
    if state.record_filter is not None:
        metrics.update(state.record_filter.stats())
    return metrics


def _maybe_configure_from_env() -> None:
    """Auto-configure native mode at import time (the default since v1.0).

    Set ``STRUCTGURU_AUTOCONFIGURE=0`` to skip import-time configuration. Logging
    then remains disabled until ``configure`` is called. The legacy inverse
    switch ``STRUCTGURU_LEGACY=1`` remains supported when the new switch is absent.

    ``Settings.from_env`` resolves native options and compatibility aliases.
    A missing extension or invalid environment value raises during import so the
    application cannot start with its only logging path silently disabled.
    """
    if _RUST is None:
        msg = "structguru requires its native extension, but structguru._rust is unavailable"
        raise RuntimeError(msg)
    if autoconfigure_from_env(os.environ):
        configure()


_maybe_configure_from_env()
