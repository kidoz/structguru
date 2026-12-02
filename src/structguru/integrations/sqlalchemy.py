"""SQLAlchemy slow-query logging integration.

Attaches event listeners to a SQLAlchemy engine to log queries that exceed
a configurable duration threshold.

Usage::

    from structguru.integrations.sqlalchemy import setup_query_logging

    setup_query_logging(engine, slow_threshold_ms=100)
"""

from __future__ import annotations

import time
from typing import Any

from structguru import _runtime
from structguru._levels import METHOD_LEVELS
from structguru.core import Logger
from structguru.integrations._util import REDACTED

_QUERY_PREVIEW_LENGTH = 500


def setup_query_logging(
    engine: Any,
    *,
    slow_threshold_ms: float = 100.0,
    log_all: bool = False,
    include_query: bool = False,
    logger_name: str = "structguru.sqlalchemy",
) -> None:
    """Attach query timing listeners to *engine*.

    Parameters
    ----------
    engine:
        A ``sqlalchemy.engine.Engine``.
    slow_threshold_ms:
        Log a ``Slow query`` warning (``slow=True``) when a query takes at
        least this long (milliseconds). ``0`` marks every query as slow.
    log_all:
        If ``True``, also log queries under the threshold, at ``DEBUG`` as
        ``Query executed`` (``slow=False``). Slow queries keep their warning.
    include_query:
        If ``True``, include a 500-character preview of the SQL statement in
        the ``query`` field. Configured redaction patterns see the full statement
        before the preview is cut. By default the field is ``"<omitted>"``.
    logger_name:
        Name for the structguru logger.
    """
    from sqlalchemy import event

    log = Logger(name=logger_name)
    _START_KEY = "structguru_query_start"

    @event.listens_for(engine, "before_cursor_execute")
    def _before_execute(
        conn: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        # Key the timestamp by the ExecutionContext so an aborted execute
        # cannot leave orphaned start times behind — a fresh execute either
        # overwrites its own key or SQLAlchemy discards the context entirely.
        starts: dict[int, float] = conn.info.setdefault(_START_KEY, {})
        starts[id(context)] = time.perf_counter()

    @event.listens_for(engine, "after_cursor_execute")
    def _after_execute(
        conn: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        starts: dict[int, float] | None = conn.info.get(_START_KEY)
        if not starts:
            return
        start_time = starts.pop(id(context), None)
        if start_time is None:
            return
        duration_ms = (time.perf_counter() - start_time) * 1000

        is_slow = duration_ms >= slow_threshold_ms
        if not (log_all or is_slow):
            return
        method = "warning" if is_slow else "debug"
        runtime = _runtime.current_runtime()
        if runtime is None or METHOD_LEVELS[method] < runtime.level_threshold:
            return

        query = "<omitted>"
        if include_query:
            if len(statement) > _QUERY_PREVIEW_LENGTH and runtime.config.pattern_count:
                # The renderer would otherwise see only the cut prefix and miss
                # a match that needs characters on both sides of the cut.
                try:
                    statement = runtime.config.redact_patterns(statement)
                except UnicodeError:
                    statement = REDACTED
            query = statement[:_QUERY_PREVIEW_LENGTH]
        log._log(
            method,
            "Slow query" if is_slow else "Query executed",
            (),
            {"query": query, "duration_ms": round(duration_ms, 2), "slow": is_slow},
            _runtime_state=runtime,
        )

    @event.listens_for(engine, "handle_error")
    def _on_error(ctx: Any) -> None:
        # When the cursor raises, `after_cursor_execute` is skipped.
        # Evict the start time so conn.info doesn't grow without bound.
        conn_info = getattr(getattr(ctx, "connection", None), "info", None)
        if conn_info is None:
            return
        starts = conn_info.get(_START_KEY)
        if isinstance(starts, dict):
            starts.pop(id(ctx.execution_context), None)
