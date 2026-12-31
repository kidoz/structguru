"""Parity tests: native render path vs the structlog/orjson reference.

Compares parsed dicts (ignoring the volatile ``timestamp`` value) against
``structlog_reference_line`` (``_structlog_reference.py``), the pre-1.0 structlog processor
chain rendered with orjson, so field order is not asserted here — only that
the native path produces the same keys and values for the common case. Byte
parity lives in ``test_parity_golden.py``.
"""

from __future__ import annotations

import datetime as dt
import enum
import io
import json
import os
import re
import sys
import uuid
from typing import Any

import pytest
from _structlog_reference import structlog_reference_line

import structguru
from structguru import _runtime


def _standard_json(bound: dict[str, Any], method: str, msg: str, **kwargs: Any) -> dict[str, Any]:
    line = structlog_reference_line(method, msg, logger_name=__name__, bound=bound, kwargs=kwargs)
    return json.loads(line)


def _native_json(bound: dict[str, Any], method: str, msg: str, **kwargs: Any) -> dict[str, Any]:
    _runtime.configure(service="svc", target="memory", level="DEBUG")
    try:
        log = structguru.logger.bind(**bound)
        getattr(log, method)(msg, **kwargs)
        _runtime.flush_native()
        line = _runtime.drain_messages()[-1]
        return json.loads(line)
    finally:
        _runtime.shutdown()


def _without_ts(record: dict[str, Any]) -> dict[str, Any]:
    record.pop("timestamp", None)
    return record


@pytest.mark.parametrize(
    ("method", "msg", "bound", "kwargs"),
    [
        ("info", "plain message", {}, {}),
        ("info", "order {id} accepted", {"request_id": "req-1"}, {"id": 987, "qty": 2}),
        ("warning", "careful", {}, {"code": 42}),
        ("error", "boom", {"service_area": "checkout"}, {}),
        ("debug", "d", {}, {"password": "hunter2", "api_key": "abc"}),
        ("info", "nested", {}, {"ctx": {"token": "t", "path": "/x"}, "flags": ["a", "b"]}),
        ("critical", "down", {}, {"n": 3.5, "ok": False, "none": None}),
        # exotic leaves delegated to orjson for exact parity:
        ("info", "when", {}, {"at": dt.datetime(2026, 7, 8, 16, 19, 24, 616660)}),
        ("info", "day", {}, {"d": dt.date(2026, 7, 8)}),
        ("info", "id", {}, {"uid": uuid.UUID("12345678-1234-5678-1234-567812345678")}),
        ("info", "non-finite", {}, {"bad": float("nan"), "worse": float("inf")}),
    ],
)
def test_native_matches_structlog_json(
    method: str,
    msg: str,
    bound: dict[str, Any],
    kwargs: dict[str, Any],
) -> None:
    standard = _without_ts(_standard_json(bound, method, msg, **kwargs))
    native = _without_ts(_native_json(bound, method, msg, **kwargs))
    assert native == standard


class _Color(enum.Enum):
    RED = "red"
    GREEN = 2


@pytest.mark.parametrize("value", [_Color.RED, _Color.GREEN])
def test_native_enum_matches_structlog(value: _Color) -> None:
    standard = _without_ts(_standard_json({}, "info", "e", c=value))
    native = _without_ts(_native_json({}, "info", "e", c=value))
    assert native == standard


def test_native_timestamp_is_rust_iso8601() -> None:
    native = _native_json({}, "info", "t")
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z", native["timestamp"])


def test_native_redaction_applied() -> None:
    native = _native_json({}, "info", "login", password="secret", user="alice")
    assert native["password"] == "[REDACTED]"
    assert native["user"] == "alice"


def test_default_sensitive_keys_match_native_redaction() -> None:
    """Every key in the Python-visible default set is redacted natively.

    Guards the single-sourcing of ``DEFAULT_SENSITIVE_KEYS``: the Rust core
    owns the list and ``structguru.redaction`` builds from it at import, so
    this fails if the two ever drift.
    """
    assert isinstance(structguru.DEFAULT_SENSITIVE_KEYS, frozenset)
    kwargs = dict.fromkeys(sorted(structguru.DEFAULT_SENSITIVE_KEYS), "canary")
    native = _native_json({}, "info", "m", **kwargs)
    for key in structguru.DEFAULT_SENSITIVE_KEYS:
        assert native[key] == "[REDACTED]"


def test_default_sensitive_keys_cover_common_secret_names() -> None:
    """Common secret-bearing names are redacted without configuration.

    Keys match by whole name, so each spelling has to be in the default set.
    """
    added = {
        "api-key",
        "auth_token",
        "client_secret",
        "credential",
        "credentials",
        "id_token",
        "jwt",
        "passphrase",
        "pwd",
        "secret_access_key",
        "secret_key",
        "session_key",
        "set-cookie",
        "x-api-key",
    }
    assert added <= structguru.DEFAULT_SENSITIVE_KEYS
    native = _native_json({}, "info", "m", **dict.fromkeys(sorted(added), "CANARY"))
    assert "CANARY" not in json.dumps(native)
    # A compound that only contains a sensitive name is still not matched.
    compound = _native_json({}, "info", "m", password_hash="kept", token_count=3)
    assert compound["password_hash"] == "kept"
    assert compound["token_count"] == 3


def test_sensitive_key_bound_through_context_is_redacted() -> None:
    """A sensitive field bound as request context is redacted like a keyword."""
    structguru.bind_contextvars(token="CANARY", user="alice")
    try:
        native = _native_json({}, "info", "m", password="CANARY")
    finally:
        structguru.clear_contextvars()
    assert native["token"] == "[REDACTED]"
    assert native["password"] == "[REDACTED]"
    assert native["user"] == "alice"

    # Bound for one block, the same holds, and nothing else leaks in.
    with structguru.logger.contextualize(api_key="CANARY"):
        contextual = _native_json({}, "info", "m")
    assert contextual["api_key"] == "[REDACTED]"
    assert "CANARY" not in json.dumps(contextual)
    assert "user" not in contextual


def test_redacted_marker_key_is_stripped_from_output() -> None:
    """A field carrying the marker key never reaches the rendered record."""
    from structguru.redaction import REDACTED_MARKER_KEY

    native = _native_json({}, "info", "m", **{REDACTED_MARKER_KEY: True, "user": "alice"})
    assert REDACTED_MARKER_KEY not in native
    assert native["user"] == "alice"


def test_native_brace_formatting_consumes_kwarg() -> None:
    native = _native_json({}, "info", "hi {name}", name="world", extra=1)
    assert native["message"] == "hi world"
    assert "name" not in native  # consumed by the template
    assert native["extra"] == 1


def test_native_exception_matches_structlog() -> None:
    """logger.error(exc_info=...) renders natively with a matching traceback string.

    The *same* captured exception is logged both ways so the traceback (file, line,
    function) is identical — only the renderer differs.
    """
    try:
        raise ValueError("nope")
    except ValueError as err:
        exc = err

    _runtime.configure(service="svc", target="memory", level="DEBUG")
    try:
        structguru.logger.error("failed", code=1, exc_info=exc)
        _runtime.flush_native()
        native = json.loads(_runtime.drain_messages()[-1])
    finally:
        _runtime.shutdown()

    standard = json.loads(
        structlog_reference_line(
            "error", "failed", logger_name=__name__, kwargs={"code": 1, "exc_info": exc}
        )
    )

    assert native["exception"] == standard["exception"]
    assert native["level"] == "ERROR"
    assert native["code"] == 1


def test_malformed_exc_info_does_not_break_logging() -> None:
    _runtime.configure(service="svc", target="memory", level="DEBUG")
    try:
        structguru.logger.error("bad metadata", exc_info="invalid")
        _runtime.flush_native()
        record = json.loads(_runtime.drain_messages()[-1])
    finally:
        _runtime.shutdown()

    assert record["message"] == "bad metadata"
    assert "exception" not in record


def test_native_level_filtering_drops_below_threshold() -> None:
    _runtime.configure(service="svc", target="memory", level="WARNING")
    try:
        structguru.logger.info("dropped")
        structguru.logger.warning("kept")
        _runtime.flush_native()
        lines = _runtime.drain_messages()
        assert len(lines) == 1
        assert json.loads(lines[0])["message"] == "kept"
    finally:
        _runtime.shutdown()


def test_native_reserved_key_collision_matches_structlog() -> None:
    """User fields colliding with standard keys must not duplicate keys, and must
    match structlog's precedence (canonical level; user-provided service wins)."""
    standard = _without_ts(_standard_json({}, "warning", "m", level="bogus", tag="t"))
    native = _without_ts(_native_json({}, "warning", "m", level="bogus", tag="t"))
    assert native == standard
    assert native["level"] == "WARN"
    assert native["tag"] == "t"


def test_native_custom_sensitive_keys() -> None:
    _runtime.configure(service="svc", target="memory", sensitive_keys=["secret_sauce"])
    try:
        structguru.logger.info("m", secret_sauce="x", ssn="123")
        _runtime.flush_native()
        record = json.loads(_runtime.drain_messages()[-1])
        assert record["secret_sauce"] == "[REDACTED]"
        assert record["ssn"] == "123"  # default key, not in the custom set
    finally:
        _runtime.shutdown()


def _record_with_unsupported_fields(**configure_kwargs: Any) -> str:
    """Log one record carrying unsupported values and return the rendered line."""
    _runtime.configure(service="svc", target="memory", level="DEBUG", **configure_kwargs)
    try:
        structguru.logger.bind(request=object()).info(
            "kept",
            nested={"items": [1, object()]},
            note="secret=hunter2 ok",
            password=object(),
        )
        _runtime.flush_native()
        return _runtime.drain_messages()[-1]
    finally:
        _runtime.shutdown()


@pytest.mark.parametrize(
    "sensitive_patterns",
    [None, [r"secret=\w+"]],
    ids=["render_line", "render_line_with_config"],
)
def test_native_unsupported_field_keeps_json_record(sensitive_patterns: list[str] | None) -> None:
    # Both JSON branches: the standalone renderer and the one reusing a
    # compiled RedactionConfig. The record ships with markers in place of the
    # unsupported values, and redaction still applies around them.
    record = json.loads(_record_with_unsupported_fields(sensitive_patterns=sensitive_patterns))

    assert record["message"] == "kept"
    assert record["request"] == "<unsupported: object>"
    assert record["nested"] == {"items": [1, "<unsupported: object>"]}
    assert record["password"] == "[REDACTED]"  # key redaction covers markers too
    expected_note = "[REDACTED] ok" if sensitive_patterns else "secret=hunter2 ok"
    assert record["note"] == expected_note


@pytest.mark.parametrize(
    "sensitive_patterns",
    [None, [r"secret=\w+"]],
    ids=["render_line_console", "render_console_with_config"],
)
def test_native_unsupported_field_keeps_console_record(
    sensitive_patterns: list[str] | None,
) -> None:
    line = _record_with_unsupported_fields(
        format="console", colors=False, sensitive_patterns=sensitive_patterns
    )

    assert "kept" in line
    assert 'request="<unsupported: object>"' in line
    assert 'password="[REDACTED]"' in line
    expected_note = "[REDACTED] ok" if sensitive_patterns else "secret=hunter2 ok"
    assert f'note="{expected_note}"' in line


def test_native_unsupported_field_keeps_exception_traceback() -> None:
    try:
        raise RuntimeError("synthetic application failure")
    except RuntimeError as err:
        exc = err

    _runtime.configure(service="svc", target="memory", level="DEBUG")
    try:
        structguru.logger.opt(exception=exc).error("failed", request=object(), status_code=500)
        _runtime.flush_native()
        record = json.loads(_runtime.drain_messages()[-1])
    finally:
        _runtime.shutdown()

    assert record["level"] == "ERROR"
    assert record["status_code"] == 500
    assert record["request"] == "<unsupported: object>"
    assert "RuntimeError: synthetic application failure" in record["exception"]


def _is_caret_line(line: str) -> bool:
    # Exception groups indent their members behind a "|" margin.
    body = line.strip().lstrip("|+ ").strip()
    return bool(body) and set(body) <= set("~^")


def _lookup_missing(data: dict[str, Any]) -> Any:
    return data["a"]["missing"]  # sub-expression failure: carets under ["missing"]


def _capture(raise_fn: Any) -> Any:
    try:
        raise_fn()
    except Exception:
        return sys.exc_info()
    raise AssertionError("expected an exception")


def _raise_chained() -> None:
    try:
        _lookup_missing({"a": {}})
    except KeyError as err:
        raise ValueError("wrapped") from err


def _raise_group() -> None:
    errors = []
    for payload in ({"a": {}}, {"a": {}}):
        try:
            _lookup_missing(payload)
        except KeyError as err:
            errors.append(err)
    raise ExceptionGroup("group", errors)


@pytest.mark.parametrize(
    "raise_fn",
    [lambda: _lookup_missing({"a": {}}), _raise_chained, _raise_group],
    ids=["plain", "chained-cause", "exception-group"],
)
def test_format_exception_without_carets_drops_only_position_markers(raise_fn: Any) -> None:
    exc_info = _capture(raise_fn)
    with_carets = _runtime.format_exception(exc_info)
    without = _runtime.format_exception(exc_info, carets=False)

    assert not any(_is_caret_line(line) for line in without.splitlines())
    expected = "\n".join(line for line in with_carets.splitlines() if not _is_caret_line(line))
    assert without == expected
    assert "Traceback (most recent call last):" in without


def test_configure_exception_carets_false_applies_to_logged_records() -> None:
    exc_info = _capture(lambda: _lookup_missing({"a": {}}))
    if not any(_is_caret_line(line) for line in _runtime.format_exception(exc_info).splitlines()):
        pytest.skip("interpreter emits no position markers (PYTHONNODEBUGRANGES?)")

    def logged_exception(**config: Any) -> str:
        _runtime.configure(service="svc", target="memory", level="DEBUG", **config)
        try:
            structguru.logger.opt(exception=exc_info).error("failed")
            _runtime.flush()
            exception = json.loads(_runtime.drain_messages()[-1])["exception"]
        finally:
            _runtime.shutdown()
        assert isinstance(exception, str)
        return exception

    assert any(_is_caret_line(line) for line in logged_exception().splitlines())
    without = logged_exception(exception_carets=False)
    assert not any(_is_caret_line(line) for line in without.splitlines())
    assert "KeyError: 'missing'" in without


def test_native_logging_call_never_raises_for_field_shape() -> None:
    loop: dict[str, object] = {"n": 1}
    loop["self"] = loop
    deep: object = "leaf"
    for _ in range(80):
        deep = [deep]

    _runtime.configure(service="svc", target="memory", level="DEBUG")
    try:
        structguru.logger.info("shape", loop=loop, deep=deep, counts={200: 3}, big=2**80)
        _runtime.flush_native()
        record = json.loads(_runtime.drain_messages()[-1])
    finally:
        _runtime.shutdown()

    assert record["loop"] == {"n": 1, "self": "<cycle: dict>"}
    assert record["counts"] == {"200": 3}
    assert record["big"] == 2**80
    innermost: object = record["deep"]
    while isinstance(innermost, list):
        innermost = innermost[0]
    assert innermost == "<max depth exceeded>"


@pytest.mark.parametrize("format", ["json", "console"])
@pytest.mark.parametrize("kind", ["isoformat", "dataclass"])
def test_mutating_field_conversion_uses_dictionary_snapshot(format: str, kind: str) -> None:
    from dataclasses import dataclass

    payload: dict[str, Any] = {}

    class ISOValue(dt.date):
        def isoformat(self) -> str:
            payload.clear()
            payload["replacement"] = "after snapshot"
            return "converted"

    @dataclass
    class DataclassValue:
        value: str

        def __getattribute__(self, name: str) -> Any:
            if name == "value":
                payload.clear()
                payload["replacement"] = "after snapshot"
            return object.__getattribute__(self, name)

    payload.update(
        first=ISOValue(2026, 1, 1) if kind == "isoformat" else DataclassValue("converted"),
        second="snapshot retained",
    )
    _runtime.configure(target="memory", format=format, colors=False)
    structguru.logger.info("conversion survives", payload=payload)
    _runtime.flush()
    line = _runtime.drain_messages()[0]
    assert "converted" in line
    assert "snapshot retained" in line
    assert "after snapshot" not in line
    assert payload == {"replacement": "after snapshot"}


def test_standalone_native_renderer_snapshots_top_level_fields() -> None:
    fields: dict[str, Any] = {}

    class ISOValue(dt.date):
        def isoformat(self) -> str:
            fields.clear()
            return "converted"

    fields.update(first=ISOValue(2026, 1, 1), second="retained")
    assert _runtime._RUST is not None
    record = json.loads(_runtime._RUST.render_line(fields, "test", "info", "svc", "message"))
    assert record["first"] == "converted" and record["second"] == "retained"


@pytest.mark.parametrize(
    "redaction",
    [
        {"sensitive_patterns": ["DEMO_VALUE"]},
        {"sensitive_keys": ["LOGGER", "SERVICE"]},
    ],
)
@pytest.mark.parametrize("bound_service", [False, True])
def test_native_metadata_uses_same_redaction_as_user_fields(
    redaction: dict[str, Any],
    bound_service: bool,
) -> None:
    _runtime.configure(target="memory", service="DEMO_VALUE", **redaction)
    log = structguru.Logger(name="DEMO_VALUE")
    if bound_service:
        log = log.bind(service="DEMO_VALUE")
    log.info("metadata", value="ordinary")
    _runtime.flush()
    record = json.loads(_runtime.drain_messages()[0])
    assert record["logger"] == "[REDACTED]"
    assert record["service"] == "[REDACTED]"
    assert record["message"] == "metadata" and record["level"] == "INFO"


@pytest.mark.parametrize("format", ["json", "console"])
@pytest.mark.parametrize("redaction", [False, True], ids=["plain", "with-patterns"])
@pytest.mark.parametrize("stream", [False, True], ids=["native-only", "stream-sink"])
def test_surrogates_in_text_arguments_are_replaced_not_rejected(
    format: str, redaction: bool, stream: bool
) -> None:
    # os.fsdecode() output carries lone surrogates. Field values already map
    # them to U+FFFD; the message, logger, service, and stack arguments must
    # follow the same policy on every render entry point instead of raising.
    surrogate = os.fsdecode(b"/tmp/\xff")
    assert "\udcff" in surrogate
    _runtime.configure(
        service=f"svc{surrogate}",
        target="memory",
        level="DEBUG",
        format=format,
        colors=False,
        sensitive_patterns=[r"secret-\w+"] if redaction else None,
        stream_sink=io.StringIO() if stream else None,
    )
    try:
        log = structguru.Logger(name=f"app{surrogate}")
        log.opt(stack_info=f"Stack (most recent call last):\n  {surrogate}").info(
            f"opened {surrogate}", path=surrogate, **{f"key{surrogate}": "retained"}
        )
        _runtime.flush()
        [line] = _runtime.drain_messages()
    finally:
        _runtime.shutdown()
    assert "\udcff" not in line
    assert "\ufffd" in line
    assert "retained" in line
    if format == "json":
        record = json.loads(line)
        for key in ("message", "logger", "service", "stack", "path"):
            assert "\ufffd" in record[key], key
        assert record[f"key{record['path']}"] == "retained"


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _ in pairs]
    assert len(keys) == len(set(keys)), f"duplicate JSON keys: {keys}"
    return dict(pairs)


def _render_with_patterns(format: str, log: Any, *patterns: str, **config: Any) -> str:
    _runtime.configure(
        target="memory", format=format, colors=False, sensitive_patterns=list(patterns), **config
    )
    try:
        log()
        _runtime.flush()
        [line] = _runtime.drain_messages()
    finally:
        _runtime.shutdown()
    return line.rstrip("\n")


@pytest.mark.parametrize("format", ["json", "console"])
def test_sensitive_patterns_cover_field_keys_at_every_depth(format: str) -> None:
    line = _render_with_patterns(
        format,
        lambda: structguru.logger.info(
            "per-user counts",
            counts={"alice@corp.com": 3, "plain": 1},
            rows=[{"123-45-6789": "ssn-keyed"}],
            **{"bob@corp.com": "x"},
        ),
        r"[\w.]+@[\w.]+",
        r"\b\d{3}-\d{2}-\d{4}\b",
    )
    for canary in ("alice@corp.com", "bob@corp.com", "123-45-6789"):
        assert canary not in line
    if format == "json":
        record = json.loads(line, object_pairs_hook=_unique_keys)
        assert record["counts"] == {"[REDACTED]": 3, "plain": 1}
        assert record["rows"] == [{"[REDACTED]": "ssn-keyed"}]
        assert record["[REDACTED]"] == "x"
    else:
        assert line.endswith(
            '  counts={[REDACTED]:3, plain:1}  rows=[{[REDACTED]:"ssn-keyed"}]  [REDACTED]="x"'
        )


@pytest.mark.parametrize("format", ["json", "console"])
def test_sensitive_patterns_redact_matching_integers(format: str) -> None:
    line = _render_with_patterns(
        format,
        lambda: structguru.logger.info(
            "payment",
            card=4111111111111111,
            nested={"cards": [4111111111111111, 7]},
            big=12345678901234567890123,
            partial=-4111111111111111,
            qty=16,
            ratio=4111111111111111.0,
            flag=True,
        ),
        r"\b\d{16}\b",
        r"\b\d{23}\b",
    )
    assert "4111111111111111," not in line and "12345678901234567890123" not in line
    if format == "json":
        record = json.loads(line)
        assert record["card"] == "[REDACTED]"
        assert record["nested"] == {"cards": ["[REDACTED]", 7]}
        assert record["big"] == "[REDACTED]"
        assert record["partial"] == "-[REDACTED]"
        assert record["qty"] == 16
        assert record["ratio"] == 4111111111111111.0  # floats are not pattern-matched
        assert record["flag"] is True
    else:
        assert '  card="[REDACTED]"  nested={cards:["[REDACTED]", 7]}  big="[REDACTED]"' in line
        assert '  partial="-[REDACTED]"  qty=16  ' in line


def test_sensitive_pattern_capture_groups_apply_to_integers_and_keys() -> None:
    line = _render_with_patterns(
        "json",
        lambda: structguru.logger.info(
            "m", card=4111111111111111, by_card={"4111111111111111": "visa"}
        ),
        r"\b\d{12}(\d{4})\b",
        pattern_replacement="****$1",
    )
    record = json.loads(line)
    assert record["card"] == "****1111"
    assert record["by_card"] == {"****1111": "visa"}


@pytest.mark.parametrize("format", ["json", "console"])
def test_keys_that_collide_after_pattern_redaction_render_once(format: str) -> None:
    line = _render_with_patterns(
        format,
        lambda: structguru.logger.bind(**{"a@corp.com": "bound"}).info(
            "m",
            nested={"x@corp.com": 1, "keep": 2, "y@corp.com": 3},
            **{"b@corp.com": "kwarg"},
        ),
        r"\w+@corp\.com",
    )
    if format == "json":
        pairs = json.loads(line, object_pairs_hook=lambda pairs: pairs)
        # First position, last value — dict assignment semantics.
        assert pairs[0] == ("[REDACTED]", "kwarg")
        assert pairs[1] == ("nested", [("[REDACTED]", 3), ("keep", 2)])
        assert [key for key, _ in pairs].count("[REDACTED]") == 1
    else:
        assert line.endswith('  [REDACTED]="kwarg"  nested={[REDACTED]:3, keep:2}')


def test_sensitive_patterns_cover_structured_exception_keys_and_values() -> None:
    def fail() -> None:
        owner = "carol@corp.com"  # noqa: F841 - captured via f_locals
        raise ValueError("owner carol@corp.com")

    try:
        fail()
    except ValueError as err:
        exc = err
    line = _render_with_patterns(
        "json",
        lambda: structguru.logger.opt(exception=exc).error("failed"),
        r"[\w.]+@[\w.]+",
        structured_exceptions=True,
        exception_include_locals=True,
    )
    assert "carol@corp.com" not in line
    record = json.loads(line)
    assert record["exception"]["message"] == "owner [REDACTED]"


@pytest.mark.parametrize("backtracking", [False, True])
def test_invalid_redaction_pattern_diagnostic_omits_source(backtracking: bool) -> None:
    from structguru import Settings

    pattern = "SYNTHETIC_PATTERN_CANARY["
    settings = Settings(
        target="memory",
        sensitive_patterns=["valid", pattern],
        allow_backtracking_patterns=backtracking,
    )
    with pytest.raises(ValueError) as captured:
        structguru.configure(settings)
    import traceback

    diagnostic = "".join(traceback.format_exception(captured.value))
    assert "SYNTHETIC_PATTERN_CANARY" not in diagnostic
    assert "sensitive_patterns[1]" in diagnostic


@pytest.mark.parametrize("codepoint", range(0x206A, 0x2070))
def test_console_escapes_deprecated_format_controls(codepoint: int) -> None:
    char = chr(codepoint)
    structguru.configure(target="memory", format="console", colors=False)
    structguru.logger.info(f"unsafe{char}message", value=f"unsafe{char}value")
    _runtime.flush()
    [line] = _runtime.drain_messages()
    assert char not in line
    assert f"\\u{codepoint:04x}" in line


@pytest.mark.parametrize(
    "codepoint",
    [
        0x0600,
        0x06DD,
        0x070F,
        0x180E,
        0x2060,
        0x2064,
        0xFEFF,
        0xFFF9,
        0x110BD,
        0x13430,
        0x1BCA0,
        0x1D173,
        0xE0001,
        0xE0020,
        0xE0041,
        0xE007F,
    ],
)
def test_console_escapes_invisible_format_characters(codepoint: int) -> None:
    """Every format character invisible in any font is escaped.

    Otherwise a value could hide payload in them that a reader never sees.
    """
    char = chr(codepoint)
    structguru.configure(target="memory", format="console", colors=False)
    structguru.logger.info(f"unsafe{char}message", value=f"unsafe{char}value")
    _runtime.flush()
    [line] = _runtime.drain_messages()
    assert char not in line
    prefix = f"\\u{codepoint:04x}" if codepoint <= 0xFFFF else f"\\U{codepoint:08x}"
    assert prefix in line


@pytest.mark.parametrize("codepoint", [0x00AD, 0x200B, 0x200C, 0x200D])
def test_console_keeps_natural_text_joiners_literal(codepoint: int) -> None:
    """The soft hyphen and the three joiners carry meaning and stay as written.

    Emoji sequences and Arabic and Indic scripts use them between characters.
    """
    char = chr(codepoint)
    structguru.configure(target="memory", format="console", colors=False)
    structguru.logger.info(f"natural{char}text")
    _runtime.flush()
    [line] = _runtime.drain_messages()
    assert f"natural{char}text" in line


@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.parametrize("reject_truth_test", [False, True])
def test_exception_instances_never_require_truth_testing(
    structured: bool, reject_truth_test: bool
) -> None:
    class ApplicationError(Exception):
        def __bool__(self) -> bool:
            if reject_truth_test:
                raise TypeError("no truth value")
            return False

    error = ApplicationError("original failure")
    structguru.configure(target="memory", structured_exceptions=structured)
    with pytest.raises(ApplicationError) as caught, structguru.logger.catch(reraise=True):
        raise error
    assert caught.value is error
    structguru.logger.error("explicit", exc_info=error)
    structguru.logger.opt(exception=error).error("opt")
    structguru.logger.opt(exception=error).error("disabled", exc_info=False)
    structguru.flush()
    *records, disabled = [json.loads(line) for line in _runtime.drain_messages()]
    assert len(records) == 3
    assert "exception" not in disabled
    for record in records:
        if structured:
            assert record["exception"]["message"] == "original failure"
        else:
            assert "ApplicationError: original failure" in record["exception"]


@pytest.mark.parametrize("wide", [False, True])
@pytest.mark.parametrize("limit", ["nodes", "bytes"])
def test_conversion_budget_follows_merged_fields_across_paths(wide: bool, limit: str) -> None:
    extra = {f"key{i}": i for i in range(65 if wide else 0)}
    limits = (
        {"max_record_nodes": 1 + len(extra)}
        if limit == "nodes"
        else {"max_record_bytes": 2048 if wide else 256}
    )
    oversized = ["x" * 3000]
    results = []
    for hooks in (
        {},
        {"stream_sink": io.StringIO()},
        {"metric_processor": lambda *_: None},
        {"sentry_processor": lambda *_: None},
    ):
        structguru.configure(target="memory", **limits, **hooks)
        with structguru.logger.contextualize(x=oversized):
            log = structguru.logger.bind(x=oversized)
            log.info("kept", x=2, **extra)
            log.info("over", **extra)
        structguru.flush()
        kept, truncated = [json.loads(line) for line in _runtime.drain_messages()]
        assert kept["message"] == "kept" and kept["x"] == 2
        assert list(kept)[: len(extra) + 1] == ["x", *extra]
        assert truncated["message"] == "<record truncated>"
        assert structguru.writer_metrics()["records_truncated"] == 1
        results.append(_without_ts(kept))
    assert all(record == results[0] for record in results)


def test_control_keywords_and_replaced_exception_do_not_use_the_budget() -> None:
    structguru.configure(target="memory", max_record_nodes=1)
    structguru.logger.info("one", x=1, stack_info=False, exc_info=False)
    structguru.logger.error("two", exception=["old"], exc_info=ValueError("real"))
    structguru.flush()
    one, two = [json.loads(line) for line in _runtime.drain_messages()]
    assert one["x"] == 1
    assert two["exception"] == "ValueError: real"


def test_budget_ignores_context_aliases_shadowed_by_one_call_field() -> None:
    for hooks in ({}, {"metric_processor": lambda *_: None}):
        structguru.configure(target="memory", max_record_nodes=1, **hooks)
        # Both surrogate keys normalize to the same replacement character.
        with structguru.logger.contextualize(**{chr(0xD800): 1, chr(0xD801): 2}):
            structguru.logger.info("merged", **{"\ufffd": 3})
        structguru.flush()
        [line] = _runtime.drain_messages()
        assert json.loads(line)["\ufffd"] == 3
        assert structguru.writer_metrics()["records_truncated"] == 0
