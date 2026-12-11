"""Construct one logging configuration without changing the active runtime."""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, TypedDict

from structguru._native_dispatch import CallableDispatcherProtocol
from structguru.settings import Settings, _level_number


class _RuntimeConfig(Protocol):
    @property
    def service(self) -> str: ...

    @property
    def console(self) -> bool: ...

    @property
    def colors(self) -> bool: ...

    @property
    def pattern_count(self) -> int: ...

    @property
    def truncated(self) -> int: ...

    def redact_patterns(self, text: str) -> str: ...


class _NativeFilter(Protocol):
    def allow(self, key: str, level: int) -> bool: ...

    def is_empty(self) -> bool: ...

    def stats(self) -> dict[str, int]: ...


class _ExceptionConfig(TypedDict):
    include_locals: bool
    max_frames: int
    max_local_repr: int
    sensitive_keys: frozenset[str] | None
    redact: Callable[[str], str] | None


class _NativeWriter(Protocol):
    def log_plain(
        self,
        config: _RuntimeConfig,
        logger: str | None,
        level: str,
        message: str,
        bound: dict[str, Any],
        kwargs: dict[str, Any],
        contextvars: dict[str, Any],
        getframe: Any,
        dispatcher: CallableDispatcherProtocol,
        created: float | None = None,
        levelno: int | None = None,
    ) -> int: ...

    def log(
        self,
        config: _RuntimeConfig,
        logger: str,
        level: str,
        message: str,
        bound: dict[str, Any],
        kwargs: dict[str, Any],
        contextvars: dict[str, Any],
        exception: Any,
        stack: str | None,
        created: float | None = None,
    ) -> int: ...

    def log_capture(
        self,
        config: _RuntimeConfig,
        logger: str,
        level: str,
        message: str,
        bound: dict[str, Any],
        kwargs: dict[str, Any],
        contextvars: dict[str, Any],
        exception: Any,
        stack: str | None,
        json_copy: bool,
        created: float | None = None,
    ) -> tuple[int, str, str | None]: ...

    def flush(self, stall_timeout: float | None = None) -> int: ...

    def close(self, stall_timeout: float | None = None) -> int: ...

    def abandon(self) -> None: ...

    def messages(self) -> list[str]: ...

    def metrics(self) -> dict[str, Any]: ...


class _RustModule(Protocol):
    def submit_plain(self, *args: Any, **kwargs: Any) -> int | None: ...

    def submit_stdlib(self, *args: Any, **kwargs: Any) -> Any: ...

    def RuntimeConfig(
        self,
        service: str,
        sensitive_keys: list[str] | None = None,
        sensitive_patterns: list[str] | None = None,
        pattern_replacement: str | None = None,
        allow_backtracking: bool = False,
        console: bool = False,
        colors: bool = False,
        blocking: bool = True,
        max_record_nodes: int = ...,
        max_record_bytes: int = ...,
    ) -> _RuntimeConfig: ...

    def merge_fields(
        self, bound: dict[str, Any], kwargs: dict[str, Any], contextvars: dict[str, Any]
    ) -> dict[str, Any]: ...

    def NativeFilter(
        self,
        sample_rate: float = ...,
        sample_max_level: str | None = ...,
        rate_limit_max: int | None = ...,
        rate_limit_period: float = ...,
    ) -> _NativeFilter: ...

    def _NativeStringWriter(
        self,
        maxsize: int,
        paused: bool = ...,
        fail_after: int | None = ...,
        target: str = ...,
        file_path: str | None = ...,
        file_max_bytes: int = ...,
        file_backup_count: int = ...,
        also_stdout: bool = ...,
        lock_timeout: float = ...,
    ) -> _NativeWriter: ...


class _ContextDrops:
    """Count oversize broker contexts on the runtime that evaluated them."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._count = 0

    def increment(self) -> None:
        with self._lock:
            self._count += 1

    def count(self) -> int:
        with self._lock:
            return self._count


@dataclass(frozen=True)
class _RuntimeState:
    """Coherent native configuration snapshot used for one complete log call."""

    writer: _NativeWriter
    resolved_path: str | None
    context_drops: _ContextDrops
    # Rust-owned per-record policy: service, redaction keys and compiled
    # patterns, output format and colors, and the queue overflow policy.
    config: _RuntimeConfig
    settings: Settings
    overflow: str
    level_threshold: int
    otel: bool
    record_filter: _NativeFilter | None
    exception_config: _ExceptionConfig | None
    exception_carets: bool
    metric_processor: Any
    sentry_processor: Any
    stream_sink: Any
    # True when a Python hook (OTel enrichment, metric or Sentry processor)
    # needs the merged field mapping before the record is rendered.
    enrich: bool
    # True when nothing outside the writer needs the rendered line: no
    # configured callbacks, synchronous stream or Sentry line to hand back.
    # Persistent logger.add() sinks are checked per call.
    fused: bool

    @property
    def service(self) -> str:
        """Service name rendered into every record (owned by ``config``)."""
        return self.config.service

    @property
    def console(self) -> bool:
        """True when records render in the console format."""
        return bool(self.config.console)

    @property
    def colors(self) -> bool:
        """True when console output carries ANSI colors."""
        return bool(self.config.colors)


def _new_filter(rust: _RustModule, settings: Settings) -> _NativeFilter | None:
    """Create process-local counters and sliding windows with a fresh mutex."""
    new_filter: _NativeFilter | None = None
    if settings.sample_rate < 1.0 or settings.rate_limit_max is not None:
        new_filter = rust.NativeFilter(
            sample_rate=settings.sample_rate,
            sample_max_level=settings.sample_max_level.lower()
            if settings.sample_max_level
            else None,
            rate_limit_max=settings.rate_limit_max,
            rate_limit_period=settings.rate_limit_period,
        )
        if new_filter.is_empty():
            new_filter = None

    return new_filter


def _new_writer(
    rust: _RustModule, stall_timeout: float, settings: Settings, resolved_path: str | None
) -> _NativeWriter:
    """Construct a writer from the same settings in setup and fork recovery."""
    return rust._NativeStringWriter(
        settings.maxsize,
        target=settings.target,
        file_path=resolved_path,
        file_max_bytes=settings.file_max_bytes,
        file_backup_count=settings.file_backup_count,
        also_stdout=settings.also_stdout,
        # Another process holding the sidecar lock for this long is treated
        # like a stalled sink: an error for configure(), not a wait without end.
        lock_timeout=stall_timeout,
    )


def build_generation(
    rust: _RustModule,
    settings: Settings,
    stall_timeout: float,
    *,
    reuse: _RuntimeState | None = None,
    colors: bool | None = None,
) -> _RuntimeState:
    """Build fresh resources, retaining a previously pinned file path when requested."""
    # Resolve console/colors from the chosen format.
    new_console = settings.format == "console"
    new_colors = settings.colors if colors is None else colors
    if new_colors is None:
        new_colors = new_console and sys.stdout.isatty()

    # Compile the per-record policy once: service, redaction keys and patterns,
    # output format, overflow. Rust's `regex` guarantees linear-time matching
    # and therefore rejects backreferences and look-around; fail loudly at
    # setup time — redaction that silently differs from what was configured is
    # worse than an error. `allow_backtracking_patterns` routes rejected
    # patterns to the bounded backtracking engine instead (validated the same way).
    try:
        new_config = rust.RuntimeConfig(
            settings.service,
            sensitive_keys=list(settings.sensitive_keys)
            if settings.sensitive_keys is not None
            else None,
            sensitive_patterns=list(settings.sensitive_patterns)
            if settings.sensitive_patterns
            else None,
            pattern_replacement=settings.pattern_replacement,
            allow_backtracking=settings.allow_backtracking_patterns,
            console=new_console,
            colors=new_colors,
            blocking=settings.overflow == "block",
            max_record_nodes=settings.max_record_nodes,
            max_record_bytes=settings.max_record_bytes,
        )
    except ValueError as exc:
        if settings.allow_backtracking_patterns:
            msg = f"invalid sensitive_patterns regex ({exc})."
        else:
            msg = (
                f"unsupported sensitive_patterns regex ({exc}). Rust's regex engine "
                "guarantees linear-time matching and does not support backreferences "
                "or look-around. Rewrite the pattern with a capture group around "
                "the prefix you want to keep, e.g. lookbehind "
                "'(?<=password=)\\S+' becomes '(password=)\\S+' with "
                "pattern_replacement='$1[REDACTED]', or "
                "pass allow_backtracking_patterns=True to opt this pattern into a "
                "bounded backtracking engine (loses the linear-time guarantee)."
            )
        raise ValueError(msg) from exc

    new_exception_config: _ExceptionConfig | None = None
    if settings.structured_exceptions:
        new_exception_config = {
            "include_locals": settings.exception_include_locals,
            "max_frames": settings.exception_max_frames,
            "max_local_repr": settings.exception_max_local_repr,
            # Reuse the record-redaction keys for locals redaction; the
            # processor compares lower-cased names against a frozenset.
            "sensitive_keys": (
                frozenset(k.lower() for k in settings.sensitive_keys)
                if settings.sensitive_keys is not None
                else None
            ),
            # Patterns see the bounded local-rendering prefix before its display cut.
            "redact": new_config.redact_patterns if new_config.pattern_count else None,
        }

    new_filter = _new_filter(rust, settings)
    resolved_path = settings.file_path
    if reuse is not None:
        resolved_path = reuse.resolved_path
    elif resolved_path and not os.path.isabs(resolved_path):
        # Keep ".." intact across symlinked directories.
        resolved_path = os.path.join(os.getcwd(), resolved_path)

    # Construct every fallible native resource before touching the active
    # configuration. A bad target/path/value must not close a working logger.
    new_writer = _new_writer(rust, stall_timeout, settings, resolved_path)
    return _RuntimeState(
        writer=new_writer,
        resolved_path=resolved_path,
        context_drops=_ContextDrops(),
        config=new_config,
        settings=settings,
        overflow=settings.overflow,
        level_threshold=_level_number(settings.level),
        otel=settings.otel,
        record_filter=new_filter,
        exception_config=new_exception_config,
        exception_carets=settings.exception_carets,
        metric_processor=settings.metric_processor,
        sentry_processor=settings.sentry_processor,
        stream_sink=settings.stream_sink,
        enrich=settings.otel
        or settings.metric_processor is not None
        or settings.sentry_processor is not None,
        fused=settings.sentry_processor is None
        and settings.stream_sink is None
        and not settings.callable_sinks,
    )
