"""Enhanced Sentry event integration.

Provides a callable event hook that sends log events to Sentry as
breadcrumbs and/or captured events based on severity.

Usage::

    from structguru.integrations.sentry import SentryProcessor

    structguru.configure(
        sentry_processor=SentryProcessor(tag_keys=frozenset({"service"})),
    )
"""

from __future__ import annotations

import json
import logging
import sys
from typing import Any

from structguru._delivery import has_exception
from structguru.redaction import REDACTED_MARKER_KEY

try:
    import sentry_sdk as _sentry_sdk_mod

    _sentry_sdk: Any = _sentry_sdk_mod
except ImportError:  # pragma: no cover - exercised via _sentry_sdk = None
    _sentry_sdk = None

_METHOD_TO_LEVEL: dict[str, int] = {
    "trace": 5,
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "success": logging.INFO,
    "warning": logging.WARNING,
    "warn": logging.WARNING,
    "error": logging.ERROR,
    "exception": logging.ERROR,
    "critical": logging.CRITICAL,
    "fatal": logging.CRITICAL,
}

_SENTRY_LEVEL_ALIASES = {
    "trace": "debug",
    "success": "info",
    "warn": "warning",
    "exception": "error",
    "fatal": "critical",
}


class SentryProcessor:
    """Forward events to Sentry as breadcrumbs and sanitized exception events.

    When *require_redaction* is ``True`` (the default), this processor sends
    nothing to Sentry unless the redaction marker is present on the event dict:
    no extras, breadcrumb, tag, or captured message. That turns the ordering
    convention into a runtime guard. The native hook always supplies an
    already-redacted event and marker.

    Parameters
    ----------
    event_level:
        Minimum ``logging`` level to capture as a Sentry event.
    tag_keys:
        Event-dict keys to set as Sentry tags.
    breadcrumb_level:
        Minimum level to record as a Sentry breadcrumb.
    capture_messages:
        If ``True``, call ``sentry_sdk.capture_message`` for every event
        at or above *event_level* that does not carry ``exc_info``.  Defaults
        to ``False`` to match ``logging.LoggingIntegration`` semantics —
        plain ``logger.error(...)`` calls only become Sentry *events* when
        they include an exception.
    capture_raw_exceptions:
        If ``True``, let Sentry inspect the original exception, including
        messages, chains, source context and locals according to SDK settings.
        Defaults to ``False``: capture only the sanitized exception rendered
        by structguru, without asking the SDK to inspect traceback frames.
    require_redaction:
        If ``True`` (default), the event reaches Sentry (as the
        ``structlog_event`` extra, a breadcrumb, a tag, or a captured message)
        only when ``REDACTED_MARKER_KEY`` is present on the event dict.

    Notes
    -----
    Pass this processor via ``configure(sentry_processor=SentryProcessor(...))``.
    It runs per kept record on the caller's thread with the same contract. The
    native hook supplies an already-redacted event and injects
    ``REDACTED_MARKER_KEY`` so the guard recognizes the completed redaction.
    """

    def __init__(
        self,
        *,
        event_level: int = logging.ERROR,
        tag_keys: frozenset[str] | None = None,
        breadcrumb_level: int = logging.INFO,
        capture_messages: bool = False,
        require_redaction: bool = True,
        capture_raw_exceptions: bool = False,
    ) -> None:
        self.capture_raw_exceptions = capture_raw_exceptions
        self._event_level = event_level
        self._tag_keys = tag_keys or frozenset()
        self._breadcrumb_level = breadcrumb_level
        self._capture_messages = capture_messages
        self._require_redaction = require_redaction

    def __call__(
        self,
        _logger: Any,
        method_name: str,
        event_dict: dict[str, Any],
    ) -> dict[str, Any]:
        """Forward one event to Sentry and return *event_dict* unchanged.

        Records a breadcrumb at or above *breadcrumb_level*. At or above
        *event_level*, captures an exception when the event carries
        ``exc_info``, or a message when *capture_messages* is enabled. Acts as
        a no-op when ``sentry-sdk`` is not installed.
        """
        if _sentry_sdk is None:
            return event_dict

        method_name = method_name.lower()
        level = _METHOD_TO_LEVEL.get(method_name, logging.INFO)
        sentry_level = _SENTRY_LEVEL_ALIASES.get(method_name, method_name)
        # Never let the SDK serialize a raw exception in breadcrumbs or extras.
        payload = {
            k: v for k, v in event_dict.items() if k not in ("exc_info", REDACTED_MARKER_KEY)
        }
        # The marker turns "redact before exporting" from a convention into a
        # check. Without it, nothing in the event reaches Sentry: not a
        # breadcrumb, a tag, a captured message, or the extras.
        if self._require_redaction and not event_dict.get(REDACTED_MARKER_KEY):
            return event_dict

        if level >= self._breadcrumb_level:
            _sentry_sdk.add_breadcrumb(
                message=str(event_dict.get("event", "")),
                category="structguru",
                level=sentry_level,
                data={k: v for k, v in payload.items() if k != "event"},
            )

        if level < self._event_level:
            return event_dict

        # new_scope() arrived in sentry-sdk 2.0; 1.x only has push_scope().
        scope_factory = getattr(_sentry_sdk, "new_scope", None) or _sentry_sdk.push_scope
        with scope_factory() as scope:
            for key in self._tag_keys:
                if key in payload:
                    scope.set_tag(key, str(payload[key]))

            scope.set_extra("structlog_event", payload)

            exc_info = event_dict.get("exc_info")
            if has_exception(exc_info):
                if self.capture_raw_exceptions:
                    exc = _resolve_exception(exc_info)
                    if exc is not None:
                        _sentry_sdk.capture_exception(exc)
                else:
                    sanitized = payload.get("exception", "Exception details unavailable")
                    value = sanitized if isinstance(sanitized, str) else json.dumps(sanitized)
                    _sentry_sdk.capture_event(
                        {
                            "level": sentry_level,
                            "message": str(payload.get("event", "")),
                            "exception": {"values": [{"type": "LoggedException", "value": value}]},
                        }
                    )
            elif self._capture_messages:
                _sentry_sdk.capture_message(
                    str(event_dict.get("event", "")),
                    level=sentry_level,
                )

        return event_dict


def _resolve_exception(exc_info: Any) -> BaseException | None:
    """Normalise an ``exc_info`` value into an exception instance for Sentry."""
    if exc_info is True:
        return sys.exc_info()[1]
    if isinstance(exc_info, tuple):
        return exc_info[1] if len(exc_info) >= 2 else None
    if isinstance(exc_info, BaseException):
        return exc_info
    return None
