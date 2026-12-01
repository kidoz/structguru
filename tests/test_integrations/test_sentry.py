"""Tests for structguru.integrations.sentry."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest

from structguru.integrations import sentry as sentry_mod
from structguru.integrations.sentry import SentryProcessor
from structguru.redaction import REDACTED_MARKER_KEY


@contextlib.contextmanager
def _real_sentry(**options: object) -> Iterator[None]:
    """Run with a real Sentry client and close it afterwards.

    ``sentry_sdk.init()`` returned the client itself before 3.0 and returns
    ``None`` since 3.0, so the client is fetched and closed explicitly instead
    of using ``init()`` as a context manager.
    """
    sentry_sdk = pytest.importorskip("sentry_sdk")
    sentry_sdk.init(**options)
    try:
        yield
    finally:
        sentry_sdk.flush()
        get_client = getattr(sentry_sdk, "get_client", None)
        if get_client is not None:
            get_client().close()


def _mock_sentry() -> MagicMock:
    mock = MagicMock()
    scope = MagicMock()
    cm = MagicMock()
    cm.__enter__ = MagicMock(return_value=scope)
    cm.__exit__ = MagicMock(return_value=False)
    mock.new_scope.return_value = cm
    mock._scope = scope
    return mock


@pytest.mark.parametrize(
    "level, canonical",
    [
        ("ERROR", "error"),
        ("EXCEPTION", "error"),
        ("FATAL", "critical"),
        ("CrItIcAl", "critical"),
    ],
)
def test_catch_aliases_capture_exceptions_in_sentry(level: str, canonical: str) -> None:
    from structguru import configure, logger

    sdk = _mock_sentry()
    error = ValueError("caught")
    with patch.object(sentry_mod, "_sentry_sdk", sdk):
        configure(
            target="null",
            sentry_processor=SentryProcessor(
                capture_raw_exceptions=True,
            ),
        )
        with logger.catch(level=level):
            raise error
    sdk.capture_exception.assert_called_once_with(error)
    assert sdk.add_breadcrumb.call_args.kwargs["level"] == canonical


@pytest.mark.parametrize(
    "alias, canonical, threshold",
    [
        ("TRACE", "debug", 5),
        ("SUCCESS", "info", 20),
        ("WARN", "warning", 30),
        ("EXCEPTION", "error", 40),
        ("FATAL", "critical", 50),
    ],
)
def test_sentry_alias_thresholds_and_message_levels(
    alias: str, canonical: str, threshold: int
) -> None:
    sdk = _mock_sentry()
    with patch.object(sentry_mod, "_sentry_sdk", sdk):
        processor = SentryProcessor(
            event_level=threshold, breadcrumb_level=threshold, capture_messages=True
        )
        event = {"event": "message", REDACTED_MARKER_KEY: True}
        assert processor(None, alias, event) is event
        sdk.capture_message.assert_called_once_with("message", level=canonical)
        assert sdk.add_breadcrumb.call_args.kwargs["level"] == canonical
        sdk.reset_mock()
        processor = SentryProcessor(
            event_level=threshold + 1, breadcrumb_level=threshold + 1, capture_messages=True
        )
        processor(None, alias, event)
        sdk.capture_message.assert_not_called()
        sdk.add_breadcrumb.assert_not_called()


class TestSentryProcessor:
    def test_no_op_without_sentry_sdk(self) -> None:
        with patch.object(sentry_mod, "_sentry_sdk", None):
            proc = SentryProcessor()
            ed: dict = {"event": "test"}
            result = proc(None, "error", ed)
            assert result is ed

    def test_adds_breadcrumb_at_info(self) -> None:
        mock_sentry = _mock_sentry()
        with patch.object(sentry_mod, "_sentry_sdk", mock_sentry):
            proc = SentryProcessor(breadcrumb_level=logging.INFO, event_level=logging.CRITICAL)
            # The native hook marks every event it hands over as redacted.
            proc(
                None, "info", {"event": "breadcrumb test", "key": "val", REDACTED_MARKER_KEY: True}
            )

        mock_sentry.add_breadcrumb.assert_called_once()
        call = mock_sentry.add_breadcrumb.call_args
        assert call.kwargs["message"] == "breadcrumb test"
        assert call.kwargs["category"] == "structguru"
        # The redaction marker must not leak into the breadcrumb payload.
        assert REDACTED_MARKER_KEY not in call.kwargs["data"]

    def test_error_without_exc_info_does_not_capture_by_default(self) -> None:
        mock_sentry = _mock_sentry()
        with patch.object(sentry_mod, "_sentry_sdk", mock_sentry):
            proc = SentryProcessor(event_level=logging.ERROR, require_redaction=False)
            proc(None, "error", {"event": "user blocked"})

        mock_sentry.capture_message.assert_not_called()
        mock_sentry.capture_exception.assert_not_called()

    def test_error_without_exc_info_captures_message_when_opted_in(self) -> None:
        mock_sentry = _mock_sentry()
        with patch.object(sentry_mod, "_sentry_sdk", mock_sentry):
            proc = SentryProcessor(
                event_level=logging.ERROR,
                capture_messages=True,
                require_redaction=False,
            )
            proc(None, "error", {"event": "something broke", "service": "myapp"})

        mock_sentry.capture_message.assert_called_once()

    def test_captures_exception_with_exc_info(self) -> None:
        mock_sentry = _mock_sentry()
        exc = RuntimeError("boom")
        with patch.object(sentry_mod, "_sentry_sdk", mock_sentry):
            proc = SentryProcessor(
                capture_raw_exceptions=True, event_level=logging.ERROR, require_redaction=False
            )
            proc(None, "error", {"event": "fail", "exc_info": exc})

        mock_sentry.capture_exception.assert_called_once_with(exc)

    def test_captures_exception_with_exc_info_true(self) -> None:
        mock_sentry = _mock_sentry()
        with patch.object(sentry_mod, "_sentry_sdk", mock_sentry):
            try:
                raise ValueError("boom")
            except ValueError:
                proc = SentryProcessor(
                    capture_raw_exceptions=True, event_level=logging.ERROR, require_redaction=False
                )
                proc(None, "error", {"event": "fail", "exc_info": True})

        assert mock_sentry.capture_exception.call_count == 1
        captured_exc = mock_sentry.capture_exception.call_args.args[0]
        assert isinstance(captured_exc, ValueError)

    def test_captures_exception_from_tuple(self) -> None:
        mock_sentry = _mock_sentry()
        exc = KeyError("k")
        with patch.object(sentry_mod, "_sentry_sdk", mock_sentry):
            proc = SentryProcessor(
                capture_raw_exceptions=True, event_level=logging.ERROR, require_redaction=False
            )
            proc(None, "error", {"event": "fail", "exc_info": (type(exc), exc, None)})

        mock_sentry.capture_exception.assert_called_once_with(exc)

    def test_sets_tags(self) -> None:
        mock_sentry = _mock_sentry()
        with patch.object(sentry_mod, "_sentry_sdk", mock_sentry):
            proc = SentryProcessor(
                event_level=logging.ERROR,
                tag_keys=frozenset({"service"}),
                capture_messages=True,
                require_redaction=False,
            )
            proc(None, "error", {"event": "fail", "service": "myapp"})

        mock_sentry._scope.set_tag.assert_called_with("service", "myapp")

    def test_below_breadcrumb_level_no_op(self) -> None:
        mock_sentry = _mock_sentry()
        with patch.object(sentry_mod, "_sentry_sdk", mock_sentry):
            proc = SentryProcessor(
                breadcrumb_level=logging.WARNING,
                event_level=logging.ERROR,
            )
            proc(None, "debug", {"event": "quiet"})

        mock_sentry.add_breadcrumb.assert_not_called()
        mock_sentry.capture_message.assert_not_called()

    def test_sends_nothing_when_redaction_is_required_and_missing(self) -> None:
        mock_sentry = _mock_sentry()
        with patch.object(sentry_mod, "_sentry_sdk", mock_sentry):
            proc = SentryProcessor(
                event_level=logging.ERROR,
                capture_messages=True,
                tag_keys=frozenset({"tenant"}),
                require_redaction=True,
            )
            proc(None, "error", {"event": "fail", "password": "hunter2", "tenant": "acme"})

        # Nothing of an event that cannot be verified as redacted reaches
        # Sentry, by any route.
        mock_sentry._scope.set_extra.assert_not_called()
        mock_sentry._scope.set_tag.assert_not_called()
        mock_sentry.add_breadcrumb.assert_not_called()
        mock_sentry.capture_message.assert_not_called()
        mock_sentry.capture_event.assert_not_called()
        mock_sentry.new_scope.assert_not_called()

    def test_includes_extras_when_marker_present(self) -> None:
        mock_sentry = _mock_sentry()
        with patch.object(sentry_mod, "_sentry_sdk", mock_sentry):
            proc = SentryProcessor(
                event_level=logging.ERROR,
                capture_messages=True,
                require_redaction=True,
            )
            proc(
                None,
                "error",
                {"event": "fail", "safe": "ok", REDACTED_MARKER_KEY: True},
            )

        mock_sentry._scope.set_extra.assert_called_once()
        extras = mock_sentry._scope.set_extra.call_args.args[1]
        assert "safe" in extras
        assert REDACTED_MARKER_KEY not in extras


def test_falls_back_to_push_scope_without_new_scope() -> None:
    # sentry-sdk 1.x has push_scope() but no new_scope() (added in 2.0).
    sdk = _mock_sentry()
    del sdk.new_scope
    scope = MagicMock()
    sdk.push_scope.return_value.__enter__ = MagicMock(return_value=scope)
    sdk.push_scope.return_value.__exit__ = MagicMock(return_value=False)
    error = ValueError("boom")
    event = {"event": "failed", "service": "api", "exc_info": error, REDACTED_MARKER_KEY: True}
    with patch.object(sentry_mod, "_sentry_sdk", sdk):
        SentryProcessor(capture_raw_exceptions=True, tag_keys=frozenset({"service"}))(
            None, "error", event
        )
    sdk.push_scope.assert_called_once_with()
    scope.set_tag.assert_called_once_with("service", "api")
    sdk.capture_exception.assert_called_once_with(error)


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_real_sdk_without_new_scope_still_captures_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentry_sdk = pytest.importorskip("sentry_sdk")
    from sentry_sdk.transport import Transport

    from structguru import configure, logger

    events: list[object] = []

    class CapturingTransport(Transport):
        def capture_envelope(self, envelope: object) -> None:
            events.extend(item for item in envelope.items if item.type == "event")  # type: ignore[attr-defined]

    with _real_sentry(
        dsn="https://key@example.invalid/1",
        transport=CapturingTransport,
        default_integrations=False,
    ):
        # sentry-sdk 1.x exposed push_scope() instead of new_scope(); mirror
        # that API so the fallback path runs against the real capture pipeline.
        monkeypatch.setattr(sentry_sdk, "push_scope", sentry_sdk.new_scope, raising=False)
        monkeypatch.delattr(sentry_sdk, "new_scope")
        configure(target="null", sentry_processor=SentryProcessor())
        try:
            raise ZeroDivisionError("boom")
        except ZeroDivisionError:
            logger.exception("failed")
        sentry_sdk.flush()
    assert len(events) == 1


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
@pytest.mark.parametrize("structured", [False, True])
def test_default_capture_serialized_payload_excludes_raw_exceptions_and_locals(
    structured: bool,
) -> None:
    import json

    sentry_sdk = pytest.importorskip("sentry_sdk")
    from sentry_sdk.transport import Transport

    from structguru import configure, logger

    events: list[dict] = []

    class CapturingTransport(Transport):
        def capture_envelope(self, envelope: object) -> None:
            for item in envelope.items:  # type: ignore[attr-defined]
                if item.type == "event":
                    events.append(json.loads(item.get_bytes()))

    with _real_sentry(
        dsn="https://key@example.invalid/1",
        transport=CapturingTransport,
        default_integrations=False,
        # Locals are collected by default: sentry-sdk 2.x via
        # include_local_variables and 3.x via data_collection; neither may leak
        # through structguru's sanitized capture path.
        attach_stacktrace=True,
    ):
        configure(
            target="null",
            sentry_processor=SentryProcessor(),
            sensitive_patterns=["MESSAGE_CANARY"],
            structured_exceptions=structured,
            exception_include_locals=False,
        )
        local_value = "LOCAL_CANARY_MUST_NOT_LEAVE"
        try:
            try:
                raise ValueError("MESSAGE_CANARY")
            except ValueError as cause:
                raise RuntimeError("MESSAGE_CANARY") from cause
        except RuntimeError:
            logger.exception("sanitized failure", safe="survives")
        assert local_value
        sentry_sdk.flush()
    assert len(events) == 1
    serialized = json.dumps(events[0])
    assert "MESSAGE_CANARY" not in serialized
    assert "LOCAL_CANARY_MUST_NOT_LEAVE" not in serialized
    assert "[REDACTED]" in serialized and "survives" in serialized
    values = events[0]["exception"]["values"]
    assert len(values) == 1 and "stacktrace" not in values[0]
    assert "vars" not in serialized


def test_default_processor_never_resolves_raw_exception() -> None:
    class UnreadableError(Exception):
        def __str__(self) -> str:
            pytest.fail("default capture must not inspect the raw exception")

    sdk = _mock_sentry()
    event = {
        "event": "safe",
        "exception": "ValueError: [REDACTED]",
        "exc_info": UnreadableError(),
        REDACTED_MARKER_KEY: True,
    }
    with patch.object(sentry_mod, "_sentry_sdk", sdk):
        SentryProcessor()(None, "error", event)
    sdk.capture_exception.assert_not_called()
    assert (
        sdk.capture_event.call_args.args[0]["exception"]["values"][0]["value"]
        == event["exception"]
    )
