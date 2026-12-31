"""Process-wide sink ownership, stdlib root relays and deferred removal."""

from __future__ import annotations

import functools
import itertools
import logging
import os
import stat
import sys
import threading
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from structguru import _runtime
from structguru._native_dispatch import callback_scope, in_callback
from structguru.settings import _level_number

if TYPE_CHECKING:
    from structguru.core import HandlerId, Sink


class _CallableHandler(logging.Handler):
    """A ``logging.Handler`` that delegates to a plain callable."""

    def __init__(self, fn: Callable[[str], None]) -> None:
        super().__init__()
        self._fn = fn

    def emit(self, record: logging.LogRecord) -> None:
        self._fn(self.format(record))


class _ReportingHandler(logging.Handler):
    """A handler whose delivery failure is raised for the dispatcher to count.

    The standard library's ``handleError`` prints a ``--- Logging error ---``
    report, with the record's text, for every failed record on the calling
    thread. structguru delivers on its dispatch thread, which counts the
    failure and warns at a bounded rate with only the exception's type. The
    failure is therefore re-raised for that path to contain, as a plain
    callable's already is. A handler the caller supplies keeps the standard
    behaviour.
    """

    def handleError(self, record: logging.LogRecord) -> None:
        error = sys.exc_info()[1]
        if error is None:
            super().handleError(record)
            return
        raise error


class _StreamHandler(_ReportingHandler, logging.StreamHandler[Any]):
    """A ``StreamHandler`` for a sink object that provides ``write``."""


class _SecureFileHandler(_ReportingHandler, logging.FileHandler):
    """File handler that creates new Unix log files with owner-only permissions."""

    def _open(self) -> Any:
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(self.baseFilename, flags, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                msg = "log path must be a regular file"
                raise ValueError(msg)
            return os.fdopen(
                descriptor,
                self.mode,
                encoding=self.encoding,
                errors=self.errors,
            )
        except Exception:
            os.close(descriptor)
            raise


def _make_handler(sink: Sink) -> logging.Handler:
    """Create a ``logging.Handler`` from various *sink* types."""
    if isinstance(sink, logging.Handler):
        return sink
    if isinstance(sink, (str, Path)):
        return _SecureFileHandler(str(sink), encoding="utf-8")
    if hasattr(sink, "write"):
        return _StreamHandler(sink)
    if callable(sink):
        return _CallableHandler(sink)
    msg = f"Unsupported sink type: {type(sink)!r}"
    raise TypeError(msg)


def _emit_rendered(handler: logging.Handler, line: str, level: int = logging.INFO) -> None:
    """Forward a native rendered line through a stdlib handler."""
    record = logging.LogRecord(
        name="structguru",
        level=level,
        pathname="",
        lineno=0,
        msg=line.rstrip("\n"),
        args=(),
        exc_info=None,
    )
    handler.handle(record)


_id_counter = itertools.count(1)
_id_counter_lock = threading.Lock()


class _RootRelay(logging.Handler):
    """One registration generation of a handler attached to the root logger."""

    def __init__(
        self,
        sink: logging.Handler,
        threshold: int,
        ownership: _HandlerOwnership,
        generation: int,
    ) -> None:
        super().__init__()
        self._sink = sink
        self._threshold = threshold
        self._ownership = ownership
        self._generation = generation
        self._condition = threading.Condition()
        self._active = 0
        self._detached = False
        self._raw_retired = False
        self._native_retired = False
        self._released = False
        self._close_on_release = True

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self._sink!r} generation={self._generation}>"

    def handle(self, record: logging.LogRecord) -> bool:
        # The relay stays at NOTSET so the root logger offers every record;
        # the ``add()`` level applies here, as ``callHandlers`` would apply it.
        # A caller's handler keeps its own level for the loggers it serves.
        if record.levelno < self._threshold or in_callback():
            return False
        with self._condition:
            if self._detached:
                return False
            self._active += 1
        try:
            with callback_scope():
                try:
                    return bool(self._sink.handle(record))
                except BaseException as exc:
                    _runtime._callable_dispatcher.note_raw_error(exc)
                    return False
        finally:
            with self._condition:
                # Clamped: a fork inside this delivery resets the count in the
                # child, where this delivery then ends as well.
                self._active = max(self._active - 1, 0)
                retired = self._detached and self._active == 0
                if self._active == 0:
                    self._condition.notify_all()
            if retired:
                try:
                    _retire_handler_generation(self, raw=True)
                except BaseException:
                    # Native dispatch contains finalizer failures too.
                    pass

    def detach(self) -> bool:
        """Reject records and report whether raw delivery has already retired.

        The wait for a delivery in progress is bounded by the stall timeout, so
        a sink that never returns cannot hold ``logger.remove()``. ``False``
        means that delivery retires the relay itself when it ends.
        """
        with self._condition:
            self._detached = True
            if in_callback() and self._active > 0:
                return False
            return self._condition.wait_for(
                lambda: self._active == 0, timeout=_runtime._CALLABLE_STALL_TIMEOUT
            )

    def _reset_after_fork(self) -> None:
        self._condition = threading.Condition()
        self._active = 0


class _HandlerOwnership:
    """Shared close state for every registration generation of one handler."""

    def __init__(self, handler: logging.Handler) -> None:
        self.handler = handler
        self.generations: set[_RootRelay] = set()
        self.next_generation = 1
        self.closing = False


# Sinks registered through `Logger.add()` are attached to the stdlib root logger
# (through a `_RootRelay`) so they also receive third-party `logging` records.
# The stdlib bridge (`structguru.integrations.stdlib`) routes those same records
# through the native renderer instead, which delivers them to the very same
# sinks — already formatted and redacted. Leaving the root attachment in place
# while the bridge is installed therefore delivers every third-party record
# twice: once raw, once rendered. Track what we attached so the bridge can
# suspend it and restore it on uninstall.
# Root handler changes take logging._lock before _root_attach_condition,
# matching bridge installation and removal.
_root_relays: dict[logging.Handler, _RootRelay] = {}
_handler_owners: dict[logging.Handler, _HandlerOwnership] = {}
_root_attach_lock = threading.Lock()
_root_attach_condition = threading.Condition(_root_attach_lock)
_handler_process_pid = os.getpid()
_stdlib_bridge_active = False


def _attach_to_root(handler: logging.Handler, threshold: int) -> _RootRelay:
    """Register one handler generation, unless the bridge supersedes attachment."""
    _ensure_handler_process()
    with logging._lock, _root_attach_condition:  # type: ignore[attr-defined]
        if handler in _root_relays:
            msg = "logging handler is already registered; remove it before adding it again"
            raise ValueError(msg)
        owner = _handler_owners.get(handler)
        if owner is not None and owner.closing:
            msg = "logging handler is being closed; add it again after close completes"
            raise ValueError(msg)
        if owner is None:
            owner = _HandlerOwnership(handler)
            _handler_owners[handler] = owner
        relay = _RootRelay(handler, threshold, owner, owner.next_generation)
        owner.next_generation += 1
        owner.generations.add(relay)
        _root_relays[handler] = relay
        if not _stdlib_bridge_active:
            logging.getLogger().addHandler(relay)
        return relay


def _detach_from_root(relay: _RootRelay) -> None:
    """Detach one registration generation and retire its raw delivery side."""
    _ensure_handler_process()
    with logging._lock, _root_attach_condition:  # type: ignore[attr-defined]
        if _root_relays.get(relay._sink) is not relay:
            return
        del _root_relays[relay._sink]
        logging.getLogger().removeHandler(relay)
    # Wait outside the attach lock: the delivery in progress may itself be
    # adding or removing sinks.
    if relay.detach():
        _retire_handler_generation(relay, raw=True)


def _retire_handler_generation(relay: _RootRelay, *, raw: bool, close: bool | None = None) -> None:
    """Retire one delivery side and close after every handler generation retires."""
    _ensure_handler_process()
    with _root_attach_condition:
        if raw:
            relay._raw_retired = True
        else:
            relay._native_retired = True
            if close is not None:
                relay._close_on_release = close
        if relay._released or not relay._raw_retired or not relay._native_retired:
            return
        relay._released = True
        owner = relay._ownership
        owner.generations.discard(relay)
        should_close = relay._close_on_release and not owner.generations
        if should_close:
            owner.closing = True
        elif not owner.generations and _handler_owners.get(owner.handler) is owner:
            del _handler_owners[owner.handler]
        _root_attach_condition.notify_all()
    if not should_close:
        return
    try:
        owner.handler.close()
    except Exception as exc:  # noqa: BLE001 - the sink is gone either way; report it
        # The dispatcher contains this exception, and with it the only sign
        # that a handler's buffered output may be lost. Count and warn as for
        # a failed write, with the exception's type alone.
        _runtime._callable_dispatcher.note_raw_error(exc)
    finally:
        with _root_attach_condition:
            owner.closing = False
            if not owner.generations and _handler_owners.get(owner.handler) is owner:
                del _handler_owners[owner.handler]
            _root_attach_condition.notify_all()


def _set_stdlib_bridge_active(active: bool) -> None:
    """Suspend or restore root attachment for ``add()`` sinks.

    Called by ``structguru.integrations.stdlib`` on install/uninstall. While
    the bridge is active, third-party records reach ``add()`` sinks through the
    native path, so the direct root attachment is dropped; uninstalling restores
    it for every sink still registered.
    """
    global _stdlib_bridge_active
    _ensure_handler_process()
    root = logging.getLogger()
    with logging._lock, _root_attach_condition:  # type: ignore[attr-defined]
        _stdlib_bridge_active = active
        affected = list(_root_relays.values())
        for relay in affected:
            if active:
                root.removeHandler(relay)
            else:
                root.addHandler(relay)


class _SinkLock:
    """Shared by logger clones, with synchronization replaced after fork."""

    _instances: weakref.WeakSet[_SinkLock] = weakref.WeakSet()

    def __init__(self) -> None:
        _ensure_handler_process()
        self.lock = threading.Lock()
        with _root_attach_condition:
            self._instances.add(self)

    def __enter__(self) -> None:
        self.lock.acquire()

    def __exit__(self, *args: object) -> None:
        self.lock.release()


@dataclass(frozen=True)
class _SinkRegistration:
    """One ``add()`` sink, resolvable by its handler id from any logger."""

    handler: logging.Handler
    token: int
    relay: _RootRelay
    # The adding logger's registry (shared with its clones), which
    # ``remove()`` without an id empties.
    owner: dict[HandlerId, logging.Handler]
    owner_lock: _SinkLock


# Handler ids name process-wide sinks, so every logger resolves every id.
# Guarded by ``_id_counter_lock``.
_sinks: dict[HandlerId, _SinkRegistration] = {}


def _after_fork() -> None:
    """Replace locks and reconcile deliveries owned by vanished threads."""
    global _root_attach_lock, _root_attach_condition, _id_counter_lock
    global _handler_process_pid
    _root_attach_lock = threading.Lock()
    _root_attach_condition = threading.Condition(_root_attach_lock)
    _id_counter_lock = threading.Lock()
    _handler_process_pid = os.getpid()
    for sink_lock in list(_SinkLock._instances):
        sink_lock.lock = threading.Lock()
    owners = list(_handler_owners.values())
    relays = [relay for owner in owners for relay in owner.generations]
    for relay in relays:
        relay._reset_after_fork()
    for owner in owners:
        owner.closing = False
        if not owner.generations and _handler_owners.get(owner.handler) is owner:
            del _handler_owners[owner.handler]
    for relay in relays:
        if relay._detached:
            try:
                _retire_handler_generation(relay, raw=True)
            except BaseException:
                # Fork hooks and native dispatch both contain close failures.
                pass


def _ensure_handler_process() -> None:
    """Reset inherited state before a child runs a deferred native finalizer."""
    if _handler_process_pid != os.getpid():
        _after_fork()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def add(
    owner: dict[HandlerId, logging.Handler],
    lock: _SinkLock,
    sink: Sink,
    level: str | int | None,
) -> HandlerId:
    """Register one sink for native and raw deliveries under the same ID."""
    # Validate before opening a file or registering anything. Unset means
    # NOTSET (0) — "all levels", as documented. Inheriting the root logger's
    # level instead would silently gate the stdlib path at WARNING (the
    # default on an unconfigured root) while the native path still
    # delivered everything.
    threshold = logging.NOTSET if level is None else _level_number(level)
    handler = _make_handler(sink)
    if handler is not sink:
        # Handlers built here pass the rendered line through verbatim.
        handler.setLevel(threshold)
        handler.setFormatter(logging.Formatter("%(message)s"))

    native_callback = (
        sink
        if callable(sink) and not isinstance(sink, logging.Handler)
        else functools.partial(_emit_rendered, handler)
    )
    # Reserve handler ownership before native registration, so duplicate
    # registrations cannot partially succeed or change the original relay.
    relay = _attach_to_root(handler, threshold)
    try:
        native_token = _runtime.add_callable_sink(
            native_callback,
            min_level=threshold,
            level_callback=(
                None
                if callable(sink) and not isinstance(sink, logging.Handler)
                else functools.partial(_emit_rendered, handler)
            ),
        )
    except BaseException:
        _detach_from_root(relay)
        _retire_handler_generation(relay, raw=False, close=handler is not sink)
        raise

    with _id_counter_lock:
        handler_id = next(_id_counter)
        _sinks[handler_id] = _SinkRegistration(handler, native_token, relay, owner, lock)
    with lock:
        owner[handler_id] = handler
    return handler_id


def remove(
    owner: dict[HandlerId, logging.Handler], lock: _SinkLock, handler_id: HandlerId | None
) -> None:
    """Detach selected registrations and close handlers once both paths retire."""
    # Before any process-wide lock: in a forked child such a lock may be
    # held forever by a thread that no longer exists.
    _ensure_handler_process()
    if handler_id is None:
        with lock:
            handler_ids = list(owner)
            owner.clear()
        with _id_counter_lock:
            registrations = [
                registration
                for sink_id in handler_ids
                if (registration := _sinks.pop(sink_id, None)) is not None
            ]
    else:
        if not isinstance(handler_id, int):
            msg = (
                "Invalid handler id, it should be an integer as returned by the "
                f"'add()' method (or None), not: '{type(handler_id).__name__}'"
            )
            raise TypeError(msg)
        with _id_counter_lock:
            registration = _sinks.pop(handler_id, None)
        if registration is None:
            msg = f"There is no existing handler with id {handler_id:d}"
            raise ValueError(msg)
        with registration.owner_lock:
            registration.owner.pop(handler_id, None)
        registrations = [registration]
    for registration in registrations:
        _detach_from_root(registration.relay)
        # Close only after this generation's native deliveries and every
        # other generation of the same handler have retired.
        _runtime.remove_callable_sink(
            registration.token,
            finalizer=functools.partial(_retire_handler_generation, registration.relay, raw=False),
        )
