"""Shared fixtures for structguru tests."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Iterator
from typing import Any

import pytest

# Scrub ambient structguru configuration before `import structguru` below can
# autoconfigure from it. The autouse fixture re-applies the same scrub around
# every test, and because both edits mutate os.environ in place, subprocess
# tests that pass env={**os.environ, **environ} inherit the scrubbed
# environment too.
_ambient = [name for name in os.environ if name == "LOG_LEVEL" or name.startswith("STRUCTGURU_")]
for _name in _ambient:
    del os.environ[_name]

from structguru import _handlers, _runtime  # noqa: E402
from structguru.integrations import stdlib as stdlib_integration  # noqa: E402
from structguru.integrations.stdlib import (  # noqa: E402
    StructguruHandler,
    uninstall_stdlib_bridge,
)


@pytest.fixture(autouse=True)
def _reset_logging(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Restore the process logging state around each test.

    Root handlers, the root level, the record factory and ``sys.excepthook``
    go back to what they were, the stdlib bridge is uninstalled, every named
    logger returns to its earlier level and enabled state (or to defaults if
    a test created it), and the structguru runtime is shut down.
    """
    # Re-apply the import-time scrub above around every test so a test that
    # exports structguru variables cannot leak them into the next one.
    for name in list(os.environ):
        if name == "LOG_LEVEL" or name.startswith("STRUCTGURU_"):
            monkeypatch.delenv(name, raising=False)
    root = logging.getLogger()
    original_handlers = list(root.handlers)
    original_level = root.level
    original_disabled = root.disabled
    original_factory = logging.getLogRecordFactory()
    original_excepthook = sys.excepthook
    logger_states = {
        name: (logger.level, logger.disabled)
        for name, logger in list(logging.Logger.manager.loggerDict.items())
        if isinstance(logger, logging.Logger)
    }

    yield  # type: ignore[misc]

    try:
        active_bridge = stdlib_integration._active_bridge
        if active_bridge is not None:
            uninstall_stdlib_bridge(active_bridge)
        for handler in list(root.handlers):
            if isinstance(handler, StructguruHandler):
                uninstall_stdlib_bridge(handler)
    finally:
        # A test that suppresses a logger or installs a bridge must not leave
        # that behind for the next one, whatever interrupted this teardown.
        root.handlers[:] = original_handlers
        root.setLevel(original_level)
        root.disabled = original_disabled
        logging.setLogRecordFactory(original_factory)
        sys.excepthook = original_excepthook
        for name, logger in list(logging.Logger.manager.loggerDict.items()):
            if not isinstance(logger, logging.Logger):
                continue
            level, disabled = logger_states.get(name, (logging.NOTSET, False))
            if logger.level != level:
                logger.setLevel(level)
            logger.disabled = disabled
        # A test that installs the stdlib bridge without uninstalling would
        # otherwise leave root attachment suspended for every later test.
        _handlers._set_stdlib_bridge_active(False)
        _runtime.shutdown()
        # Likewise a sink left registered in the dispatcher: every later test
        # would deliver to it. Failing here names the test that left it.
        dispatcher = _runtime._callable_dispatcher
        assert dispatcher.metrics()["callable_sinks"] == 0, "test left a callable sink registered"


def configure(
    *,
    service: str = "app",
    level: str = "DEBUG",
    stream: Any = None,
    format: str = "json",
) -> None:
    """Configure native logging with a stream sink (test helper).

    Wires the native renderer to *stream* so logger output is available
    synchronously. ``format`` is forwarded to ``_runtime.configure``.
    """
    _runtime.configure(
        service=service,
        level=level,
        format=format,
        stream_sink=stream,
    )
