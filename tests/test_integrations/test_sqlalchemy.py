"""Tests for structguru.integrations.sqlalchemy."""

from __future__ import annotations

import io
import json
from typing import Any
from unittest.mock import MagicMock, patch

from conftest import configure

from structguru import update


class TestSetupQueryLogging:
    def test_registers_event_listeners(self) -> None:
        mock_event = MagicMock()
        mock_engine = MagicMock()
        registered: list[tuple[str, str]] = []

        def track_listens_for(target: Any, identifier: str) -> Any:
            def decorator(fn: Any) -> Any:
                registered.append((str(target), identifier))
                return fn

            return decorator

        mock_event.listens_for = track_listens_for

        mock_sqlalchemy = MagicMock()
        mock_sqlalchemy.event = mock_event
        modules = {"sqlalchemy": mock_sqlalchemy, "sqlalchemy.event": mock_event}
        with patch.dict("sys.modules", modules):
            from structguru.integrations.sqlalchemy import setup_query_logging

            setup_query_logging(mock_engine, slow_threshold_ms=50)

        assert any("before_cursor_execute" in r[1] for r in registered)
        assert any("after_cursor_execute" in r[1] for r in registered)

    def test_registers_handle_error_listener(self) -> None:
        mock_event = MagicMock()
        mock_engine = MagicMock()
        registered: list[tuple[str, str]] = []

        def track_listens_for(target: Any, identifier: str) -> Any:
            def decorator(fn: Any) -> Any:
                registered.append((str(target), identifier))
                return fn

            return decorator

        mock_event.listens_for = track_listens_for
        mock_sqlalchemy = MagicMock()
        mock_sqlalchemy.event = mock_event
        modules = {"sqlalchemy": mock_sqlalchemy, "sqlalchemy.event": mock_event}
        with patch.dict("sys.modules", modules):
            from structguru.integrations.sqlalchemy import setup_query_logging

            setup_query_logging(mock_engine)

        assert any("handle_error" in r[1] for r in registered)

    def test_handle_error_evicts_start_entry(self) -> None:
        listeners: dict[str, Any] = {}

        def mock_listens_for(target: Any, identifier: str) -> Any:
            def decorator(fn: Any) -> Any:
                listeners[identifier] = fn
                return fn

            return decorator

        mock_event = MagicMock()
        mock_event.listens_for = mock_listens_for
        mock_engine = MagicMock()
        mock_sqlalchemy = MagicMock()
        mock_sqlalchemy.event = mock_event

        modules = {"sqlalchemy": mock_sqlalchemy, "sqlalchemy.event": mock_event}
        with patch.dict("sys.modules", modules):
            from structguru.integrations.sqlalchemy import setup_query_logging

            setup_query_logging(mock_engine)

        mock_conn = MagicMock()
        mock_conn.info = {}

        # Simulate two executes that never reach after_cursor_execute.
        ctx_a = object()
        ctx_b = object()
        listeners["before_cursor_execute"](mock_conn, None, "SQL A", None, ctx_a, False)
        listeners["before_cursor_execute"](mock_conn, None, "SQL B", None, ctx_b, False)
        assert len(mock_conn.info["structguru_query_start"]) == 2

        # handle_error fires for ctx_a -> that entry is evicted.
        err_ctx = MagicMock()
        err_ctx.connection = mock_conn
        err_ctx.execution_context = ctx_a
        listeners["handle_error"](err_ctx)

        starts = mock_conn.info["structguru_query_start"]
        assert id(ctx_a) not in starts
        assert id(ctx_b) in starts

    def test_logs_slow_queries(self) -> None:
        buf = io.StringIO()
        configure(service="test", level="DEBUG", stream=buf)

        listeners: dict[str, Any] = {}

        def mock_listens_for(target: Any, identifier: str) -> Any:
            def decorator(fn: Any) -> Any:
                listeners[identifier] = fn
                return fn

            return decorator

        mock_event = MagicMock()
        mock_event.listens_for = mock_listens_for

        mock_engine = MagicMock()

        mock_sqlalchemy = MagicMock()
        mock_sqlalchemy.event = mock_event
        modules = {"sqlalchemy": mock_sqlalchemy, "sqlalchemy.event": mock_event}
        with patch.dict("sys.modules", modules):
            from structguru.integrations.sqlalchemy import setup_query_logging

            setup_query_logging(mock_engine, slow_threshold_ms=0.0, log_all=True)

        # Simulate a query
        mock_conn = MagicMock()
        mock_conn.info = {}

        listeners["before_cursor_execute"](mock_conn, None, "SELECT 1", None, None, False)
        listeners["after_cursor_execute"](mock_conn, None, "SELECT 1", None, None, False)

        # A zero threshold makes every query slow: one warning that says so,
        # with the statement omitted.
        [record] = [json.loads(line) for line in buf.getvalue().splitlines()]
        assert record["message"] == "Slow query"
        assert record["level"] == "WARN"
        assert record["slow"] is True
        assert record["query"] == "<omitted>"
        assert isinstance(record["duration_ms"], (int, float))
        assert "SELECT 1" not in buf.getvalue()


def test_documented_log_all_recipe_logs_fast_queries_at_debug() -> None:
    sqlalchemy = __import__("pytest").importorskip("sqlalchemy")
    import json

    from structguru.integrations.sqlalchemy import setup_query_logging

    buf = io.StringIO()
    configure(service="test", level="DEBUG", stream=buf)
    engine = sqlalchemy.create_engine("sqlite:///:memory:")
    # The "log all queries" recipe from docs/how-to/integrations/sqlalchemy.md.
    setup_query_logging(engine, log_all=True)
    with engine.connect() as connection:
        connection.execute(sqlalchemy.text("select 1"))
    engine.dispose()
    [record] = [json.loads(line) for line in buf.getvalue().splitlines()]
    assert record["message"] == "Query executed"
    assert record["level"] == "DEBUG"
    assert record["slow"] is False
    assert record["query"] == "<omitted>"


def test_include_query_opts_in_and_truncates_statement_at_500_characters() -> None:
    import json

    sqlalchemy = __import__("pytest").importorskip("sqlalchemy")
    from structguru.integrations.sqlalchemy import setup_query_logging

    statement = "SELECT '" + "s" * 600 + "'"
    buf = io.StringIO()
    configure(service="test", level="DEBUG", stream=buf)
    engine = sqlalchemy.create_engine("sqlite:///:memory:")
    setup_query_logging(engine, log_all=True, include_query=True)
    with engine.connect() as connection:
        connection.execute(sqlalchemy.text(statement))
    engine.dispose()

    [record] = [json.loads(line) for line in buf.getvalue().splitlines()]
    assert record["query"] == statement[:500]
    assert len(record["query"]) == 500


def test_query_patterns_see_past_the_preview_boundary() -> None:
    sqlalchemy = __import__("pytest").importorskip("sqlalchemy")
    from structguru.integrations.sqlalchemy import setup_query_logging

    prefix = "SELECT '" + "é" * 482
    statement = prefix + "PRIVATE-DEMO' /* discarded tail */"
    buf = io.StringIO()
    configure(service="test", stream=buf)
    update(sensitive_patterns=["PRIVATE-DEMO'"])
    engine = sqlalchemy.create_engine("sqlite:///:memory:")
    try:
        setup_query_logging(engine, slow_threshold_ms=0, include_query=True)
        with engine.connect() as connection:
            connection.execute(sqlalchemy.text(statement))
    finally:
        engine.dispose()

    [record] = [json.loads(line) for line in buf.getvalue().splitlines()]
    assert record["query"] == prefix + "[REDACTED]"
    assert len(record["query"]) == 500
    assert record["message"] == "Slow query"
    assert "PRIVATE" not in buf.getvalue()
