"""Native-path Sentry hook tests.

Verifies the ``configure(sentry_processor=...)`` hook: a structlog-style
processor invoked per kept record on the caller's thread, mirroring
``metric_processor`` with sanitized exception data by default.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import structguru
from structguru import _runtime
from structguru.redaction import REDACTED_MARKER_KEY


def _drain_all() -> list[str]:
    _runtime.flush_native()
    return _runtime.drain_messages()


def test_sentry_hook_invoked_per_kept_record() -> None:
    calls: list[tuple[Any, str, dict[str, Any]]] = []

    def hook(_logger: Any, method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
        calls.append((_logger, method, event_dict))
        return event_dict

    _runtime.configure(service="svc", target="memory", level="DEBUG", sentry_processor=hook)
    try:
        structguru.logger.info("first", request_id="r1")
        structguru.logger.error("second", code=500)
        _drain_all()
    finally:
        _runtime.shutdown()

    assert len(calls) == 2
    assert calls[0][1] == "info"
    assert calls[0][2]["event"] == "first"
    assert calls[0][2]["request_id"] == "r1"
    assert calls[1][1] == "error"
    assert calls[1][2]["code"] == 500


def test_sentry_hook_receives_exception_presence_by_default() -> None:
    """The default hook boundary must not expose raw traceback objects."""
    captured: list[Any] = []
    err = RuntimeError("boom")

    def hook(_logger: Any, method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
        captured.append(event_dict.get("exc_info"))
        return event_dict

    _runtime.configure(service="svc", target="memory", level="DEBUG", sentry_processor=hook)
    try:
        structguru.logger.error("failed", exc_info=err)
        _drain_all()
    finally:
        _runtime.shutdown()

    assert len(captured) == 1
    assert captured[0] is True


def test_sentry_hook_not_invoked_for_dropped_records() -> None:
    calls: list[Any] = []

    def hook(_logger: Any, method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
        calls.append(event_dict)
        return event_dict

    _runtime.configure(
        service="svc",
        target="memory",
        level="DEBUG",
        sample_rate=0.0,  # drop everything
        sentry_processor=hook,
    )
    try:
        structguru.logger.info("dropped")
        _drain_all()
    finally:
        _runtime.shutdown()

    assert len(calls) == 0, "sampling must drop before the Sentry hook runs"


def test_sentry_hook_not_invoked_for_level_filtered() -> None:
    calls: list[Any] = []

    def hook(_logger: Any, method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
        calls.append(event_dict)
        return event_dict

    _runtime.configure(
        service="svc",
        target="memory",
        level="WARNING",  # INFO is below threshold
        sentry_processor=hook,
    )
    try:
        structguru.logger.info("filtered out")
        structguru.logger.warning("kept")
        _drain_all()
    finally:
        _runtime.shutdown()

    assert len(calls) == 1
    assert calls[0]["event"] == "kept"


def test_sentry_hook_errors_are_swallowed() -> None:
    def bad_hook(_logger: Any, method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("sentry hook boom")

    _runtime.configure(service="svc", target="memory", level="DEBUG", sentry_processor=bad_hook)
    try:
        # Must not raise — the record is still rendered and enqueued.
        structguru.logger.info("survives")
        lines = _drain_all()
    finally:
        _runtime.shutdown()

    assert len(lines) == 1
    assert "survives" in lines[0]


def test_sentry_hook_with_real_sentry_processor() -> None:
    """End-to-end: SentryProcessor via the native hook captures exceptions."""
    from structguru.integrations import sentry as sentry_mod
    from structguru.integrations.sentry import SentryProcessor

    mock_sentry = MagicMock()
    scope = MagicMock()
    cm = MagicMock()
    cm.__enter__ = MagicMock(return_value=scope)
    cm.__exit__ = MagicMock(return_value=False)
    mock_sentry.new_scope.return_value = cm

    err = RuntimeError("production failure")
    processor = SentryProcessor(
        event_level=40, require_redaction=False, capture_raw_exceptions=True
    )

    _runtime.configure(service="svc", target="memory", level="DEBUG", sentry_processor=processor)
    try:
        with patch.object(sentry_mod, "_sentry_sdk", mock_sentry):
            structguru.logger.error("something broke", exc_info=err)
            _drain_all()
    finally:
        _runtime.shutdown()

    mock_sentry.capture_exception.assert_called_once_with(err)


def test_non_callable_sentry_processor_raises() -> None:
    active = _runtime.current_runtime()
    with pytest.raises(TypeError, match="sentry_processor"):
        _runtime.configure(sentry_processor="not callable")  # type: ignore[arg-type]
    # Invalid settings leave the active runtime untouched, whatever it is.
    assert _runtime.current_runtime() is active


def test_sentry_hook_injects_redaction_marker_when_redaction_configured() -> None:
    """When sensitive_keys are set, the hook injects REDACTED_MARKER_KEY so
    SentryProcessor's require_redaction guard recognizes native redaction."""

    captured: list[dict[str, Any]] = []

    def hook(_logger: Any, method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
        captured.append(event_dict)
        return event_dict

    _runtime.configure(
        service="svc",
        target="memory",
        level="DEBUG",
        sensitive_keys=["password"],
        sentry_processor=hook,
    )
    try:
        structguru.logger.info("login", password="hunter2")
        _drain_all()
    finally:
        _runtime.shutdown()

    assert len(captured) == 1
    assert captured[0].get(REDACTED_MARKER_KEY) is True
    assert captured[0]["password"] == "[REDACTED]"


def test_sentry_hook_receives_pattern_redacted_message_and_fields() -> None:
    captured: list[dict[str, Any]] = []

    def hook(_logger: Any, _method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
        captured.append(event_dict)
        return event_dict

    _runtime.configure(
        target="memory",
        sensitive_patterns=[r"secret=\w+"],
        sentry_processor=hook,
    )
    try:
        structguru.logger.error("message secret=abc", detail="field secret=xyz")
        _drain_all()
    finally:
        _runtime.shutdown()

    assert captured[0]["event"] == "message [REDACTED]"
    assert captured[0]["detail"] == "field [REDACTED]"


def test_sentry_reconstruction_fails_closed_on_backtracking_limit() -> None:
    captured: list[dict[str, Any]] = []
    canary = "a" * 2048 + "!"

    def hook(_logger: Any, _method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
        captured.append(event_dict)
        return event_dict

    _runtime.configure(
        target="memory",
        sensitive_patterns=[r"(a+)+\1$"],
        allow_backtracking_patterns=True,
        sentry_processor=hook,
    )
    try:
        structguru.logger.error(canary, detail=canary)
        _drain_all()
    finally:
        _runtime.shutdown()

    assert captured[0]["event"] == "[REDACTED]"
    assert captured[0]["detail"] == "[REDACTED]"
    assert canary not in str(captured)


def test_real_sentry_processor_never_receives_unredacted_extras() -> None:
    from structguru.integrations import sentry as sentry_mod
    from structguru.integrations.sentry import SentryProcessor

    mock_sentry = MagicMock()
    scope = MagicMock()
    context = MagicMock()
    context.__enter__.return_value = scope
    context.__exit__.return_value = False
    mock_sentry.new_scope.return_value = context

    _runtime.configure(
        target="memory",
        sensitive_keys=["password"],
        sentry_processor=SentryProcessor(capture_messages=True),
    )
    try:
        with patch.object(sentry_mod, "_sentry_sdk", mock_sentry):
            structguru.logger.error("login", password="cleartext")
            _drain_all()
    finally:
        _runtime.shutdown()

    breadcrumb = mock_sentry.add_breadcrumb.call_args.kwargs
    assert breadcrumb["data"]["password"] == "[REDACTED]"
    extras = scope.set_extra.call_args.args[1]
    assert extras["password"] == "[REDACTED]"


@pytest.mark.parametrize("event_level", [40, 50])
def test_sanitized_exception_is_used_for_sentry_capture(event_level: int) -> None:
    from structguru.integrations import sentry as sentry_mod
    from structguru.integrations.sentry import SentryProcessor

    mock_sentry = MagicMock()
    scope = mock_sentry.new_scope.return_value.__enter__.return_value
    error = ValueError("REVIEW_SENTINEL")
    _runtime.configure(
        target="memory",
        sensitive_patterns=["REVIEW_SENTINEL"],
        sentry_processor=SentryProcessor(
            event_level=event_level,
            tag_keys=frozenset({"exc_info", "exception"}),
        ),
    )
    with patch.object(sentry_mod, "_sentry_sdk", mock_sentry):
        structguru.logger.opt(exception=error).error("failed")

    data = mock_sentry.add_breadcrumb.call_args.kwargs["data"]
    assert data["exception"] == "ValueError: [REDACTED]"
    assert "exc_info" not in data
    if event_level == 40:
        mock_sentry.capture_exception.assert_not_called()
        event = mock_sentry.capture_event.call_args.args[0]
        assert event["exception"]["values"][0]["value"] == "ValueError: [REDACTED]"
        extras = scope.set_extra.call_args.args[1]
        assert extras["exception"] == "ValueError: [REDACTED]"
        assert "exc_info" not in extras
        scope.set_tag.assert_called_once_with("exception", "ValueError: [REDACTED]")
    else:
        mock_sentry.capture_exception.assert_not_called()
        mock_sentry.new_scope.assert_not_called()


@pytest.mark.parametrize("format", ["json", "console"])
@pytest.mark.parametrize("override", [False, True])
def test_sentry_tags_include_redacted_native_metadata(format: str, override: bool) -> None:
    from structguru.integrations import sentry as sentry_mod
    from structguru.integrations.sentry import SentryProcessor

    sdk = MagicMock()
    scope = sdk.new_scope.return_value.__enter__.return_value
    _runtime.configure(
        target="memory",
        service="DEMO_VALUE-configured",
        format=format,
        colors=False,
        sensitive_patterns=["DEMO_VALUE"],
        sentry_processor=SentryProcessor(tag_keys=frozenset({"service", "logger"})),
    )
    log = structguru.Logger(name="DEMO_VALUE-logger")
    if override:
        log = log.bind(service="DEMO_VALUE-bound")
    with patch.object(sentry_mod, "_sentry_sdk", sdk):
        log.error("failure")
    scope.set_tag.assert_any_call(
        "service", "[REDACTED]-bound" if override else "[REDACTED]-configured"
    )
    scope.set_tag.assert_any_call("logger", "[REDACTED]-logger")
    extras = scope.set_extra.call_args.args[1]
    assert extras["level"] == "ERROR"
    assert extras["severity"] == 3
    assert "timestamp" in extras
    assert "DEMO_VALUE" not in str(extras)


def test_event_field_does_not_replace_sentry_message() -> None:
    calls: list[dict[str, Any]] = []

    def hook(_logger: Any, method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
        calls.append(event_dict)
        return event_dict

    _runtime.configure(service="svc", target="memory", level="DEBUG", sentry_processor=hook)
    try:
        structguru.logger.error("actual message", event="custom field", code=7)
        lines = _drain_all()
    finally:
        _runtime.shutdown()

    # The hook's "event" slot is the message; the user's field stays native-only.
    assert calls[0]["event"] == "actual message"
    assert calls[0]["code"] == 7
    rendered = json.loads(lines[0])
    assert rendered["message"] == "actual message"
    assert rendered["event"] == "custom field"


def test_sentry_event_matches_rendered_fields_and_stack() -> None:
    hook = MagicMock()
    _runtime.configure(target="memory", sentry_processor=hook, sensitive_patterns=["internal"])
    structguru.logger.info("job", stack_info="internal frame", internal_id=7)
    [line] = _drain_all()
    expected = json.loads(line)
    expected["event"] = expected.pop("message")
    expected[REDACTED_MARKER_KEY] = True
    assert expected["stack"] == "[REDACTED] frame"
    assert expected["[REDACTED]_id"] == 7
    assert hook.call_args.args[2] == expected


def test_raw_capture_opt_in_attribute_failure_cannot_break_logging() -> None:
    class BrokenHook:
        @property
        def capture_raw_exceptions(self) -> bool:
            raise ValueError("hook attribute failed")

        def __call__(self, *args: Any) -> None:
            pytest.fail("a failing opt-in lookup must skip the hook")

    _runtime.configure(target="memory", sentry_processor=BrokenHook())
    structguru.logger.error("survives hook failure", exc_info=ValueError("example"))
    [line] = _drain_all()
    assert json.loads(line)["message"] == "survives hook failure"


@pytest.mark.parametrize("raw", [False, True])
def test_sentry_handles_exception_without_truth_testing(raw: bool) -> None:
    from structguru.integrations.sentry import SentryProcessor

    class ApplicationError(Exception):
        def __bool__(self) -> bool:
            raise TypeError("no truth value")

    error = ApplicationError("example")
    with patch("structguru.integrations.sentry._sentry_sdk") as sdk:
        structguru.configure(
            target="memory", sentry_processor=SentryProcessor(capture_raw_exceptions=raw)
        )
        structguru.logger.error("failed", exc_info=error)
        if raw:
            sdk.capture_exception.assert_called_once_with(error)
        else:
            sdk.capture_event.assert_called_once()
            sdk.capture_exception.assert_not_called()
