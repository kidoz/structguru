from __future__ import annotations

import io
import json
import logging
import os
import subprocess
import sys
import threading
from dataclasses import FrozenInstanceError, replace
from typing import Any

import pytest

from structguru import (
    Settings,
    _runtime,
    configure,
    flush,
    get_config,
    logger,
    set_level,
    shutdown,
    update,
)
from structguru._native_env import autoconfigure_from_env


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in os.environ:
        if name.startswith("STRUCTGURU_") or name == "LOG_LEVEL":
            monkeypatch.delenv(name)


def test_environment_precedence_and_explicit_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    monkeypatch.setenv("STRUCTGURU_LEVEL", "DEBUG")
    monkeypatch.setenv("STRUCTGURU_SERVICE", "environment")
    monkeypatch.setenv("STRUCTGURU_TARGET", "memory")
    monkeypatch.setenv("STRUCTGURU_NATIVE_TARGET", "invalid")
    configure(service="application")
    assert get_config() == Settings(service="application", target="memory", level="DEBUG")
    configure(level="INFO", service="app")
    assert get_config() == Settings(target="memory")


def test_explicit_overrides_skip_invalid_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STRUCTGURU_LEVEL", "typo")
    monkeypatch.setenv("STRUCTGURU_SAMPLE_RATE", "bad")
    monkeypatch.setenv("STRUCTGURU_RATE_LIMIT", "bad/bad")
    configure(
        target="memory", level="INFO", sample_rate=1.0, rate_limit_max=None, rate_limit_period=60.0
    )
    assert get_config() == Settings(target="memory")
    with pytest.raises(ValueError, match="level"):
        Settings.from_env({"STRUCTGURU_LEVEL": "typo"})


def test_legacy_environment_names_and_partial_rate_override() -> None:
    settings = Settings.from_env(
        {
            "LOG_LEVEL": "debug",
            "STRUCTGURU_NATIVE_TARGET": "memory",
            "STRUCTGURU_NATIVE_SAMPLE_RATE": "0.5",
            "STRUCTGURU_NATIVE_RATE_LIMIT": "20/2.5",
        },
        rate_limit_max=None,
    )
    assert settings.level == "DEBUG"
    assert settings.target == "memory"
    assert settings.sample_rate == 0.5
    assert settings.rate_limit_max is None
    assert settings.rate_limit_period == 2.5


def test_settings_base_ignores_environment_and_preserves_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("STRUCTGURU_SAMPLE_RATE", "invalid")
    keys = ["custom"]
    stream = io.StringIO()
    records: list[str] = []
    callback = records.append
    settings = Settings(
        target="memory", sensitive_keys=keys, stream_sink=stream, callable_sinks=[callback]
    )
    keys.append("changed")
    assert settings.sensitive_keys == ("custom",)
    with pytest.raises(FrozenInstanceError):
        settings.service = "changed"  # type: ignore[misc]
    configure(settings, service="application")
    active = get_config()
    assert active is not None
    assert active.stream_sink is stream
    assert active.callable_sinks == (callback,)
    logger.info("test", custom="private")
    flush()
    assert json.loads(records[0])["custom"] == "[REDACTED]"


def test_configure_replaces_settings_and_explicit_none_and_false_win() -> None:
    settings = Settings(target="memory", service="original", otel=True, sensitive_keys=["custom"])
    configure(settings, otel=False, sensitive_keys=None)
    assert get_config() == replace(settings, otel=False, sensitive_keys=None)
    configure(target="memory")
    assert get_config() == Settings(target="memory")


@pytest.mark.parametrize("level", ["INF", "debugg", "", -1, True, 1.5, None])
def test_invalid_levels_leave_active_runtime_untouched(level: Any) -> None:
    configure(target="memory")
    state = _runtime.current_runtime()
    for change in (configure, update, set_level):
        with pytest.raises(ValueError, match="level"):
            change(level=level)
        assert _runtime.current_runtime() is state


@pytest.mark.parametrize("level", ["warn", "FaTaL", "NOTSET", "TRACE", logging.WARNING, 25])
def test_valid_level_thresholds(level: str | int) -> None:
    configure(target="memory", level=level)
    logger.debug("debug")
    logger.warning("warning")
    flush()
    messages = [json.loads(line)["message"] for line in _runtime.drain_messages()]
    if level == "FaTaL":
        assert messages == []
    elif level in ("NOTSET", "TRACE"):
        assert messages == ["debug", "warning"]
    else:
        assert messages == ["warning"]


def test_update_preserves_options_and_does_not_reread_env(monkeypatch: pytest.MonkeyPatch) -> None:
    configure(
        service="application", target="memory", sensitive_patterns=["private"], rate_limit_max=5
    )
    monkeypatch.setenv("STRUCTGURU_SERVICE", "other")
    monkeypatch.setenv("STRUCTGURU_LEVEL", "invalid")
    update(structured_exceptions=True)
    settings = get_config()
    assert settings is not None
    assert settings.service == "application"
    assert settings.sensitive_patterns == ("private",)
    assert settings.rate_limit_max == 5
    assert settings.structured_exceptions
    update(sensitive_patterns=None)
    assert get_config() == replace(settings, sensitive_patterns=None)


def test_level_updates_preserve_queued_records_and_rate_limit_state() -> None:
    records: list[str] = []
    configure(
        target="memory",
        rate_limit_max=1,
        rate_limit_period=3600,
        callable_sinks=[records.append],
    )
    channel = _runtime._callable_dispatcher._channel
    logger.info("same message")
    state = _runtime.current_runtime()
    assert state is not None
    update(level="DEBUG")
    set_level(logging.DEBUG)
    current = _runtime.current_runtime()
    assert current is not None
    assert current.writer is state.writer
    assert current.record_filter is state.record_filter
    assert _runtime._callable_dispatcher._channel is channel
    logger.info("same message")
    flush()
    assert len(_runtime.drain_messages()) == 1
    assert len(records) == 1
    assert get_config() == replace(state.settings, level=logging.DEBUG)
    update()
    assert _runtime.current_runtime() is current


def test_update_retries_when_another_update_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    configure(target="memory")
    ready = threading.Event()
    proceed = threading.Event()
    original = _runtime._RUST
    assert original is not None

    class DelayedWriterFactory:
        def __getattr__(self, name: str) -> Any:
            return getattr(original, name)

        def _NativeStringWriter(self, *args: Any, **kwargs: Any) -> Any:
            writer = original._NativeStringWriter(*args, **kwargs)
            ready.set()
            assert proceed.wait(5)
            return writer

    monkeypatch.setattr(_runtime, "_RUST", DelayedWriterFactory())
    errors: list[BaseException] = []

    def change_service() -> None:
        try:
            update(service="changed")
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=change_service)
    thread.start()
    try:
        assert ready.wait(5)
        update(level="DEBUG")
    finally:
        proceed.set()
        thread.join(5)
    assert not thread.is_alive()
    assert not errors
    assert get_config() == Settings(target="memory", service="changed", level="DEBUG")


@pytest.mark.parametrize(
    "changes",
    [
        {"target": "invalid"},
        {"maxsize": -1},
        {"sample_rate": float("nan")},
        {"rate_limit_period": float("inf")},
        {"file_max_bytes": "50 MB"},
        {"colors": "false"},
        {"sensitive_keys": "password"},
        {"unknown": True},
    ],
)
def test_mapping_validation(changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        Settings.from_mapping(changes)


def test_native_failure_preserves_settings_and_writer() -> None:
    configure(target="memory", service="original")
    state = _runtime.current_runtime()
    with pytest.raises(ValueError, match="sensitive_patterns"):
        update(service="failed", sensitive_patterns=["("])
    assert _runtime.current_runtime() is state
    logger.info("still working")
    flush()
    assert json.loads(_runtime.drain_messages()[0])["service"] == "original"


def test_unconfigured_state() -> None:
    shutdown()
    assert get_config() is None
    with pytest.raises(RuntimeError, match="not configured"):
        update(level="DEBUG")
    set_level("DEBUG")
    assert get_config() is None


def test_explicit_configure_works_with_import_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STRUCTGURU_AUTOCONFIGURE", "0")
    monkeypatch.setenv("STRUCTGURU_FORMAT", "console")
    configure(target="memory", colors=False)
    logger.info("visible")
    flush()
    assert "[INFO    ] visible" in _runtime.drain_messages()[0]


@pytest.mark.parametrize(
    "environ, success",
    [
        ({"STRUCTGURU_AUTOCONFIGURE": "0", "STRUCTGURU_LEVEL": "invalid"}, True),
        ({"STRUCTGURU_AUTOCONFIGURE": "0", "STRUCTGURU_LEGACY": "0"}, True),
        (
            {
                "STRUCTGURU_AUTOCONFIGURE": "1",
                "STRUCTGURU_LEGACY": "1",
                "STRUCTGURU_LEVEL": "invalid",
            },
            False,
        ),
        ({"STRUCTGURU_LEVEL": "invalid"}, False),
        ({"STRUCTGURU_AUTOCONFIGURE": "invalid"}, False),
    ],
)
def test_import_configuration_switches(environ: dict[str, str], success: bool) -> None:
    result = subprocess.run(
        [sys.executable, "-B", "-c", "import structguru; assert structguru.get_config() is None"],
        env={**os.environ, **environ},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert (result.returncode == 0) is success, result.stderr
    if not success:
        assert "ValueError" in result.stderr


@pytest.mark.parametrize("change", [update, set_level])
@pytest.mark.parametrize("format", ["json", "console"])
def test_level_change_during_record_preserves_all_deliveries(change: Any, format: str) -> None:
    callbacks: list[str] = []
    sentry: list[dict[str, Any]] = []

    def metrics(*args: Any) -> None:
        # Deterministically cross the level-change boundary mid-record.
        change(level="ERROR")

    configure(
        target="memory",
        format=format,
        colors=False,
        metric_processor=metrics,
        callable_sinks=[callbacks.append],
        sentry_processor=lambda _, method, event: sentry.append(event),
    )
    logger.info("already admitted")
    logger.info("now filtered")
    flush()
    lines = _runtime.drain_messages()
    assert len(lines) == 1
    assert callbacks == lines
    assert [event["event"] for event in sentry] == ["already admitted"]


@pytest.mark.parametrize("destination", ["metric", "sentry", "stream"])
def test_a_hook_that_logs_does_not_recurse(destination: str) -> None:
    """A record logged inside a hook reaches the writer, and skips the hooks.

    The hook used to be invoked again for that record, and so on up to the
    recursion limit: about 170 records from one, with no diagnostic.
    """
    calls = {"metric": 0, "sentry": 0, "stream": 0}

    def metric(_logger: object, _method: str, _event: dict[str, Any]) -> None:
        calls["metric"] += 1
        logger.info("from the hook")

    def sentry(_logger: object, _method: str, _event: dict[str, Any]) -> None:
        calls["sentry"] += 1
        logger.info("from the hook")

    class Stream:
        def write(self, line: str) -> None:
            calls["stream"] += 1
            logger.info("from the hook")

    configure(
        target="memory",
        metric_processor=metric if destination == "metric" else None,
        sentry_processor=sentry if destination == "sentry" else None,
        stream_sink=Stream() if destination == "stream" else None,
    )
    logger.info("trigger")
    flush()
    messages = [json.loads(line)["message"] for line in _runtime.drain_messages()]
    # The metric hook runs before its record is rendered and enqueued; the
    # Sentry and stream hooks run after.
    expected = (
        ["from the hook", "trigger"] if destination == "metric" else ["trigger", "from the hook"]
    )
    assert messages == expected
    assert calls[destination] == 1
    assert sum(calls.values()) == 1


def test_hooks_observe_the_record_without_transforming_it() -> None:
    """Hooks see the record as logged and cannot change what is rendered.

    `metric_processor` runs before redaction and sees cleartext fields. Its
    return value, and anything it writes into the mapping it was given, leave
    the record unchanged.
    """
    lines: list[str] = []
    sentry: list[dict[str, Any]] = []

    def metrics(_logger: object, method: str, event: dict[str, Any]) -> dict[str, Any]:
        assert method == "info"
        assert event["password"] == "SYNTHETIC_CLEARTEXT"
        event["password"] = "changed"
        event["injected"] = "not a field"
        return {"message": "replaced"}

    configure(
        target="memory",
        metric_processor=metrics,
        callable_sinks=[lines.append],
        sentry_processor=lambda _logger, method, event: sentry.append(event),
    )
    logger.info("as logged", password="SYNTHETIC_CLEARTEXT", keep=1)
    flush()

    rendered = _runtime.drain_messages()
    assert rendered == lines
    assert len(rendered) == 1
    [record] = [json.loads(line) for line in rendered]
    assert record["message"] == "as logged"
    assert record["password"] == "[REDACTED]"
    assert record["keep"] == 1
    assert "injected" not in record
    assert "SYNTHETIC_CLEARTEXT" not in rendered[0]
    # The Sentry hook receives what the renderer produced: the redacted event.
    [event] = sentry
    assert event["event"] == "as logged"
    assert event["password"] == "[REDACTED]"
    assert "injected" not in event


@pytest.mark.parametrize(
    "environ, level",
    [({"LOG_LEVEL": "10"}, 10), ({"STRUCTGURU_LEVEL": " 25 "}, 25), ({"LOG_LEVEL": "0"}, 0)],
)
def test_numeric_environment_levels_are_integer_thresholds(
    environ: dict[str, str], level: int
) -> None:
    assert Settings.from_env(environ).level == level


@pytest.mark.parametrize("value", ["-5", "1.5", "²"])
def test_non_integer_numeric_environment_levels_are_rejected(value: str) -> None:
    with pytest.raises(ValueError, match="level must be"):
        Settings.from_env({"STRUCTGURU_LEVEL": value})


def test_import_accepts_a_numeric_level_environment_value() -> None:
    result = subprocess.run(
        [sys.executable, "-B", "-c", "import structguru; print(structguru.get_config().level)"],
        env={**os.environ, "LOG_LEVEL": "10", "STRUCTGURU_TARGET": "null"},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "10"


@pytest.mark.parametrize("value", ["", "   "])
def test_blank_environment_values_count_as_unset(value: str) -> None:
    """An empty placeholder in a deployment manifest must not fail the import.

    ``LOG_LEVEL`` in particular is a generic name that other tooling sets.
    """
    for name in (
        "STRUCTGURU_LEVEL",
        "STRUCTGURU_SERVICE",
        "STRUCTGURU_TARGET",
        "STRUCTGURU_FORMAT",
        "STRUCTGURU_SAMPLE_RATE",
        "STRUCTGURU_RATE_LIMIT",
    ):
        assert Settings.from_env({name: value}) == Settings(), name
    # A blank preferred name falls through to the next name for the option.
    assert Settings.from_env({"STRUCTGURU_LEVEL": value, "LOG_LEVEL": "debug"}).level == "DEBUG"
    assert autoconfigure_from_env({"STRUCTGURU_AUTOCONFIGURE": value}) is True
    legacy = {"STRUCTGURU_AUTOCONFIGURE": value, "STRUCTGURU_LEGACY": "1"}
    assert autoconfigure_from_env(legacy) is False


def test_import_ignores_blank_environment_values() -> None:
    environ = {
        name: ""
        for name in (
            "LOG_LEVEL",
            "STRUCTGURU_FORMAT",
            "STRUCTGURU_TARGET",
            "STRUCTGURU_SAMPLE_RATE",
            "STRUCTGURU_RATE_LIMIT",
            "STRUCTGURU_AUTOCONFIGURE",
        )
    }
    result = subprocess.run(
        [sys.executable, "-B", "-c", "import structguru; assert structguru.get_config()"],
        env={**os.environ, **environ},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_atexit_handlers_registered_before_explicit_configure_still_log() -> None:
    code = (
        "import atexit\n"
        "import structguru\n"
        "atexit.register(lambda: structguru.logger.info('bye from atexit'))\n"
        "structguru.configure(service='late')\n"
        "structguru.logger.info('hello')\n"
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", code],
        env={**os.environ, "STRUCTGURU_AUTOCONFIGURE": "0"},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    messages = [json.loads(line)["message"] for line in result.stdout.splitlines()]
    assert messages == ["hello", "bye from atexit"]


@pytest.mark.parametrize("value", [2**63, 2**100])
def test_level_rejects_native_overflow_consistently(value: int) -> None:
    for operation in (
        lambda: Settings(level=value),
        lambda: configure(level=value),
        lambda: set_level(value),
        lambda: logger.add(lambda line: None, level=value),
    ):
        with pytest.raises(ValueError, match="level must"):
            operation()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("max_record_nodes", 0),
        ("max_record_bytes", 255),
        ("max_context_bytes", 1),
        ("max_record_bytes", True),
    ],
)
def test_invalid_resource_limit_preserves_runtime(key: str, value: int) -> None:
    configure(target="null")
    before = get_config()
    with pytest.raises(ValueError, match=key):
        update(**{key: value})
    assert get_config() is before


@pytest.mark.parametrize("output", ["json", "console"])
@pytest.mark.parametrize("capture", [True, False])
def test_record_budgets_are_shared_across_fields_and_sinks(output: str, capture: bool) -> None:
    events: list[dict[str, Any]] = []
    lines: list[str] = []
    configure(
        target="memory",
        format=output,
        colors=False,
        max_record_nodes=10,
        max_record_bytes=256,
        sentry_processor=(lambda _, m, e: events.append(e)) if capture else None,
        callable_sinks=[lines.append] if capture else None,
    )
    shared: Any = ["CANARY"]
    for _ in range(12):
        shared = [shared, shared]
    logger.info("nested", data=shared)
    logger.bind(a=list(range(5))).info("merged", b=list(range(5)))
    logger.info("CANARY" + "é" * 126)
    logger.info("escaped", x="\0" * 100)
    logger.info("normal", safe=42)
    flush()
    records = _runtime.drain_messages()
    assert len(records) == 5
    assert all(len(line.encode()) <= 256 for line in records)
    assert all("<record truncated>" in line for line in records[:-1])
    assert "CANARY" not in str(records)
    assert "normal" in records[-1] and "42" in records[-1]
    if output == "json":
        assert all(json.loads(line)["level"] == "INFO" for line in records)
    if capture:
        assert lines == records
        assert [event["event"] for event in events] == ["<record truncated>"] * 4 + ["normal"]
    assert _runtime.writer_metrics()["records_truncated"] == 4
    update(level="DEBUG")
    assert _runtime.writer_metrics()["records_truncated"] == 4
    update(max_record_nodes=100)
    assert _runtime.writer_metrics()["records_truncated"] == 0


def test_wide_record_merge_respects_precedence_and_conversion_budget() -> None:
    configure(target="memory", max_record_nodes=100)
    fields = {f"k{i}": i for i in range(100)}
    with logger.contextualize(k2=-1):
        log = logger.bind(k1=-1)
        log.info("fits", **fields)
        log.info("too big", **fields, extra=True)
    flush()
    first, second = map(json.loads, _runtime.drain_messages())
    assert {key: first[key] for key in fields} == fields
    assert second["message"] == "<record truncated>"
