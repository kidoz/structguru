"""Brace formatting and pre-interpolation redaction for the logger facade."""

from __future__ import annotations

import _string  # type: ignore[import-not-found]
import enum
import functools
import importlib
import re
import string
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any, TypeAlias, cast

from structguru import _runtime
from structguru.exceptions import _redacted_message_repr, _repr_sensitive
from structguru.redaction import DEFAULT_SENSITIVE_KEYS

_NO_KEYS: frozenset[str] = frozenset()
# Logging controls, not template arguments: alone they never trigger formatting.
_CONTROL_KWARGS = frozenset({"exc_info", "stack_info"})
# Templates longer than this are parsed on every call instead of cached, so the
# caches never pin large (and unredacted) dynamic message text.
_MAX_CACHED_TEMPLATE = 512
_REDACTED = "[REDACTED]"
_FORMATTER = string.Formatter()
_FIELD_PART = re.compile(r"\.([^.\[]*)|\[([^\]]*)\]")
_MAX_FORMAT_SIZE = 1024
# Read the width and precision prefixes of Python's mini-language. An
# alignment fill can itself be a digit, so skip it before reading the size.
_FORMAT_SPEC_SIZES = re.compile(
    r"(?:.[<>=^]|[<>=^])?[-+ ]?z?#?0?(\d*)[_,]?(?:\.(\d*))?", re.DOTALL
)

# Argument types formatted as themselves: never containers to redact.
_SCALAR_TYPES = frozenset({str, int, float, bool, type(None)})
_OBJECT_STR: object = object.__str__
_OBJECT_FORMAT: object = object.__format__

# (placeholder roots consumed from kwargs, lower-cased names on every path,
#  whether a name is a default sensitive key, whether a path or format spec
#  requires the guarded formatter)
_Template: TypeAlias = tuple[frozenset[str], frozenset[str], bool, bool]


def _oversized_format_spec(spec: str) -> bool:
    """Check a literal or expanded format spec for oversized dimensions."""
    match = _FORMAT_SPEC_SIZES.match(spec)
    if match is None:
        return False
    for digits in match.groups(default=""):
        # Stop before converting a long run of digits into a large integer.
        size = 0
        for digit in digits:
            size = size * 10 + int(digit)
            if size > _MAX_FORMAT_SIZE:
                return True
    return False


def _python_field_path(field_name: str) -> tuple[str, list[str]]:
    """Split a replacement field name into its root and attribute/index names."""
    end = len(field_name)
    for separator in ".[":
        position = field_name.find(separator)
        if 0 <= position < end:
            end = position
    parts = [attribute or index for attribute, index in _FIELD_PART.findall(field_name, end)]
    return field_name[:end], parts


_template_native = importlib.import_module("structguru._rust")
_field_path = cast(
    "Callable[[str], tuple[str, list[str]]]",
    functools.partial(_template_native._template_field_path, _python_field_path),
)
# Preserve CPython brace grammar and Unicode behavior while collecting names
# and classifying specs in one pass. The bounded LRU caches both results.
_parse_template = cast(
    "Callable[[str], _Template | Exception]",
    functools.partial(
        _template_native._analyze_template,
        _FORMATTER.parse,
        _python_field_path,
        DEFAULT_SENSITIVE_KEYS,
        _oversized_format_spec,
    ),
)


_extract_format_keys = functools.lru_cache(maxsize=1024)(_parse_template)


def _template_key(msg: str) -> str | int:
    """Key a long template by its hash so the warning cache holds no text."""
    return msg if len(msg) <= _MAX_CACHED_TEMPLATE else hash(msg)


@functools.lru_cache(maxsize=256)
def _warn_format_failure(template: str | int, exc_type_name: str) -> None:
    """Emit a ``UserWarning`` at most once per unique (template, error type).

    Like the runtime's diagnostics, the warning never raises into the logging
    call: under ``-W error`` it goes to ``sys.unraisablehook`` instead.
    """
    _runtime._warn(
        f"structguru: failed to format log message ({exc_type_name}); "
        "using the unformatted template",
        # Do not expose the user's source line either: it may contain literals
        # covered by redaction. The normal record goes through native redaction.
        stacklevel=2,
    )


@functools.lru_cache(maxsize=256)
def _warn_unprintable_message(type_name: str, exc_type_name: str) -> None:
    """Emit a ``UserWarning`` at most once per (message type, error type).

    The warning never raises into the logging call; see
    ``_warn_format_failure``.
    """
    _runtime._warn(
        f"structguru: failed to convert log message to str ({exc_type_name}); using a placeholder",
        stacklevel=2,
    )


def _message_text(message: object) -> str:
    """Convert a non-string message, never raising into the logging call."""
    try:
        return str(message)
    except Exception as exc:  # noqa: BLE001 - logging must not raise for its argument
        _warn_unprintable_message(type(message).__qualname__, type(exc).__name__)
        return f"<unprintable {type(message).__name__} object>"


_sensitive_cache: tuple[object, frozenset[str]] = (None, DEFAULT_SENSITIVE_KEYS)


def _sensitive_names(keys: Sequence[str]) -> frozenset[str]:
    """Lower-case configured redaction keys once per configuration."""
    global _sensitive_cache
    cached_keys, names = _sensitive_cache
    if keys is not cached_keys:
        names = frozenset(key.lower() for key in keys)
        _sensitive_cache = (keys, names)
    return names


class _UnsafeTemplateError(ValueError):
    """A template requests private traversal or exceeds a formatting limit."""


class _RedactingFormatter(string.Formatter):
    """``str.format`` rendering any placeholder that names a sensitive key redacted.

    A key, attribute, or index name matches case-insensitively, as the renderer
    matches field keys, and the value behind it is never looked up. A container
    a placeholder interpolates as its ``repr()`` (a mapping, sequence, set,
    dataclass, or namespace, under ``!r``, or without its own ``__str__`` and
    ``__format__``) renders with values under sensitive keys redacted, as
    exception locals do; with nothing to redact it formats as usual.
    """

    def __init__(self, sensitive: frozenset[str]) -> None:
        super().__init__()
        self._sensitive = sensitive

    if sys.version_info < (3, 14):
        # Older string.Formatter versions only auto-number a completely empty
        # field. str.format also numbers the implicit root of "{[key]}".
        _auto_index: int | None = 0

        def parse(
            self, format_string: str
        ) -> Iterator[tuple[str, str | None, str | None, str | None]]:
            for literal, field_name, spec, conversion in super().parse(format_string):
                if field_name is not None:
                    root, _ = _field_path(field_name)
                    if not root:
                        if self._auto_index is None:
                            raise ValueError("cannot mix automatic and manual field numbering")
                        field_name = str(self._auto_index) + field_name
                        self._auto_index += 1
                    elif root.isdecimal():
                        if self._auto_index:
                            raise ValueError("cannot mix automatic and manual field numbering")
                        self._auto_index = None
                yield literal, field_name, spec, conversion

    def _sensitive_alias(self, mapping: Mapping[Any, Any], key: str | int) -> bool:
        # Python considers StrEnum/IntEnum members equal to their scalar
        # aliases. Inspect the stored key before fetching a template value.
        if not self._sensitive:
            return False
        for candidate in mapping:
            if issubclass(type(candidate), enum.Enum) and candidate == key:
                try:
                    return _repr_sensitive(candidate, self._sensitive)
                except Exception:
                    return True
        return False

    def get_field(self, field_name: str, args: Sequence[Any], kwargs: Mapping[str, Any]) -> Any:
        root, path = _field_path(field_name)
        if any(name.lower() in self._sensitive for name in (root, *path)):
            return _REDACTED, root
        if any(name.startswith("_") for name in path):
            msg = "private attributes and indices are blocked in log templates"
            raise _UnsafeTemplateError(msg)
        first, rest = _string.formatter_field_name_split(field_name)
        if isinstance(first, str) and self._sensitive_alias(kwargs, first):
            return _REDACTED, first
        obj = self.get_value(first, args, kwargs)
        for attribute, key in rest:
            if attribute:
                obj = getattr(obj, key)
            else:
                if issubclass(type(obj), Mapping) and self._sensitive_alias(obj, key):
                    return _REDACTED, first
                obj = obj[key]
        return obj, first

    def convert_field(self, value: Any, conversion: str | None) -> Any:
        cls = type(value)
        if (
            self._sensitive
            and cls not in _SCALAR_TYPES
            and (
                conversion in ("r", "a")
                or (
                    getattr(cls, "__str__", None) is _OBJECT_STR
                    and (conversion == "s" or getattr(cls, "__format__", None) is _OBJECT_FORMAT)
                )
            )
        ):
            rendered = _redacted_message_repr(value, self._sensitive)
            if rendered is not None:
                # A format spec then applies to the text as to any string.
                if conversion == "a":
                    return rendered.encode("ascii", "backslashreplace").decode("ascii")
                return rendered
        return super().convert_field(value, conversion)

    def format_field(self, value: Any, format_spec: str) -> str:
        # Formatter expands nested fields before calling format_field.
        if format_spec and _oversized_format_spec(format_spec):
            msg = f"log format width and precision are limited to {_MAX_FORMAT_SIZE}"
            raise _UnsafeTemplateError(msg)
        return format(value, format_spec)


def _safe_format(
    message: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    runtime: _runtime._RuntimeState | None = None,
) -> tuple[str, frozenset[str]]:
    """Safely format *message* with ``str.format``, imitating Loguru style.

    Returns a tuple of (formatted_message, consumed_keys). *consumed_keys*
    contains the kwarg names that were used as format placeholders.

    The template is formatted whenever positional or keyword arguments other
    than ``exc_info``/``stack_info`` are present, like ``str.format`` in
    loguru. A placeholder naming a sensitive key of *runtime* (the defaults
    without one) is interpolated as ``[REDACTED]``, and so is a value under
    such a key inside a container a placeholder interpolates, or reaches by
    attribute or index. Private path segments and oversized format specs are
    blocked. Any formatting failure falls back to the raw
    template, and a message whose ``str()`` fails to a placeholder, each with
    a one-shot ``UserWarning``; logging never raises for its arguments.
    """
    msg = message if type(message) is str else _message_text(message)
    if not (args or kwargs) or ("{" not in msg and "}" not in msg):
        return msg, _NO_KEYS
    if (
        not args
        and ("exc_info" in kwargs or "stack_info" in kwargs)
        and kwargs.keys() <= _CONTROL_KWARGS
    ):
        return msg, _NO_KEYS

    # Match the keys the renderer uses: the defaults unless configured.
    keys = runtime.settings.sensitive_keys if runtime is not None else None
    sensitive = DEFAULT_SENSITIVE_KEYS if keys is None else _sensitive_names(keys)
    try:
        formatted = _template_native._format_simple(msg, args, kwargs, sensitive)
        if formatted is not None:
            return cast("tuple[str, frozenset[str]]", formatted)
    except Exception as exc:  # noqa: BLE001 - scalar conversion must not break logging
        _warn_format_failure(_template_key(msg), type(exc).__name__)
        return msg, _NO_KEYS

    template = (
        _extract_format_keys(msg) if len(msg) <= _MAX_CACHED_TEMPLATE else _parse_template(msg)
    )
    if isinstance(template, Exception):
        # Malformed brace syntax — surface it but don't break logging.
        _warn_format_failure(_template_key(msg), type(template).__name__)
        return msg, _NO_KEYS

    consumed, names, names_default_key, requires_guard = template
    try:
        redact = names_default_key if keys is None else not names.isdisjoint(sensitive)
        # Paths and specs that need runtime checks use the guarded formatter
        # independently of the configured sensitive keys.
        # Container keys can be escaped or aliased in repr. Choose the structural
        # formatter before rendering any argument, using only its type and path.
        if requires_guard or (
            sensitive
            and (
                redact
                or any(type(key) is not str for key in kwargs)
                or any(type(value) not in _SCALAR_TYPES for value in args)
                or any(type(kwargs.get(name)) not in _SCALAR_TYPES for name in consumed)
            )
        ):
            return _RedactingFormatter(sensitive).vformat(msg, args, kwargs), consumed
        return msg.format(*args, **kwargs), consumed
    except _UnsafeTemplateError as exc:
        _warn_format_failure(_template_key(msg), type(exc).__name__)
        # Keep template inputs out of the structured fields even when a
        # safety check stopped interpolation.
        return msg, consumed
    except Exception as exc:  # noqa: BLE001 - user __format__/__str__ may raise anything
        # Template/arg mismatch or a failing argument conversion from user
        # code (missing key, bad attribute, raising __format__, etc.).
        _warn_format_failure(_template_key(msg), type(exc).__name__)
        return msg, _NO_KEYS
