"""Preserve sensitive mapping-key identity through native conversion."""

from __future__ import annotations

import enum
import io
import json
import logging
from typing import Any

import pytest

import structguru
from structguru import _runtime
from structguru.integrations.stdlib import StructguruHandler


class Key(enum.Enum):
    password = 1
    ordinary = "AUTHORIZATION"
    private = 2


class IntegerKey(enum.IntEnum):
    PASSWORD = 3


class StringKey(enum.StrEnum):
    password = "public"


@pytest.mark.parametrize("format", ["json", "console"])
@pytest.mark.parametrize(
    "key", [b"AUTHORIZATION", Key.password, Key.ordinary, IntegerKey.PASSWORD, StringKey.password]
)
@pytest.mark.parametrize("route", ["ordinary", "captured", "stdlib"])
def test_sensitive_original_keys_are_redacted_before_all_outputs(
    format: str, key: object, route: str, recwarn: pytest.WarningsRecorder
) -> None:
    delivered: list[str] = []
    events: list[dict[str, Any]] = []

    def sentry(_logger: Any, _method: str, fields: dict[str, Any]) -> dict[str, Any]:
        events.append(fields)
        return fields

    _runtime.configure(
        target="memory",
        format=format,
        colors=False,
        sentry_processor=sentry if route == "captured" else None,
    )
    sink = structguru.logger.add(delivered.append) if route == "captured" else None
    try:
        payload = [{key: "CANARY", "safe": 42}]
        if route == "stdlib":
            record = logging.LogRecord("foreign", logging.INFO, "", 1, "record", (), None)
            record.payload = payload
            StructguruHandler().handle(record)
        else:
            structguru.logger.info("record", payload=payload)
        _runtime.flush()
        [line] = _runtime.drain_messages()
        assert "CANARY" not in line
        assert "42" in line and "[REDACTED]" in line
        assert all("CANARY" not in str(w.message) for w in recwarn)
        if sink is not None:
            assert len(delivered) == len(events) == 1
            assert "CANARY" not in delivered[0]
            assert "CANARY" not in json.dumps(events)
    finally:
        if sink is not None:
            structguru.logger.remove(sink)


def test_bytes_keys_keep_distinct_names_instead_of_collapsing() -> None:
    _runtime.configure(target="memory")
    structguru.logger.info(
        "record", payload={b"first": "one", b"authorization": "CANARY", b"last": "two"}
    )
    _runtime.flush()
    [line] = _runtime.drain_messages()
    assert json.loads(line)["payload"] == {
        "first": "one",
        "authorization": "[REDACTED]",
        "last": "two",
    }


@pytest.mark.parametrize("keys", [[], ["PRIVATE"]])
def test_original_key_redaction_respects_replaced_sensitive_keys(keys: list[str]) -> None:
    _runtime.configure(target="memory", sensitive_keys=keys)
    structguru.logger.info(
        "record", payload={Key.private: "value", b"PRIVATE": "bytes", "password": "retained"}
    )
    _runtime.flush()
    [line] = _runtime.drain_messages()
    payload = json.loads(line)["payload"]
    assert payload == {
        "2": "[REDACTED]" if keys else "value",
        "PRIVATE": "[REDACTED]" if keys else "bytes",
        "password": "retained",
    }


@pytest.mark.parametrize("sensitive_last", [False, True])
def test_enum_key_collisions_retain_last_value_and_its_policy(sensitive_last: bool) -> None:
    pairs = [(Key.password, "CANARY"), ("1", "visible")]
    if sensitive_last:
        pairs.reverse()
    _runtime.configure(target="memory")
    structguru.logger.info("record", payload=dict(pairs))
    _runtime.flush()
    [line] = _runtime.drain_messages()
    assert json.loads(line)["payload"] == {"1": "[REDACTED]" if sensitive_last else "visible"}


def test_string_enum_top_level_field_uses_its_member_name() -> None:
    _runtime.configure(target="memory")
    structguru.logger.bind(**{StringKey.password: "CANARY"}).info("record")
    _runtime.flush()
    [line] = _runtime.drain_messages()
    assert json.loads(line)["public"] == "[REDACTED]"


def test_custom_isoformat_and_uuid_impostors_are_never_executed() -> None:
    calls: list[str] = []

    class ISO:
        def isoformat(self) -> str:
            calls.append("isoformat")
            return "CANARY"

    class UUID:
        hex = "value"
        int = 1

        def __str__(self) -> str:
            calls.append("str")
            return "CANARY"

    class EnumImpostor:
        __members__ = {}

        @property
        def value(self) -> str:
            calls.append("value")
            return "CANARY"

    _runtime.configure(target="memory")
    structguru.logger.info("record", iso=ISO(), uuid=UUID(), enum=EnumImpostor(), safe=42)
    _runtime.flush()
    [line] = _runtime.drain_messages()
    assert calls == []
    assert "CANARY" not in line
    assert json.loads(line)["iso"] == "<unsupported: ISO>"
    assert json.loads(line)["uuid"] == "<unsupported: UUID>"
    assert json.loads(line)["enum"] == "<unsupported: EnumImpostor>"


@pytest.mark.parametrize("target", ["file", "stream"])
def test_key_redaction_reaches_file_and_stream_sinks(target: str, tmp_path: Any) -> None:
    stream = io.StringIO()
    path = tmp_path / "redacted.jsonl"
    if target == "file":
        _runtime.configure(target="null", file_path=str(path))
    else:
        _runtime.configure(target="null", stream_sink=stream)
    structguru.logger.info(
        "record", payload={b"authorization": "CANARY", Key.password: "CANARY", "safe": 42}
    )
    _runtime.flush()
    line = path.read_text() if target == "file" else stream.getvalue()
    assert "CANARY" not in line
    assert json.loads(line)["payload"] == {
        "authorization": "[REDACTED]",
        "1": "[REDACTED]",
        "safe": 42,
    }


def test_unreadable_enum_identity_fails_closed_and_preserves_control_exceptions() -> None:
    import structguru._rust as rust

    class Unreadable(enum.StrEnum):
        password = "public"

        def __getattribute__(self, name: str) -> Any:
            if name == "_name_":
                raise ValueError("identity unavailable")
            return super().__getattribute__(name)

    assert rust._convert_value_debug({Unreadable.password: "CANARY", "safe": 42}) == {
        "public": "[REDACTED]",
        "safe": 42,
    }

    class Interrupted(enum.StrEnum):
        password = "public"

        def __getattribute__(self, name: str) -> Any:
            if name == "_name_":
                raise KeyboardInterrupt
            return super().__getattribute__(name)

    with pytest.raises(KeyboardInterrupt):
        rust._convert_value_debug({Interrupted.password: "value"})


def test_bytes_key_decoding_is_bounded_and_strict() -> None:
    import structguru._rust as rust

    assert rust._convert_value_debug({b"a" * 128: 1}) == {"a" * 128: 1}
    assert rust._convert_value_debug({b"a" * 129: 1}) == {"<unsupported: bytes>": 1}
    assert rust._convert_value_debug({b"\xff": 1}) == {"<unsupported: bytes>": 1}


@pytest.mark.parametrize("format", ["json", "console"])
@pytest.mark.parametrize("capture", [True, False])
def test_enum_identity_survives_merge_and_template_lookup(format: str, capture: bool) -> None:
    class BinaryKey(bytes, enum.Enum):
        PASSWORD = b"public"

    events: list[dict[str, Any]] = []
    structguru.configure(
        target="memory",
        format=format,
        colors=False,
        sentry_processor=(lambda _, m, e: events.append(e)) if capture else None,
    )
    fields = {StringKey.password: "CANARY"}
    log = structguru.logger.bind(public="old")
    log.info("merge", **fields)
    log.bind(**fields).info("bind")
    log.info("binary", data={BinaryKey.PASSWORD: "CANARY"})
    log.info("{public}", **fields)
    log.info("{data[public]}", data=fields)
    log.info("{data[3]}", data={IntegerKey.PASSWORD: "CANARY"})
    with structguru.logger.contextualize(public="old"), structguru.logger.contextualize(**fields):
        structguru.logger.info("context")
    structguru.flush()
    lines = _runtime.drain_messages()
    assert len(lines) == 7
    assert all("CANARY" not in line and "[REDACTED]" in line for line in lines)
    assert "CANARY" not in str(events)
    assert len(events) == (7 if capture else 0)


def test_unreadable_enum_alias_and_unicode_template_key_fail_closed() -> None:
    class Unreadable(enum.StrEnum):
        password = "public"

        def __getattribute__(self, name: str) -> Any:
            if name == "_name_":
                raise ValueError
            return super().__getattribute__(name)

    structguru.configure(target="memory", sensitive_keys=["²", "password"])
    structguru.logger.info("{²}", **{"²": "CANARY"})
    structguru.logger.info("{data[public]}", data={Unreadable.password: "CANARY"})
    structguru.flush()
    lines = _runtime.drain_messages()
    assert [json.loads(line)["message"] for line in lines] == ["[REDACTED]"] * 2
    assert "CANARY" not in str(lines)
