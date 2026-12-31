//! Console layout, escaping and colors.

use super::redaction::{RedactionPattern, redact_fields, redact_text};
use crate::{normalize_level, value::Value};

/// ANSI color codes for console rendering (applied only when `colors` is true).
const ANSI_DEBUG: &str = "\x1b[2m"; // dim
const ANSI_YELLOW: &str = "\x1b[33m";
const ANSI_RED: &str = "\x1b[31m";
const ANSI_BOLD_RED: &str = "\x1b[1;31m";
const ANSI_RESET: &str = "\x1b[0m";

/// Whether `ch` must not reach console output raw.
///
/// The JSON renderer gets escaping from serde_json; the human-readable console
/// path does not, so without this a request-controlled message or field could
/// embed a newline (forging a separate log line), an ANSI escape sequence
/// (manipulating the operator's terminal), a Unicode line or paragraph
/// separator (a line break for `str.splitlines()` and many viewers), or a
/// bidirectional formatting control (reordering how the rest of the line
/// displays). Covers C0/C1 controls, U+2028, U+2029, and every format (`Cf`)
/// character except the ones natural text uses for meaning: the joiners
/// U+200B–U+200D (emoji sequences, Arabic and Indic scripts) and the soft
/// hyphen. The rest are invisible in any font, so a value could hide payload
/// in them that a reader never sees.
pub(super) fn is_console_unsafe(ch: char) -> bool {
    ch.is_control()
        || matches!(
            ch,
            '\u{2028}'
                | '\u{2029}'
                | '\u{0600}'..='\u{0605}'
                | '\u{061C}'
                | '\u{06DD}'
                | '\u{070F}'
                | '\u{0890}'..='\u{0891}'
                | '\u{08E2}'
                | '\u{180E}'
                | '\u{200E}'
                | '\u{200F}'
                | '\u{202A}'..='\u{202E}'
                | '\u{2060}'..='\u{2064}'
                | '\u{2066}'..='\u{206F}'
                | '\u{FEFF}'
                | '\u{FFF9}'..='\u{FFFB}'
                | '\u{110BD}'
                | '\u{110CD}'
                | '\u{13430}'..='\u{1343F}'
                | '\u{1BCA0}'..='\u{1BCA3}'
                | '\u{1D173}'..='\u{1D17A}'
                | '\u{E0001}'
                | '\u{E0020}'..='\u{E007F}'
        )
}

/// `repr`-style text for one character, as Python spells it: `\xNN` up to
/// U+00FF, `\uNNNN` up to U+FFFF, and `\UNNNNNNNN` beyond.
fn push_char_escape(buf: &mut String, ch: char) {
    use std::fmt::Write;
    match ch {
        '\n' => buf.push_str("\\n"),
        '\r' => buf.push_str("\\r"),
        '\t' => buf.push_str("\\t"),
        c if u32::from(c) <= 0xFF => {
            let _ = write!(buf, "\\x{:02x}", u32::from(c));
        }
        c if u32::from(c) <= 0xFFFF => {
            let _ = write!(buf, "\\u{:04x}", u32::from(c));
        }
        c => {
            let _ = write!(buf, "\\U{:08x}", u32::from(c));
        }
    }
}

/// Append free text (timestamp, level, message, stack and exception lines)
/// with unsafe characters escaped. Backslashes stay literal, so paths and
/// regexes remain readable.
fn push_escaped(buf: &mut String, s: &str) {
    // Printable ASCII needs no escaping: copy it in one step.
    if s.bytes().all(|byte| (0x20..0x7F).contains(&byte)) {
        buf.push_str(s);
        return;
    }
    for ch in s.chars() {
        if is_console_unsafe(ch) {
            push_char_escape(buf, ch);
        } else {
            buf.push(ch);
        }
    }
}

/// Append `s` as a double-quoted console string. `"` and `\` are escaped as
/// well, so a value cannot close its quotes and forge a following `k=v` pair,
/// and a literal backslash sequence stays distinguishable from an escape.
fn push_quoted(buf: &mut String, s: &str) {
    buf.push('"');
    if s.bytes()
        .all(|byte| (0x20..0x7F).contains(&byte) && byte != b'"' && byte != b'\\')
    {
        buf.push_str(s);
    } else {
        for ch in s.chars() {
            match ch {
                '"' => buf.push_str("\\\""),
                '\\' => buf.push_str("\\\\"),
                c if is_console_unsafe(c) => push_char_escape(buf, c),
                c => buf.push(c),
            }
        }
    }
    buf.push('"');
}

/// Append a field key bare, or quoted when its text could be mistaken for
/// separators: whitespace, `=`, quotes, backslashes, and unsafe characters at
/// any depth, plus the `:`, `,`, `{`, `}` delimiters inside a nested map.
fn push_key(buf: &mut String, key: &str, nested: bool) {
    let ambiguous = key.is_empty()
        || key.chars().any(|ch| {
            ch.is_whitespace()
                || matches!(ch, '=' | '"' | '\\')
                || (nested && matches!(ch, ':' | ',' | '{' | '}'))
                || is_console_unsafe(ch)
        });
    if ambiguous {
        push_quoted(buf, key);
    } else {
        buf.push_str(key);
    }
}

/// Append a multi-line block (stack, exception) with every line indented as a
/// continuation of the record and escaped after redaction.
fn push_block(buf: &mut String, text: &str) {
    for line in text.split('\n') {
        buf.push_str("\n  ");
        push_escaped(buf, line);
    }
}

/// Format a [`Value`] for the console renderer (human-readable, not JSON).
fn display_value(value: &Value, buf: &mut String) {
    use std::fmt::Write;
    match value {
        Value::Null => buf.push_str("None"),
        Value::Bool(b) => buf.push_str(if *b { "True" } else { "False" }),
        Value::Int(i) => {
            let _ = write!(buf, "{i}");
        }
        // The JSON renderer's shortest round-trip text: 1.0 stays `1.0` and
        // 1e300 stays short. Non-finite floats render like JSON null.
        Value::Float(f) => match serde_json::Number::from_f64(*f) {
            Some(number) => {
                let _ = write!(buf, "{number}");
            }
            None => buf.push_str("None"),
        },
        Value::String(s) => push_quoted(buf, s),
        Value::List(items) => {
            buf.push('[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    buf.push_str(", ");
                }
                display_value(item, buf);
            }
            buf.push(']');
        }
        Value::Map(entries) => {
            buf.push('{');
            for (i, (k, v)) in entries.iter().enumerate() {
                if i > 0 {
                    buf.push_str(", ");
                }
                push_key(buf, k, true);
                buf.push(':');
                display_value(v, buf);
            }
            buf.push('}');
        }
        Value::Raw(json) => buf.push_str(json), // already-serialized; emit verbatim
        Value::Keyed { value, .. } => display_value(value, buf),
    }
}

/// Render a single log line as a colored, human-readable console string.
///
/// Format: ``<timestamp> [<LEVEL>] <message>  k1=v1  k2=v2``, then the stack
/// and a formatted (string) `exception` as indented blocks.
///
/// This is structguru's own stable dev format, not a structlog
/// ``ConsoleRenderer`` clone. The same redaction pipeline as [`render_line`]
/// is applied first, and the fields shown are the ones the JSON renderer keeps:
/// user `logger`/`level`/`severity`/`timestamp`/`message` values (which JSON
/// overrides) are omitted, as is a user `stack` when a stack is rendered.
#[allow(clippy::too_many_arguments)]
pub fn render_line_console(
    fields: Vec<(String, Value)>,
    logger: &str,
    level: &str,
    service: &str,
    message: &str,
    colors: bool,
    timestamp: &str,
    sensitive_keys: Option<&[String]>,
    sensitive_patterns: Option<&[RedactionPattern]>,
    pattern_replacement: Option<&str>,
    stack: Option<&str>,
) -> String {
    let redacted_message = redact_text(
        "message",
        message,
        sensitive_keys,
        sensitive_patterns,
        pattern_replacement,
    );
    let entries = redact_fields(
        fields,
        sensitive_keys,
        sensitive_patterns,
        pattern_replacement,
    );

    let canonical = normalize_level(level);
    let (level_pad, color) = level_style(&canonical, colors);

    let mut out = String::with_capacity(128);
    push_escaped(&mut out, timestamp);
    out.push(' ');
    if colors {
        out.push_str(color);
    }
    out.push('[');
    push_escaped(&mut out, &level_pad);
    out.push(']');
    if colors {
        out.push_str(ANSI_RESET);
    }
    out.push(' ');
    push_escaped(&mut out, &redacted_message);

    let mut exception = None;
    for (key, value) in entries {
        match (key.as_str(), value) {
            ("logger" | "level" | "severity" | "timestamp" | "message", _) => {}
            ("stack", _) if stack.is_some() => {}
            ("exception", Value::String(text)) => exception = Some(text),
            (_, value) => {
                out.push_str("  ");
                push_key(&mut out, &key, false);
                out.push('=');
                display_value(&value, &mut out);
            }
        }
    }
    // Logger and service are not part of the console layout.
    let _ = (logger, service);

    if let Some(stack) = stack {
        let redacted_stack = redact_text(
            "stack",
            stack,
            sensitive_keys,
            sensitive_patterns,
            pattern_replacement,
        );
        push_block(&mut out, &redacted_stack);
    }
    if let Some(exception) = exception {
        push_block(&mut out, &exception);
    }
    out
}

fn level_style(canonical_level: &str, colors: bool) -> (String, &'static str) {
    // Right-pad level to 8 chars inside the brackets: [INFO    ], [DEBUG   ], [CRITICAL].
    let pad = format!("{:<8}", canonical_level);
    let color = if !colors {
        ""
    } else {
        match canonical_level {
            "DEBUG" => ANSI_DEBUG,
            "WARN" => ANSI_YELLOW,
            "ERROR" => ANSI_RED,
            "CRITICAL" => ANSI_BOLD_RED,
            _ => "",
        }
    };
    (pad, color)
}
