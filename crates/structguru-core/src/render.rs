//! Native render pipeline: assemble the event map, redact, and serialize.
//!
mod console;
mod redaction;

use crate::value::Value;
use crate::{normalize_level, syslog_severity};
pub use console::render_line_console;
pub use redaction::{DEFAULT_SENSITIVE_KEYS, REDACTED_MARKER_KEY, RedactionPattern};
use redaction::{redact_fields, redact_text};

/// Replace the value of an existing `key` in place, or append it.
fn upsert(entries: &mut Vec<(String, Value)>, key: &str, value: Value) {
    match entries.iter_mut().find(|(k, _)| k == key) {
        Some((_, existing)) => *existing = value,
        None => entries.push((key.to_owned(), value)),
    }
}

/// Render a single log line as compact JSON.
///
/// `fields` are the user/bound/contextvars fields (already converted to
/// [`Value`]); they are redacted, then the standard fields are appended in the
/// order the Python pipeline emits: `logger`, `level`, `severity`, `timestamp`,
/// `service`, `message`.
#[allow(clippy::too_many_arguments)]
pub fn render_line(
    fields: Vec<(String, Value)>,
    logger: &str,
    level: &str,
    service: &str,
    message: &str,
    timestamp: &str,
    stack: Option<&str>,
    sensitive_keys: Option<&[String]>,
    sensitive_patterns: Option<&[RedactionPattern]>,
    pattern_replacement: Option<&str>,
) -> Result<String, serde_json::Error> {
    let redacted_message = redact_text(
        "message",
        message,
        sensitive_keys,
        sensitive_patterns,
        pattern_replacement,
    );
    let mut entries = redact_fields(
        fields,
        sensitive_keys,
        sensitive_patterns,
        pattern_replacement,
    );

    let canonical = normalize_level(level);
    let severity = syslog_severity(&canonical);

    // Standard keys mirror the structlog processors exactly. logger/level/
    // severity/timestamp/message are authoritative overrides; the processors
    // *assign* into the event dict, which replaces a colliding user field's
    // value at its original position — so upsert in place rather than
    // drop-and-append. "service" uses setdefault semantics — a user-provided
    // "service" wins — matching `add_service`.
    upsert(
        &mut entries,
        "logger",
        Value::String(redact_text(
            "logger",
            logger,
            sensitive_keys,
            sensitive_patterns,
            pattern_replacement,
        )),
    );
    upsert(&mut entries, "level", Value::String(canonical));
    upsert(&mut entries, "severity", Value::Int(i64::from(severity)));
    upsert(
        &mut entries,
        "timestamp",
        Value::String(timestamp.to_owned()),
    );
    if !entries.iter().any(|(key, _)| key == "service") {
        entries.push((
            "service".to_owned(),
            Value::String(redact_text(
                "service",
                service,
                sensitive_keys,
                sensitive_patterns,
                pattern_replacement,
            )),
        ));
    }
    // "stack" sits between "service" and "message": StackInfoRenderer runs
    // after add_service and before EventRenamer in the shared chain.
    if let Some(stack) = stack {
        let redacted_stack = redact_text(
            "stack",
            stack,
            sensitive_keys,
            sensitive_patterns,
            pattern_replacement,
        );
        upsert(&mut entries, "stack", Value::String(redacted_stack));
    }
    upsert(&mut entries, "message", Value::String(redacted_message));

    Value::Map(entries).to_json_string()
}

#[cfg(test)]
mod tests {
    use super::console::is_console_unsafe;
    use super::redaction::{REDACTED, apply_patterns, integer_text};
    use super::*;

    #[test]
    fn renders_fields_then_standard_keys_in_order() {
        let fields = vec![("request_id".to_owned(), Value::String("req-1".to_owned()))];
        let line = render_line(
            fields, "svc.mod", "warning", "checkout", "hello", "TS", None, None, None, None,
        )
        .unwrap();

        assert_eq!(
            line,
            r#"{"request_id":"req-1","logger":"svc.mod","level":"WARN","severity":4,"timestamp":"TS","service":"checkout","message":"hello"}"#,
        );
    }

    #[test]
    fn redaction_marker_key_is_stripped() {
        let fields = vec![
            ("_structguru_redacted".to_owned(), Value::Bool(true)),
            ("keep".to_owned(), Value::Int(1)),
        ];
        let line = render_line(
            fields, "l", "info", "svc", "m", "TS", None, None, None, None,
        )
        .unwrap();

        assert!(!line.contains("_structguru_redacted"));
        assert!(line.contains(r#""keep":1"#));
    }

    #[test]
    fn stack_renders_between_service_and_message() {
        let fields = vec![("id".to_owned(), Value::Int(1))];
        let line = render_line(
            fields,
            "l",
            "info",
            "svc",
            "m",
            "TS",
            Some("Stack (most recent call last):\n  frame"),
            None,
            None,
            None,
        )
        .unwrap();

        assert_eq!(
            line,
            r#"{"id":1,"logger":"l","level":"INFO","severity":6,"timestamp":"TS","service":"svc","stack":"Stack (most recent call last):\n  frame","message":"m"}"#,
        );
    }

    #[test]
    fn stack_redaction_applies_patterns_and_custom_keys_in_both_formats() {
        let patterns = vec![RedactionPattern::linear(r"(token=)\w+").unwrap()];
        for keys in [None, Some(vec!["STACK".to_owned()])] {
            let keys = keys.as_deref();
            let expected = if keys.is_some() {
                "[REDACTED]"
            } else {
                "frame\ntoken=[MASKED]"
            };
            let json = render_line(
                vec![],
                "l",
                "info",
                "svc",
                "trace",
                "TS",
                Some("frame\ntoken=REVIEW_SENTINEL"),
                keys,
                Some(&patterns),
                Some("$1[MASKED]"),
            )
            .unwrap();
            let record: serde_json::Value = serde_json::from_str(&json).unwrap();
            assert_eq!(record["stack"], expected);
            let console = render_line_console(
                vec![],
                "l",
                "info",
                "svc",
                "trace",
                false,
                "TS",
                keys,
                Some(&patterns),
                Some("$1[MASKED]"),
                Some("frame\ntoken=REVIEW_SENTINEL"),
            );
            let expected_console = expected.replace('\n', "\n  ");
            assert_eq!(
                console,
                format!("TS [INFO    ] trace\n  {expected_console}")
            );
        }
    }

    #[test]
    fn redacts_sensitive_keys_including_nested_and_case_insensitive() {
        let fields = vec![
            ("Password".to_owned(), Value::String("hunter2".to_owned())),
            (
                "ctx".to_owned(),
                Value::Map(vec![(
                    "api_key".to_owned(),
                    Value::String("abc".to_owned()),
                )]),
            ),
            ("qty".to_owned(), Value::Int(2)),
        ];
        let line = render_line(
            fields, "l", "info", "svc", "m", "TS", None, None, None, None,
        )
        .unwrap();

        assert!(line.contains(r#""Password":"[REDACTED]""#));
        assert!(line.contains(r#""api_key":"[REDACTED]""#));
        assert!(line.contains(r#""qty":2"#));
    }

    #[test]
    fn standard_keys_override_user_fields_except_service() {
        let fields = vec![
            ("level".to_owned(), Value::String("bogus".to_owned())),
            ("service".to_owned(), Value::String("user-svc".to_owned())),
            ("keep".to_owned(), Value::Int(1)),
        ];
        let line = render_line(
            fields, "l", "warning", "cfg-svc", "m", "TS", None, None, None, None,
        )
        .unwrap();

        // canonical level overrides the user field; user "service" wins (setdefault)
        assert!(line.contains(r#""level":"WARN""#));
        assert!(!line.contains("bogus"));
        assert!(line.contains(r#""service":"user-svc""#));
        assert!(!line.contains("cfg-svc"));
        assert!(line.contains(r#""keep":1"#));
        // each standard key appears exactly once (no duplicate JSON keys)
        assert_eq!(line.matches(r#""level":"#).count(), 1);
        assert_eq!(line.matches(r#""service":"#).count(), 1);
        // the override replaces the user field *in place* (structlog assigns
        // into the event dict, preserving the colliding key's position)
        assert!(line.starts_with(r#"{"level":"WARN","service":"user-svc","keep":1,"logger":"l""#));
    }

    #[test]
    fn custom_sensitive_keys_replace_the_defaults() {
        let fields = vec![
            ("ssn".to_owned(), Value::String("123".to_owned())),
            ("secret_sauce".to_owned(), Value::String("x".to_owned())),
        ];
        let keys = vec!["secret_sauce".to_owned()];
        let line = render_line(
            fields,
            "l",
            "info",
            "svc",
            "m",
            "TS",
            None,
            Some(&keys),
            None,
            None,
        )
        .unwrap();

        // "ssn" is a default key but NOT in the custom set → not redacted.
        assert!(line.contains(r#""ssn":"123""#));
        assert!(line.contains(r#""secret_sauce":"[REDACTED]""#));
    }

    #[test]
    fn pattern_redacts_matching_substring_in_string_value() {
        let email =
            RedactionPattern::linear(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}").unwrap();
        let patterns = vec![email];
        let fields = vec![(
            "msg".to_owned(),
            Value::String("Contact user@example.com for details".to_owned()),
        )];
        let line = render_line(
            fields,
            "l",
            "info",
            "svc",
            "m",
            "TS",
            None,
            None,
            Some(&patterns),
            None,
        )
        .unwrap();

        assert!(line.contains(r#""msg":"Contact [REDACTED] for details""#));
        assert!(!line.contains("user@example.com"));
    }

    #[test]
    fn pattern_redacts_matching_substring_in_message() {
        let patterns = vec![RedactionPattern::linear(r"secret=\w+").unwrap()];
        let line = render_line(
            vec![],
            "l",
            "info",
            "svc",
            "token secret=abc",
            "TS",
            None,
            None,
            Some(&patterns),
            None,
        )
        .unwrap();

        assert!(line.contains(r#""message":"token [REDACTED]""#));
        assert!(!line.contains("secret=abc"));
    }

    #[test]
    fn custom_message_key_redacts_entire_message() {
        let line = render_line(
            vec![],
            "l",
            "info",
            "svc",
            "top secret",
            "TS",
            None,
            Some(&["message".to_owned()][..]),
            None,
            None,
        )
        .unwrap();

        assert!(line.contains(r#""message":"[REDACTED]""#));
        assert!(!line.contains("top secret"));
    }

    #[test]
    fn pattern_redaction_descends_into_nested_maps_and_lists() {
        let ssn = RedactionPattern::linear(r"\b\d{3}-\d{2}-\d{4}\b").unwrap();
        let patterns = vec![ssn];
        let fields = vec![
            (
                "ctx".to_owned(),
                Value::Map(vec![(
                    "note".to_owned(),
                    Value::String("ssn is 123-45-6789".to_owned()),
                )]),
            ),
            (
                "tags".to_owned(),
                Value::List(vec![
                    Value::String("ok 111-22-3333".to_owned()),
                    Value::Int(7),
                ]),
            ),
        ];
        let line = render_line(
            fields,
            "l",
            "info",
            "svc",
            "m",
            "TS",
            None,
            None,
            Some(&patterns),
            None,
        )
        .unwrap();

        assert!(line.contains(r#""note":"ssn is [REDACTED]""#));
        assert!(line.contains(r#""ok [REDACTED]""#));
        assert!(!line.contains("123-45-6789"));
        assert!(!line.contains("111-22-3333"));
    }

    #[test]
    fn pattern_redaction_skips_bool_float_null_and_non_integer_raw() {
        let any = RedactionPattern::linear(r"\d+|true|null|escaped").unwrap();
        let patterns = vec![any];
        let fields = vec![
            ("flag".to_owned(), Value::Bool(true)),
            ("ratio".to_owned(), Value::Float(1.5)),
            ("nothing".to_owned(), Value::Null),
            // Raw that is not integer digits is emitted verbatim, unmatched.
            ("raw".to_owned(), Value::Raw(r#""escaped""#.to_owned())),
        ];
        let line = render_line(
            fields,
            "l",
            "info",
            "svc",
            "m",
            "TS",
            None,
            None,
            Some(&patterns),
            None,
        )
        .unwrap();

        assert!(line.contains(r#""flag":true"#));
        assert!(line.contains(r#""ratio":1.5"#));
        assert!(line.contains(r#""nothing":null"#));
        assert!(line.contains(r#""raw":"escaped""#));
    }

    #[test]
    fn pattern_redacts_map_keys_at_every_depth() {
        let patterns = vec![RedactionPattern::linear(r"\w+@corp\.com").unwrap()];
        let fields = vec![
            ("bob@corp.com".to_owned(), Value::String("x".to_owned())),
            (
                "rows".to_owned(),
                Value::List(vec![Value::Map(vec![(
                    "alice@corp.com".to_owned(),
                    Value::Int(3),
                )])]),
            ),
        ];
        let line = render_line(
            fields,
            "l",
            "info",
            "svc",
            "m",
            "TS",
            None,
            None,
            Some(&patterns),
            None,
        )
        .unwrap();

        assert!(line.starts_with(r#"{"[REDACTED]":"x","rows":[{"[REDACTED]":3}],"logger""#));
    }

    #[test]
    fn pattern_redacted_keys_that_collide_keep_first_position_and_last_value() {
        let patterns = vec![RedactionPattern::linear(r"\w+@corp\.com").unwrap()];
        let fields = vec![
            ("a@corp.com".to_owned(), Value::Int(1)),
            (
                "nested".to_owned(),
                Value::Map(vec![
                    ("[REDACTED]".to_owned(), Value::Int(1)),
                    ("keep".to_owned(), Value::Int(2)),
                    ("x@corp.com".to_owned(), Value::Int(3)),
                ]),
            ),
            ("b@corp.com".to_owned(), Value::Int(4)),
        ];
        let line = render_line(
            fields,
            "l",
            "info",
            "svc",
            "m",
            "TS",
            None,
            None,
            Some(&patterns),
            None,
        )
        .unwrap();

        assert!(line.starts_with(r#"{"[REDACTED]":4,"nested":{"[REDACTED]":3,"keep":2},"logger""#));
    }

    #[test]
    fn pattern_redacts_matching_integers_into_strings() {
        let patterns = vec![RedactionPattern::linear(r"\b\d{16,}\b").unwrap()];
        let fields = vec![
            ("card".to_owned(), Value::Int(4_111_111_111_111_111)),
            ("negative".to_owned(), Value::Int(-4_111_111_111_111_111)),
            ("qty".to_owned(), Value::Int(16)),
            (
                "big".to_owned(),
                Value::Raw("123456789012345678901234".to_owned()),
            ),
        ];
        let line = render_line(
            fields,
            "l",
            "info",
            "svc",
            "m",
            "TS",
            None,
            None,
            Some(&patterns),
            None,
        )
        .unwrap();

        assert!(line.starts_with(
            r#"{"card":"[REDACTED]","negative":"-[REDACTED]","qty":16,"big":"[REDACTED]","#
        ));
    }

    #[test]
    fn integer_text_matches_display() {
        for number in [0, 7, -7, 42, i64::MAX, i64::MIN, -1_000_000] {
            assert_eq!(integer_text(number, &mut [0; 20]), number.to_string());
        }
    }

    #[test]
    fn apply_patterns_borrows_when_nothing_matches() {
        let patterns = vec![
            RedactionPattern::linear(r"secret").unwrap(),
            RedactionPattern::compile(r"(?<=k=)\w+", true).unwrap(),
        ];
        assert_eq!(apply_patterns("plain text", &patterns, REDACTED), None);
        assert_eq!(
            apply_patterns("secret k=v", &patterns, REDACTED).as_deref(),
            Some("[REDACTED] k=[REDACTED]"),
        );
    }

    #[test]
    fn multiple_patterns_apply_in_order() {
        // Two patterns: first replaces emails, second replaces the word "secret".
        let patterns = vec![
            RedactionPattern::linear(r"a@b\.com").unwrap(),
            RedactionPattern::linear(r"secret").unwrap(),
        ];
        let fields = vec![(
            "msg".to_owned(),
            Value::String("secret email a@b.com here".to_owned()),
        )];
        let line = render_line(
            fields,
            "l",
            "info",
            "svc",
            "m",
            "TS",
            None,
            None,
            Some(&patterns),
            None,
        )
        .unwrap();

        assert!(line.contains(r#""msg":"[REDACTED] email [REDACTED] here""#));
    }

    #[test]
    fn pattern_replacement_expands_capture_groups() {
        // Lookbehind rewrite: `(?<=password=)\S+` becomes `(password=)\S+` with
        // a replacement that re-emits the captured prefix.
        let patterns = vec![RedactionPattern::linear(r"(password=)\S+").unwrap()];
        let fields = vec![(
            "msg".to_owned(),
            Value::String("login with password=hunter2 ok".to_owned()),
        )];
        let line = render_line(
            fields,
            "l",
            "info",
            "svc",
            "m",
            "TS",
            None,
            None,
            Some(&patterns),
            Some("$1[REDACTED]"),
        )
        .unwrap();

        assert!(line.contains(r#""msg":"login with password=[REDACTED] ok""#));
        assert!(!line.contains("hunter2"));
    }

    #[test]
    fn compile_rejects_lookbehind_without_opt_in() {
        assert!(RedactionPattern::compile(r"(?<=password=)\S+", false).is_err());
        assert!(RedactionPattern::compile(r"(?<=password=)\S+", true).is_ok());
    }

    #[test]
    fn compile_prefers_linear_engine_when_pattern_allows() {
        // No fancy constructs → the linear engine handles it even with opt-in.
        let pattern = RedactionPattern::compile(r"secret=\w+", true).unwrap();
        assert!(matches!(pattern, RedactionPattern::Linear(_)));
    }

    #[test]
    fn backtracking_pattern_supports_lookbehind() {
        let patterns = vec![RedactionPattern::compile(r"(?<=password=)\S+", true).unwrap()];
        let fields = vec![(
            "msg".to_owned(),
            Value::String("login with password=hunter2 ok".to_owned()),
        )];
        let line = render_line(
            fields,
            "l",
            "info",
            "svc",
            "m",
            "TS",
            None,
            None,
            Some(&patterns),
            None,
        )
        .unwrap();

        assert!(line.contains(r#""msg":"login with password=[REDACTED] ok""#));
        assert!(!line.contains("hunter2"));
    }

    #[test]
    fn backtracking_pattern_supports_backreferences_and_expansion() {
        let pattern = RedactionPattern::compile(r"\b(\w+) \1\b", true).unwrap();
        assert!(matches!(pattern, RedactionPattern::Backtracking(_)));
        assert_eq!(
            pattern.replace_all("dup dup unique", "$1 [REDACTED]"),
            "dup [REDACTED] unique",
        );
    }

    #[test]
    fn backtracking_evaluation_failure_fails_closed() {
        // The backreference forces the backtracking engine; a limit of 1 makes
        // evaluation exceed it, so the entire string must be redacted rather
        // than emitted unchecked.
        let pattern = RedactionPattern::backtracking_with_limit(r"(a+)+\1$", 1).unwrap();
        assert_eq!(
            pattern.replace_all("aaaaaaaaaaaaaaaaaaaaaaaaaaaa!", "[X]"),
            REDACTED,
        );
    }

    #[test]
    fn backtracking_evaluation_failure_redacts_through_render_pipeline() {
        let pattern = RedactionPattern::backtracking_with_limit(r"(a+)+\1$", 1).unwrap();
        let text = "aaaaaaaaaaaaaaaaaaaaaaaaaaaa!";
        assert_eq!(
            apply_patterns(text, &[pattern], "[X]"),
            Some(REDACTED.to_owned())
        );
    }

    #[test]
    fn key_redaction_and_pattern_redaction_combine() {
        // Key-based redaction masks "token"; pattern-based masks the email in "msg".
        let patterns = vec![RedactionPattern::linear(r"leak@x\.io").unwrap()];
        let fields = vec![
            ("token".to_owned(), Value::String("abc".to_owned())),
            (
                "msg".to_owned(),
                Value::String("ping leak@x.io now".to_owned()),
            ),
        ];
        let line = render_line(
            fields,
            "l",
            "info",
            "svc",
            "m",
            "TS",
            None,
            None,
            Some(&patterns),
            None,
        )
        .unwrap();

        assert!(line.contains(r#""token":"[REDACTED]""#));
        assert!(line.contains(r#""msg":"ping [REDACTED] now""#));
        assert!(!line.contains("leak@x.io"));
    }

    // -- console renderer ----------------------------------------------------

    #[test]
    fn console_renders_human_readable_line_without_colors() {
        let fields = vec![
            ("request_id".to_owned(), Value::String("req-1".to_owned())),
            ("count".to_owned(), Value::Int(42)),
        ];
        let line = render_line_console(
            fields,
            "svc.mod",
            "info",
            "svc",
            "hello world",
            false,
            "TS",
            None,
            None,
            None,
            None,
        );
        // No ANSI escape codes when colors=false.
        assert!(!line.contains('\x1b'));
        assert!(line.starts_with("TS [INFO    ] hello world"));
        assert!(line.contains("request_id=\"req-1\""));
        assert!(line.contains("count=42"));
    }

    #[test]
    fn console_applies_colors_per_level() {
        let line = render_line_console(
            vec![],
            "l",
            "error",
            "svc",
            "boom",
            true,
            "TS",
            None,
            None,
            None,
            None,
        );
        assert!(line.contains("\x1b[31m")); // ANSI_RED
        assert!(line.contains("\x1b[0m")); // ANSI_RESET
        assert!(line.contains("[ERROR   ]"));
    }

    #[test]
    fn console_redacts_sensitive_keys() {
        let fields = vec![("password".to_owned(), Value::String("hunter2".to_owned()))];
        let line = render_line_console(
            fields, "l", "info", "svc", "login", false, "TS", None, None, None, None,
        );
        assert!(line.contains("password=\"[REDACTED]\""));
        assert!(!line.contains("hunter2"));
    }

    #[test]
    fn console_redacts_sensitive_patterns_in_message() {
        let patterns = vec![RedactionPattern::linear(r"secret=\w+").unwrap()];
        let line = render_line_console(
            vec![],
            "l",
            "info",
            "svc",
            "token secret=abc",
            false,
            "TS",
            None,
            Some(&patterns),
            None,
            None,
        );
        assert!(line.contains("token [REDACTED]"));
        assert!(!line.contains("secret=abc"));
    }

    #[test]
    fn console_escapes_control_chars_in_message_and_values() {
        // A newline in the message would forge a second log line; an ANSI escape
        // in a field value would drive the operator's terminal. Both must be
        // neutralized in console output.
        let fields = vec![(
            "note".to_owned(),
            Value::String("val\x1b[2Jwiped".to_owned()),
        )];
        let line = render_line_console(
            fields,
            "l",
            "info",
            "svc",
            "line1\nlevel=CRITICAL forged",
            false,
            "TS",
            None,
            None,
            None,
            None,
        );
        // No raw newline or ESC survives into the rendered line.
        assert!(!line.contains('\n'));
        assert!(!line.contains('\x1b'));
        assert!(line.contains("line1\\nlevel=CRITICAL forged"));
        assert!(line.contains("note=\"val\\x1b[2Jwiped\""));
    }

    #[test]
    fn console_quotes_ambiguous_keys_and_escapes_quoted_values() {
        let fields = vec![
            (
                "user".to_owned(),
                Value::String(r#"bob"  admin="true"#.to_owned()),
            ),
            ("a=1  b".to_owned(), Value::String("v".to_owned())),
            ("lit".to_owned(), Value::String(r"x\ny".to_owned())),
            (
                "nested".to_owned(),
                Value::Map(vec![("a:1, b".to_owned(), Value::Int(2))]),
            ),
        ];
        let line = render_line_console(
            fields, "l", "info", "svc", "m", false, "TS", None, None, None, None,
        );
        assert_eq!(
            line,
            r#"TS [INFO    ] m  user="bob\"  admin=\"true"  "a=1  b"="v"  lit="x\\ny"  nested={"a:1, b":2}"#,
        );
    }

    #[test]
    fn console_escapes_line_separators_and_bidi_controls() {
        let fields = vec![(
            "k\u{202E}".to_owned(),
            Value::String("a\u{2028}b".to_owned()),
        )];
        let line = render_line_console(
            fields,
            "l",
            "info",
            "svc",
            "m\u{2029}\u{061C}",
            false,
            "TS",
            None,
            None,
            None,
            Some("s\u{2066}"),
        );
        assert_eq!(
            line,
            r#"TS [INFO    ] m\u2029\u061c  "k\u202e"="a\u2028b"
  s\u2066"#,
        );
    }

    #[test]
    fn console_escapes_invisible_format_characters() {
        for ch in [
            '\u{0600}',
            '\u{0605}',
            '\u{06DD}',
            '\u{070F}',
            '\u{0890}',
            '\u{08E2}',
            '\u{180E}',
            '\u{2060}',
            '\u{2064}',
            '\u{FEFF}',
            '\u{FFF9}',
            '\u{FFFB}',
            '\u{110BD}',
            '\u{1343F}',
            '\u{1BCA0}',
            '\u{1D17A}',
            '\u{E0001}',
            '\u{E0020}',
            '\u{E0041}',
            '\u{E007F}',
        ] {
            assert!(is_console_unsafe(ch), "U+{:04X}", u32::from(ch));
        }
        // The joiners and the soft hyphen carry meaning in natural text.
        for ch in [
            '\u{00AD}',
            '\u{200B}',
            '\u{200C}',
            '\u{200D}',
            'a',
            'é',
            '\u{1F600}',
        ] {
            assert!(!is_console_unsafe(ch), "U+{:04X}", u32::from(ch));
        }
        let fields = vec![(
            "k".to_owned(),
            Value::String("a\u{2060}b\u{FEFF}[S]\u{E0041}hidden\u{1D173}".to_owned()),
        )];
        let line = render_line_console(
            fields,
            "l",
            "info",
            "svc",
            "m\u{E0001}\u{1F64D}",
            false,
            "TS",
            None,
            None,
            None,
            None,
        );
        assert_eq!(
            line,
            "TS [INFO    ] m\\U000e0001\u{1F64D}  \
             k=\"a\\u2060b\\ufeff[S]\\U000e0041hidden\\U0001d173\""
        );
    }

    #[test]
    fn console_floats_match_json_number_text() {
        let fields = vec![
            ("one".to_owned(), Value::Float(1.0)),
            ("big".to_owned(), Value::Float(1e300)),
            ("negz".to_owned(), Value::Float(-0.0)),
            ("nan".to_owned(), Value::Float(f64::NAN)),
        ];
        let line = render_line_console(
            fields, "l", "info", "svc", "m", false, "TS", None, None, None, None,
        );
        assert_eq!(
            line,
            "TS [INFO    ] m  one=1.0  big=1e+300  negz=-0.0  nan=None"
        );
    }

    #[test]
    fn console_renders_string_exception_as_block_after_stack() {
        let fields = vec![
            ("code".to_owned(), Value::Int(1)),
            (
                "exception".to_owned(),
                Value::String("Traceback:\n  frame\nValueError: x".to_owned()),
            ),
            ("service".to_owned(), Value::String("user-svc".to_owned())),
            ("stack".to_owned(), Value::String("user-stack".to_owned())),
            ("logger".to_owned(), Value::String("spoof".to_owned())),
        ];
        let line = render_line_console(
            fields,
            "l",
            "error",
            "svc",
            "failed",
            false,
            "TS",
            None,
            None,
            None,
            Some("Stack:\n  f"),
        );
        assert_eq!(
            line,
            "TS [ERROR   ] failed  code=1  service=\"user-svc\"\n  Stack:\n    f\n  Traceback:\n    frame\n  ValueError: x",
        );
    }

    #[test]
    fn console_appends_stack_when_provided() {
        let line = render_line_console(
            vec![],
            "l",
            "info",
            "svc",
            "m",
            false,
            "TS",
            None,
            None,
            None,
            Some("Stack (most recent call last):\n  File x"),
        );
        assert_eq!(
            line,
            "TS [INFO    ] m\n  Stack (most recent call last):\n    File x"
        );
    }

    #[test]
    fn console_escapes_and_indents_each_stack_line() {
        for (stack, expected) in [
            ("", "\n  "),
            ("\n", "\n  \n  "),
            ("frame\r\n\tentry\n", "\n  frame\\r\n  \\tentry\n  "),
            (
                "Stack:\n\x1b[2J2030-01-01 [INFO] forged\x00\x08\u{85}",
                "\n  Stack:\n  \\x1b[2J2030-01-01 [INFO] forged\\x00\\x08\\x85",
            ),
        ] {
            let line = render_line_console(
                vec![],
                "l",
                "info",
                "svc",
                "m",
                false,
                "TS",
                None,
                None,
                None,
                Some(stack),
            );
            assert_eq!(line, format!("TS [INFO    ] m{expected}"));
        }
    }
}
